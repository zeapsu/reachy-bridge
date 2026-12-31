"""Give the camera and microphone back to the daemon when an app exits.

An app that wants the hardware for itself (``ReachyMini(media_backend=
"no_media")``, or ``release_media()``) makes the daemon stop its media
server: camera, microphone, WebRTC and the bridge's preview and mic levels
all go dark while it runs. Upstream takes them back only from the app's own
``ReachyMini.__exit__``. An app that crashes, is killed by a stop, or never
uses the context manager leaves the media released until the daemon
restarts: the dashboard shows no video and the mic as unavailable.

Upstream keeps the release across a power off and on too (``Daemon.start``
skips the media while released), so only a service restart cleared it.

So when an app's process ends, however it ends, and no other app has started
since, the bridge takes the media back: a running daemon re-acquires it now;
a stopped one forgets the release, so its next start brings the media up as
usual.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import weakref
from typing import Any

from reachy_bridge_runtime import upstream

logger = logging.getLogger(__name__)

FEATURE = "media_return"

# Keep the follow-up tasks referenced until they finish.
_pending: set[asyncio.Task[None]] = set()

# A start or stop in progress decides on the release by itself part way
# through, so wait for it to settle (up to this long) before acting.
SETTLE_TIMEOUT = 60.0
SETTLE_POLL = 0.5


class _MediaGate:
    """Coordinate media acquisition with daemon start, stop and release across
    event loops and worker threads."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # Only held across synchronous media_server.stop() teardown and fast
        # state transitions, never across a potentially blocking start().
        # Lock order: cleanup_lock -> lock.
        self.cleanup_lock = threading.Lock()
        self.generation = 0
        # Active Daemon.stop() calls in progress; blocks new acquires even
        # before upstream sets DaemonState.STOPPING.
        self.stopping = 0
        # Generation that currently owns a running/starting media pipeline,
        # or None when media is stopped/released/unowned.
        self.media_owner_gen: int | None = None
        self.releases = 0
        # Release generation with an in-flight or failed recovery that should
        # be cleared before the next real Daemon.start() checks _media_released.
        self.pending_release_gen: int | None = None


class _AppGuard:
    """Ownership check carried by ``take_back`` into ``Daemon.acquire_media``."""

    def __init__(self, daemon: Any, releases: int, manager: Any, monitor: Any) -> None:
        self.daemon = daemon
        self.releases = releases
        self.manager = manager
        self.monitor = monitor

    def valid(self, gate: _MediaGate) -> bool:
        return gate.releases == self.releases and not _newer_app_running(self.manager, self.monitor)


class _AcquireAttempt:
    def __init__(self, guard: _AppGuard | None) -> None:
        self.guard = guard
        self.finished = False
        self.started = False

    def still_valid(self, gate: _MediaGate) -> bool:
        return self.guard is None or self.guard.valid(gate)


_app_guard: contextvars.ContextVar[_AppGuard | None] = contextvars.ContextVar("media_return_app_guard", default=None)

_gates: weakref.WeakKeyDictionary[Any, _MediaGate] = weakref.WeakKeyDictionary()
_gates_lock = threading.Lock()


def _gate(daemon: Any) -> _MediaGate:
    with _gates_lock:
        gate = _gates.get(daemon)
        if gate is None:
            gate = _MediaGate()
            _gates[daemon] = gate
        return gate


def _mark_starting(gate: _MediaGate, daemon: Any) -> int | None:
    with gate.cleanup_lock, gate.lock:
        # Upstream Daemon.start() is a no-op when already running; don't
        # invalidate an in-flight acquire on a redundant start().
        if upstream.daemon_state(daemon) == "running":
            return None
        # Reconcile any pending app/acquire recovery before upstream decides
        # whether to wire CommandServer.setup_media_server() and start media.
        if gate.pending_release_gen is not None:
            if gate.pending_release_gen == gate.releases and upstream.media_released(daemon):
                upstream.forget_media_release(daemon)
            gate.pending_release_gen = None
        gate.generation += 1
        gate.media_owner_gen = None if upstream.media_released(daemon) else gate.generation
        return gate.generation


def _clear_start_owner(gate: _MediaGate, gen: int) -> None:
    with gate.lock:
        if gate.media_owner_gen == gen:
            gate.media_owner_gen = None


