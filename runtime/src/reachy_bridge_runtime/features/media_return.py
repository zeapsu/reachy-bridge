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
        # Only held across synchronous media_server.stop() teardown, never
        # across a potentially blocking start(). Lock order: cleanup_lock -> lock.
        self.cleanup_lock = threading.Lock()
        self.generation = 0
        self.media_wanted = True
        self.releases = 0


_gates: weakref.WeakKeyDictionary[Any, _MediaGate] = weakref.WeakKeyDictionary()
_gates_lock = threading.Lock()


def _gate(daemon: Any) -> _MediaGate:
    with _gates_lock:
        gate = _gates.get(daemon)
        if gate is None:
            gate = _MediaGate()
            _gates[daemon] = gate
        return gate


def _mark_starting(gate: _MediaGate) -> None:
    with gate.cleanup_lock, gate.lock:
        gate.generation += 1
        gate.media_wanted = True


async def _start_daemon(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    await asyncio.to_thread(_mark_starting, _gate(daemon))
    return await original(daemon, *args, **kwargs)


async def _stop_daemon(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        gate.generation += 1
        gate.media_wanted = False
    return await original(daemon, *args, **kwargs)


async def _release_media(original: Any, daemon: Any, *args: Any, **kwargs: Any) -> Any:
    gate = _gate(daemon)
    with gate.lock:
        gate.generation += 1
        gate.media_wanted = False
        gate.releases += 1
    return await original(daemon, *args, **kwargs)


def _begin_acquire(gate: _MediaGate, daemon: Any) -> int | None:
    with gate.cleanup_lock, gate.lock:
        if upstream.daemon_state(daemon) != "running" or not upstream.media_needs_acquire(daemon):
            return None
        gate.generation += 1
        gate.media_wanted = True
        return gate.generation


def _stop_media_if_unwanted(gate: _MediaGate, daemon: Any, gen: int) -> bool:
    with gate.cleanup_lock:
        with gate.lock:
            if gate.generation == gen or gate.media_wanted:
                return False
        upstream.stop_media_server(daemon)
        return True


async def _acquire_media(_original: Any, daemon: Any) -> None:
    """Acquire media while guarding against an overlapping stop or release.

    In reachy-mini 1.15+, ``Daemon.acquire_media()`` starts the media server in
    a worker thread while ``_media_released`` is still True. If ``Daemon.stop()``
    runs during that await, it skips media teardown and the completing acquire
    would start the central relay and leave media running on a stopped daemon.
    """
    gate = _gate(daemon)
    gen = await asyncio.to_thread(_begin_acquire, gate, daemon)
    if gen is None:
        return
    started = await asyncio.to_thread(upstream.start_media_server, daemon)
    with gate.lock:
        stale = gate.generation != gen or not gate.media_wanted or upstream.daemon_state(daemon) != "running"
    if stale:
        if started:
            await asyncio.to_thread(_stop_media_if_unwanted, gate, daemon, gen)
        return
    if not started:
        await upstream.stop_central_relay(daemon)
        raise RuntimeError("Media pipeline failed to start")
    await upstream.start_central_relay(daemon)
    with gate.lock:
        stale = gate.generation != gen or not gate.media_wanted or upstream.daemon_state(daemon) != "running"
        if not stale:
            upstream.forget_media_release(daemon)
            return
        unwanted = not gate.media_wanted
    if unwanted:
        await upstream.stop_central_relay(daemon)
        await asyncio.to_thread(_stop_media_if_unwanted, gate, daemon, gen)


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
        return True


async def take_back(manager: Any, monitor: Any, app_name: str, settle_timeout: float = SETTLE_TIMEOUT) -> bool:
    """Re-acquire the media ``app_name`` left released; True if it did."""
    daemon = upstream.manager_daemon(manager)
    if daemon is None or not upstream.media_released(daemon):
        return False
    with _gate(daemon).lock:
        releases = _gate(daemon).releases
    state = await _settled_state(daemon, settle_timeout)
    if _newer_app_running(manager, monitor):
        # A newer app runs; the media is its to release or keep.
        return False
    if not upstream.media_released(daemon):
        return False
    try:
        if state == "running":
            await upstream.acquire_media(daemon)
            if not upstream.media_released(daemon):
                logger.info("%s left the camera and microphone released; the daemon has them again", app_name)
                return True
            # Acquisition aborted because the daemon began stopping; once it
            # settles, clear the app-owned release for the next start.
            state = await _settled_state(daemon, settle_timeout)
            if state in ("stopped", "not_initialized") and _clear_app_release(manager, monitor, daemon, releases):
                logger.info(
                    "%s left the camera and microphone released; the daemon gets them back when it starts", app_name
                )
                return True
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
