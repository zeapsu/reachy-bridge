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
START_WAIT_POLL = 0.02


class _MediaGate:
    """Single-lock coordinator for media acquisition vs daemon start, stop,
    release and task cancellation across event loops and worker threads.

    ``lock`` protects all state transitions and fast synchronous teardown
    (``media_server.stop()``), and is never held across ``media_server.start()``
    or across any ``await`` point.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.generation = 0
        self.starting = 0
        # Active Daemon.stop() calls in progress; blocks new acquires even
        # before upstream sets DaemonState.STOPPING.
        self.stopping = 0
        # Single source of truth for whether the media pipeline should be up.
        self.wanted = False
        # Generation of the single active acquire_media() attempt, if any.
        self.active_acquire_gen: int | None = None
        self.releases = 0
        # Release generation with an active/scheduled bridge recovery that
        # should be reconciled before the next real Daemon.start().
        self.pending_release_gen: int | None = None


class _AppGuard:
    """Ownership context carried by ``take_back`` into ``Daemon.acquire_media``."""

    def __init__(self, daemon: Any, releases: int, manager: Any, monitor: Any) -> None:
        self.daemon = daemon
        self.releases = releases
        self.manager = manager
        self.monitor = monitor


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


def _acquire_still_valid(gate: _MediaGate, daemon: Any, gen: int, expected_releases: int) -> bool:
    return (
        gate.active_acquire_gen == gen
        and gate.wanted
        and gate.stopping == 0
        and gate.releases == expected_releases
        and upstream.daemon_state(daemon) == "running"
    )


async def _start_daemon(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        # Upstream Daemon.start() returns immediately when already running.
        # Returning directly here avoids yielding before upstream runs and
        # accidentally powering the daemon back on after an intervening stop.
        if upstream.daemon_state(daemon) == "running":
            return upstream.daemon_status_state(daemon)
        # Reconcile any scheduled/in-flight recovery before upstream decides
        # whether to wire CommandServer.setup_media_server() and start media.
        if gate.pending_release_gen is not None:
            if gate.pending_release_gen == gate.releases and upstream.media_released(daemon):
                upstream.forget_media_release(daemon)
            gate.pending_release_gen = None
        gate.starting += 1
        gate.generation += 1
        start_gen = gate.generation
        gate.wanted = not upstream.media_released(daemon)
        gate.active_acquire_gen = None
    try:
        return await original(daemon, *args, **kwargs)
    finally:
        need_stop_relay = False
        with gate.lock:
            gate.starting -= 1
            state = upstream.daemon_state(daemon)
            if state != "running":
                if gate.generation == start_gen:
                    gate.wanted = False
            elif gate.generation != start_gen or upstream.media_released(daemon):
                # A release_media() or stop() intervened while start() was
                # running (e.g. after upstream checked _media_released).
                if upstream.media_released(daemon):
                    gate.wanted = False
            if not gate.wanted and upstream.media_running(daemon):
                upstream.stop_media_server(daemon)
                need_stop_relay = True
        if need_stop_relay:
            try:
                await upstream.stop_central_relay(daemon)
            except BaseException:
                pass


async def _stop_daemon(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        gate.stopping += 1
        gate.generation += 1
        gate.wanted = False
        gate.active_acquire_gen = None
    try:
        return await original(daemon, *args, **kwargs)
    finally:
        with gate.lock:
            gate.stopping -= 1
            if not gate.wanted and upstream.media_running(daemon):
                upstream.stop_media_server(daemon)


async def _release_media(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        gate.generation += 1
        gate.releases += 1
        gate.wanted = False
        gate.active_acquire_gen = None
        gate.pending_release_gen = None
    return await original(daemon, *args, **kwargs)


async def _wait_for_start_to_settle(gate: _MediaGate, daemon: Any, expected_releases: int) -> None:
    deadline = asyncio.get_running_loop().time() + SETTLE_TIMEOUT
    while asyncio.get_running_loop().time() < deadline:
        with gate.lock:
            if gate.releases != expected_releases or gate.stopping > 0:
                return
            if gate.starting == 0 and upstream.daemon_state(daemon) != "starting":
                return
        await asyncio.sleep(START_WAIT_POLL)


async def _acquire_media(_original: Any, daemon: Any) -> None:
    """Acquire media while guarding against overlapping stop, start, release
    and task cancellation across event loops and worker threads.

    In reachy-mini 1.15+, ``Daemon.acquire_media()`` starts the media server in
    a worker thread while ``_media_released`` is still True. If ``Daemon.stop()``
    runs during that await, it skips media teardown and the completing acquire
    would start the central relay and leave media running on a stopped daemon.
    """
    gate = _gate(daemon)
    raw_guard = _app_guard.get()
    guard = raw_guard if raw_guard is not None and raw_guard.daemon is daemon else None

    # Capture expected release generation synchronously before any await so a
    # subsequent release_media() can never be overwritten by a queued acquire.
    with gate.lock:
        expected_releases = guard.releases if guard is not None else gate.releases
        need_wait_start = gate.starting > 0 or upstream.daemon_state(daemon) == "starting"

    if need_wait_start:
        await _wait_for_start_to_settle(gate, daemon, expected_releases)

    # Reserve ownership synchronously under gate.lock (no await point inside
    # reservation, so task cancellation cannot leave an orphaned reservation).
    with gate.lock:
        if gate.releases != expected_releases:
            return
        if guard is not None and _newer_app_running(guard.manager, guard.monitor):
            return
        if gate.stopping > 0:
            if guard is None and upstream.media_released(daemon):
                gate.pending_release_gen = gate.releases
            return
        state = upstream.daemon_state(daemon)
        if state in ("stopped", "not_initialized", "error"):
            # Outside running, don't start the pipeline, but clear the release
            # flag so the next Daemon.start() wires CommandServer and media.
            if upstream.media_released(daemon):
                upstream.forget_media_release(daemon)
            if gate.pending_release_gen == gate.releases:
                gate.pending_release_gen = None
            return
        if state != "running" or not upstream.media_needs_acquire(daemon):
            return
        gate.generation += 1
        gen = gate.generation
        gate.wanted = True
        gate.active_acquire_gen = gen
        if upstream.media_released(daemon):
            gate.pending_release_gen = gate.releases

    worker_state = {"finished": False, "started": False}

    def _start_media_worker() -> tuple[bool, bool]:
        # Re-check ownership before touching hardware: if stop/release/cancel
        # happened while queued in the executor, never start the pipeline.
        with gate.lock:
            if not _acquire_still_valid(gate, daemon, gen, expected_releases):
                worker_state["finished"] = True
                if gate.active_acquire_gen == gen:
                    gate.active_acquire_gen = None
                return False, False
        started = False
        try:
            started = upstream.start_media_server(daemon)
        finally:
            with gate.lock:
                worker_state["finished"] = True
                worker_state["started"] = started
                still_valid = _acquire_still_valid(gate, daemon, gen, expected_releases)
                if not started:
                    if gate.active_acquire_gen == gen:
                        gate.active_acquire_gen = None
                        gate.wanted = False
                    if not gate.wanted and upstream.media_running(daemon):
                        upstream.stop_media_server(daemon)
                elif not still_valid:
                    if gate.active_acquire_gen == gen:
                        gate.active_acquire_gen = None
                    if not gate.wanted:
                        upstream.stop_media_server(daemon)
        return started, still_valid

    try:
        started, still_valid = await asyncio.to_thread(_start_media_worker)
    except BaseException:
        with gate.lock:
            if gate.active_acquire_gen == gen:
                gate.active_acquire_gen = None
                gate.wanted = False
            # Stop immediately if the worker already finished (or an earlier
            # superseded worker left media running). If this worker is still
            # inside start_media_server(), its finally block will see wanted=False
            # and stop the pipeline itself when start_media_server() returns.
            if not gate.wanted and (
                (worker_state["finished"] and worker_state["started"]) or upstream.media_running(daemon)
            ):
                upstream.stop_media_server(daemon)
        raise

    # Revalidate synchronously before starting the central signalling relay:
    # stop/release could have happened after the worker exited and before this
    # coroutine resumed.
    with gate.lock:
        if not started:
            if not still_valid:
                return
            # Failed start while still the valid owner.
            failed_as_owner = True
        else:
            failed_as_owner = False
            if not still_valid or not _acquire_still_valid(gate, daemon, gen, expected_releases):
                if gate.active_acquire_gen == gen:
                    gate.active_acquire_gen = None
                    gate.wanted = False
                if not gate.wanted and upstream.media_running(daemon):
                    upstream.stop_media_server(daemon)
                return

    if failed_as_owner:
        await upstream.stop_central_relay(daemon)
        raise RuntimeError("Media pipeline failed to start")

    try:
        await upstream.start_central_relay(daemon)
    except BaseException:
        need_stop_relay = False
        with gate.lock:
            if gate.active_acquire_gen == gen:
                gate.active_acquire_gen = None
                gate.wanted = False
            if not gate.wanted:
                if upstream.media_running(daemon):
                    upstream.stop_media_server(daemon)
                need_stop_relay = True
        if need_stop_relay:
            try:
                await upstream.stop_central_relay(daemon)
            except BaseException:
                pass
        raise

    need_stop_relay = False
    with gate.lock:
        if _acquire_still_valid(gate, daemon, gen, expected_releases):
            upstream.forget_media_release(daemon)
            if gate.pending_release_gen == gate.releases:
                gate.pending_release_gen = None
            gate.active_acquire_gen = None
            return
        if gate.active_acquire_gen == gen:
            gate.active_acquire_gen = None
            gate.wanted = False
        if not gate.wanted:
            # Tear down the pipeline synchronously before awaiting relay stop
            # so cancelling stop_central_relay() cannot leave capture running.
            if upstream.media_running(daemon):
                upstream.stop_media_server(daemon)
            need_stop_relay = True
    if need_stop_relay:
        await upstream.stop_central_relay(daemon)


async def _start_app(original: Any, manager: Any, app_name: str, *args: Any, **kwargs: Any) -> Any:
    daemon = upstream.manager_daemon(manager)
    # A release from before the app (an operator, a tool, a network SDK
    # client) isn't the app's to give back — unless it already belongs to a
    # pending bridge recovery from the previous app.
    released_before = False
    if daemon is not None:
        gate = _gate(daemon)
        with gate.lock:
            pending_ours = gate.pending_release_gen is not None and gate.pending_release_gen == gate.releases
            released_before = upstream.media_released(daemon) and not pending_ours
    status = await original(manager, app_name, *args, **kwargs)
    monitor = upstream.app_monitor_task(manager)
    if monitor is not None and not released_before:
        monitor.add_done_callback(lambda _done: _schedule(manager, monitor, app_name))
    return status


def _schedule(manager: Any, monitor: Any, app_name: str) -> None:
    daemon = upstream.manager_daemon(manager)
    releases: int | None = None
    if daemon is not None:
        gate = _gate(daemon)
        with gate.lock:
            releases = gate.releases
            if (
                upstream.media_released(daemon)
                and upstream.daemon_state(daemon) != "error"
                and not _newer_app_running(manager, monitor)
            ):
                gate.pending_release_gen = releases
    task = asyncio.get_running_loop().create_task(take_back(manager, monitor, app_name, releases=releases))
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


async def take_back(
    manager: Any,
    monitor: Any,
    app_name: str,
    settle_timeout: float = SETTLE_TIMEOUT,
    *,
    releases: int | None = None,
) -> bool:
    """Re-acquire the media ``app_name`` left released; True if it did."""
    daemon = upstream.manager_daemon(manager)
    if daemon is None or not upstream.media_released(daemon):
        return False
    gate = _gate(daemon)
    with gate.lock:
        if releases is None:
            releases = gate.releases
        if gate.releases != releases:
            return False
        if upstream.daemon_state(daemon) != "error" and not _newer_app_running(manager, monitor):
            gate.pending_release_gen = releases
    state = await _settled_state(daemon, settle_timeout)
    if _newer_app_running(manager, monitor):
        # A newer app runs; the media is its to release or keep.
        return False
    with gate.lock:
        if gate.releases != releases or not upstream.media_released(daemon):
            return False
    try:
        if state == "running":
            guard = _AppGuard(daemon, releases, manager, monitor)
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
                with gate.lock:
                    if gate.pending_release_gen == releases:
                        gate.pending_release_gen = None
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
    with gate.lock:
        if gate.pending_release_gen == releases:
            gate.pending_release_gen = None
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