async def _start_daemon(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    gen = await asyncio.to_thread(_mark_starting, gate, daemon)
    if gen is None:
        return await original(daemon, *args, **kwargs)
    try:
        result = await original(daemon, *args, **kwargs)
    except BaseException:
        _clear_start_owner(gate, gen)
        raise
    if upstream.daemon_state(daemon) != "running":
        _clear_start_owner(gate, gen)
    return result


async def _stop_daemon(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        gate.stopping += 1
        gate.generation += 1
        gate.media_owner_gen = None
    try:
        return await original(daemon, *args, **kwargs)
    finally:
        with gate.lock:
            gate.stopping -= 1


async def _release_media(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        gate.generation += 1
        gate.media_owner_gen = None
        gate.releases += 1
        gate.pending_release_gen = None
    return await original(daemon, *args, **kwargs)


def _begin_acquire(gate: _MediaGate, daemon: Any, attempt: _AcquireAttempt) -> int | None:
    with gate.cleanup_lock, gate.lock:
        if not attempt.still_valid(gate):
            return None
        if gate.stopping > 0:
            if attempt.guard is None and upstream.media_released(daemon):
                gate.pending_release_gen = gate.releases
            return None
        state = upstream.daemon_state(daemon)
        if state in ("stopped", "not_initialized", "error"):
            # Outside running, don't start the pipeline, but clear the release
            # flag so the next Daemon.start() wires CommandServer and media.
            if upstream.media_released(daemon):
                upstream.forget_media_release(daemon)
            if gate.pending_release_gen == gate.releases:
                gate.pending_release_gen = None
            return None
        if state != "running" or not upstream.media_needs_acquire(daemon):
            return None
        gate.generation += 1
        gate.media_owner_gen = gate.generation
        if upstream.media_released(daemon):
            gate.pending_release_gen = gate.releases
        return gate.generation


def _start_media_worker(gate: _MediaGate, daemon: Any, gen: int, attempt: _AcquireAttempt) -> tuple[bool, bool]:
    """Start the media server and reconcile ownership inside the worker thread
    so cancelling the awaiting asyncio task cannot orphan a running pipeline."""
    try:
        started = upstream.start_media_server(daemon)
    except BaseException:
        with gate.lock:
            attempt.finished = True
            if gate.media_owner_gen == gen:
                gate.media_owner_gen = None
        raise
    with gate.cleanup_lock, gate.lock:
        attempt.finished = True
        attempt.started = started
        still_owner = (
            gate.media_owner_gen == gen
            and gate.stopping == 0
            and upstream.daemon_state(daemon) == "running"
            and attempt.still_valid(gate)
        )
        if not started:
            if gate.media_owner_gen == gen:
                gate.media_owner_gen = None
            return False, still_owner
        if still_owner:
            return True, True
        if gate.media_owner_gen == gen:
            gate.media_owner_gen = None
        if gate.media_owner_gen is None:
            upstream.stop_media_server(daemon)
        return True, False


def _cancel_worker_acquire(gate: _MediaGate, daemon: Any, gen: int, attempt: _AcquireAttempt) -> None:
    with gate.cleanup_lock, gate.lock:
        if gate.media_owner_gen == gen:
            gate.media_owner_gen = None
        # If the worker already returned started=True before cancellation arrived,
        # stop it now; otherwise the worker will see media_owner_gen is None and
        # stop the pipeline itself when start_media_server() returns.
        if attempt.finished and attempt.started and gate.media_owner_gen is None:
            upstream.stop_media_server(daemon)


def _revoke_and_stop_media(gate: _MediaGate, daemon: Any, gen: int) -> bool:
    with gate.cleanup_lock, gate.lock:
        if gate.media_owner_gen == gen:
            gate.media_owner_gen = None
        if gate.media_owner_gen is None:
            upstream.stop_media_server(daemon)
            return True
        return False


async def _acquire_media(_original: Any, daemon: Any) -> None:
    """Acquire media while guarding against overlapping stop, start, release
    and task cancellation across event loops and worker threads.

    In reachy-mini 1.15+, ``Daemon.acquire_media()`` starts the media server in
    a worker thread while ``_media_released`` is still True. If ``Daemon.stop()``
    runs during that await, it skips media teardown and the completing acquire
    would start the central relay and leave media running on a stopped daemon.
    """
    gate = _gate(daemon)
    guard = _app_guard.get()
    attempt = _AcquireAttempt(guard if guard is not None and guard.daemon is daemon else None)
    gen = await asyncio.to_thread(_begin_acquire, gate, daemon, attempt)
    if gen is None:
        return
    try:
        started, still_owner = await asyncio.to_thread(_start_media_worker, gate, daemon, gen, attempt)
    except BaseException:
        _cancel_worker_acquire(gate, daemon, gen, attempt)
        raise
    if not still_owner:
        return
    if not started:
        await upstream.stop_central_relay(daemon)
        raise RuntimeError("Media pipeline failed to start")
    try:
        await upstream.start_central_relay(daemon)
    except BaseException:
        if _revoke_and_stop_media(gate, daemon, gen):
            await upstream.stop_central_relay(daemon)
        raise
    with gate.lock:
        still_owner = (
            gate.media_owner_gen == gen
            and gate.stopping == 0
            and upstream.daemon_state(daemon) == "running"
            and attempt.still_valid(gate)
        )
        if still_owner:
            upstream.forget_media_release(daemon)
            if gate.pending_release_gen == gate.releases:
                gate.pending_release_gen = None
            return
        if gate.media_owner_gen == gen:
            gate.media_owner_gen = None
        unowned = gate.media_owner_gen is None
    if unowned:
        await upstream.stop_central_relay(daemon)
        await asyncio.to_thread(_revoke_and_stop_media, gate, daemon, gen)


async def _start_app(original: Any, manager: Any, app_name: str, *args: Any, **kwargs: Any) -> Any:
    daemon = upstream.manager_daemon(manager)
    # A release from before the app (an operator, a tool, a network SDK
    # client) isn't the app's to give back.
    released_before = daemon is not None and upstream.media_released(daemon)
    status = await original(manager, app_name, *args, **kwargs)
    monitor = upstream.app_monitor_task(manager)
    if monitor is not None and not released_before:
        monitor.add_done_callback(lambda _done: _schedule(manager, monitor, app_name))
    return status


def _schedule(manager: Any, monitor: Any, app_name: str) -> None:
    task = asyncio.get_running_loop().create_task(take_back(manager, monitor, app_name))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _settled_state(daemon: Any, timeout: float) -> str | None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        state = upstream.daemon_state(daemon)
        if state not in ("starting", "stopping") or asyncio.get_running_loop().time() >= deadline:
            return state
        await asyncio.sleep(SETTLE_POLL)


def _newer_app_running(manager: Any, monitor: Any) -> bool:
    current = upstream.app_monitor_task(manager)
    return current is not None and current is not monitor and not current.done()


def _clear_app_release(manager: Any, monitor: Any, daemon: Any, releases: int) -> bool:
    if _newer_app_running(manager, monitor):
        return False
    gate = _gate(daemon)
    with gate.lock:
        if gate.releases != releases or not upstream.media_released(daemon):
            return False
        upstream.forget_media_release(daemon)
        if gate.pending_release_gen == releases:
            gate.pending_release_gen = None
        return True


async def take_back(manager: Any, monitor: Any, app_name: str, settle_timeout: float = SETTLE_TIMEOUT) -> bool:
    """Re-acquire the media ``app_name`` left released; True if it did."""
    daemon = upstream.manager_daemon(manager)
    if daemon is None or not upstream.media_released(daemon):
        return False
    gate = _gate(daemon)
    with gate.lock:
        releases = gate.releases
    state = await _settled_state(daemon, settle_timeout)
    if _newer_app_running(manager, monitor):
        # A newer app runs; the media is its to release or keep.
        return False
    if not upstream.media_released(daemon):
        return False
    try:
        if state == "running":
            guard = _AppGuard(daemon, releases, manager, monitor)
            with gate.lock:
                if not guard.valid(gate):
                    return False
                gate.pending_release_gen = releases
            token = _app_guard.set(guard)
            try:
                await upstream.acquire_media(daemon)
            finally:
                _app_guard.reset(token)
            if not upstream.media_released(daemon):
                logger.info("%s left the camera and microphone released; the daemon has them again", app_name)
                return True
            # Acquisition aborted (e.g. stop overlapped); wait for the daemon
            # to settle and clear the app's release if it stopped.
            state = await _settled_state(daemon, settle_timeout)
            if state in ("stopped", "not_initialized") and _clear_app_release(manager, monitor, daemon, releases):
                logger.info(
                    "%s left the camera and microphone released; the daemon gets them back when it starts", app_name
                )
                return True
            if state == "error":
                logger.warning(
                    "%s left the camera and microphone released; the daemon is %s, so they stay released",
                    app_name,
                    state,
                )
            return False
        if state in ("stopped", "not_initialized"):
            if _clear_app_release(manager, monitor, daemon, releases):
                logger.info(
                    "%s left the camera and microphone released; the daemon gets them back when it starts", app_name
                )
                return True
            return False
    except Exception:
        logger.exception("%s left the camera and microphone released; could not take them back", app_name)
        # Clear the app-owned release even when the pipeline failed to start:
        # _media_down() stays True while the pipeline is stopped, and keeping
        # _media_released=True would make the next Daemon.start() skip
        # CommandServer.setup_media_server() and disable idle sleep.
        if _clear_app_release(manager, monitor, daemon, releases):
            logger.info(
                "%s's media release was cleared so the next start retries media and keeps idle sleep working",
                app_name,
            )
        return False
    logger.warning(
        "%s left the camera and microphone released; the daemon is %s, so they stay released", app_name, state
    )
    return False


def apply() -> None:
    upstream.wrap_start_app(_start_app)
    upstream.wrap_daemon_start(_start_daemon)
    upstream.wrap_daemon_stop(_stop_daemon)
    upstream.wrap_daemon_acquire_media(_acquire_media)
    upstream.wrap_daemon_release_media(_release_media)
    logger.info("Media back to the daemon after each app: on")
