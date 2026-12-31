"""Media back to the daemon after an app that released it exits."""

from __future__ import annotations

import asyncio
import threading
import types
from typing import Any

import pytest
from reachy_mini.daemon.daemon import Daemon as RealDaemon
from reachy_mini.daemon.daemon import DaemonState

from reachy_bridge_runtime import upstream
from reachy_bridge_runtime.features import idle_reset, media_return


class Daemon:
    def __init__(self, *, released: bool, running: bool = True, fail: bool = False) -> None:
        self._media_released = released
        self._status = types.SimpleNamespace(
            media_released=released, state=DaemonState.RUNNING if running else DaemonState.STOPPED
        )
        self._media_server = object()
        self.fail = fail
        self.acquired = 0

    @property
    def media_released(self) -> bool:
        return self._media_released

    def status(self) -> Any:
        return self._status

    async def acquire_media(self) -> None:
        if self.fail:
            raise RuntimeError("pipeline would not start")
        self.acquired += 1
        self._media_released = False
        self._status.media_released = False


def run_app(daemon: Daemon, *, release: bool, killed: bool = False) -> types.SimpleNamespace:
    """Start an app through the wrapper; it may release media, then exits
    (or its monitor is cancelled, as stop_current_app does)."""
    manager = types.SimpleNamespace(daemon=daemon, current_app=None)

    async def scenario() -> None:
        exit_app = asyncio.Event()

        async def monitor() -> None:
            if release:
                daemon._media_released = True
            await exit_app.wait()

        async def original(manager: Any, app_name: str) -> str:
            manager.current_app = types.SimpleNamespace(monitor_task=asyncio.create_task(monitor()))
            return "starting"

        assert await media_return._start_app(original, manager, "app") == "starting"
        await asyncio.sleep(0)
        task = manager.current_app.monitor_task
        if killed:
            task.cancel()
            manager.current_app = None
        else:
            exit_app.set()
        await asyncio.gather(task, return_exceptions=True)
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    return manager


def test_a_running_daemon_gets_the_media_back_when_the_app_exits() -> None:
    daemon = Daemon(released=False)
    run_app(daemon, release=True)
    assert daemon.acquired == 1
    assert not daemon.media_released


def test_an_app_that_kept_the_daemons_media_changes_nothing() -> None:
    daemon = Daemon(released=False)
    run_app(daemon, release=False)
    assert daemon.acquired == 0


def test_a_stopped_daemon_forgets_the_release_for_its_next_start() -> None:
    daemon = Daemon(released=False, running=False)
    run_app(daemon, release=True)
    assert daemon.acquired == 0
    assert not daemon._media_released
    assert not daemon._status.media_released


def test_a_newer_running_app_keeps_its_release() -> None:
    daemon = Daemon(released=True)

    async def scenario() -> bool:
        old = asyncio.get_running_loop().create_future()
        old.set_result(None)
        newer = asyncio.create_task(asyncio.sleep(1))
        manager = types.SimpleNamespace(daemon=daemon, current_app=types.SimpleNamespace(monitor_task=newer))
        taken = await media_return.take_back(manager, old, "old app")
        newer.cancel()
        return taken

    assert asyncio.run(scenario()) is False
    assert daemon.media_released


def test_a_stopped_app_gives_the_media_back_too() -> None:
    daemon = Daemon(released=False)
    run_app(daemon, release=True, killed=True)
    assert daemon.acquired == 1


def test_a_release_from_before_the_app_is_left_alone() -> None:
    daemon = Daemon(released=True)
    run_app(daemon, release=False)
    assert daemon.acquired == 0
    assert daemon.media_released


def test_a_starting_daemon_is_waited_for() -> None:
    daemon = Daemon(released=True)
    daemon._status.state = DaemonState.STARTING
    manager = types.SimpleNamespace(daemon=daemon, current_app=None)

    async def scenario() -> bool:
        async def finish_start() -> None:
            await asyncio.sleep(0.05)
            daemon._status.state = DaemonState.RUNNING

        starting = asyncio.create_task(finish_start())
        media_return.SETTLE_POLL = 0.01
        try:
            return await media_return.take_back(manager, None, "app")
        finally:
            media_return.SETTLE_POLL = 0.5
            await starting

    assert asyncio.run(scenario()) is True
    assert daemon.acquired == 1


def test_a_daemon_in_error_keeps_the_release(caplog: Any) -> None:
    daemon = Daemon(released=True)
    daemon._status.state = DaemonState.ERROR
    manager = types.SimpleNamespace(daemon=daemon, current_app=None)
    assert asyncio.run(media_return.take_back(manager, None, "app")) is False
    assert daemon.media_released and daemon.acquired == 0
    assert "stay released" in caplog.text


def test_a_failed_acquire_is_logged_not_raised(caplog: Any) -> None:
    daemon = Daemon(released=True, fail=True)
    manager = types.SimpleNamespace(daemon=daemon, current_app=None)
    assert asyncio.run(media_return.take_back(manager, None, "app")) is False
    assert "could not take them back" in caplog.text
    # Cleared so the next Daemon.start() still wires CommandServer and retries media.
    assert not daemon.media_released


def _apply_media_return(monkeypatch: pytest.MonkeyPatch) -> None:
    from reachy_mini.apps.manager import AppManager

    monkeypatch.setattr(AppManager, "start_app", AppManager.start_app)
    monkeypatch.setattr(RealDaemon, "start", RealDaemon.start)
    monkeypatch.setattr(RealDaemon, "stop", RealDaemon.stop)
    monkeypatch.setattr(RealDaemon, "acquire_media", RealDaemon.acquire_media)
    monkeypatch.setattr(RealDaemon, "release_media", RealDaemon.release_media)
    media_return.apply()


class _FakeMediaServer:
    def __init__(
        self,
        *,
        fail_start: bool = False,
        started_event: threading.Event | None = None,
        allow_finish: threading.Event | None = None,
    ) -> None:
        self.is_running = False
        self.fail_start = fail_start
        self.started_event = started_event
        self.allow_finish = allow_finish
        self.start_calls = 0
        self.stop_calls = 0

    def start(self) -> bool:
        self.start_calls += 1
        if self.started_event is not None:
            self.started_event.set()
        if self.allow_finish is not None:
            self.allow_finish.wait(timeout=5)
        if self.fail_start:
            self.is_running = False
            return False
        self.is_running = True
        return True

    def stop(self) -> None:
        self.stop_calls += 1
        self.is_running = False

    def close(self) -> None:
        self.stop()

    def set_message_handler(self, _handler: Any) -> None:
        pass

    def set_peer_disconnect_handler(self, _handler: Any) -> None:
        pass

    def set_pose_provider(self, _provider: Any) -> None:
        pass

    def send_data_message(self, *_args: Any, **_kwargs: Any) -> None:
        pass


def _real_daemon(media_server: _FakeMediaServer, *, released: bool = True) -> RealDaemon:
    daemon = RealDaemon(no_media=True)
    daemon._media_server = media_server  # type: ignore[assignment]
    daemon._media_released = released
    daemon._status.media_released = released
    daemon._status.state = DaemonState.RUNNING
    daemon.backend = None
    daemon.commands = None
    return daemon


def test_stop_during_blocked_acquire_leaves_media_stopped_and_no_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop overlapping acquire_media's worker thread (even across event loops)
    must not leave media or the central relay running on a stopped daemon."""
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=True)
    relay_starts = 0

    async def start_relay() -> None:
        nonlocal relay_starts
        relay_starts += 1

    async def stop_relay() -> None:
        pass

    daemon._start_central_signaling_relay = start_relay  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = stop_relay  # type: ignore[method-assign]

    async def scenario() -> None:
        acquire_task = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered.wait, 5)

        # Stop from a second event loop in another thread to verify cross-loop coordination.
        stop_error: list[BaseException] = []

        def stop_in_other_loop() -> None:
            try:
                asyncio.run(daemon.stop(goto_sleep_on_stop=False))
            except BaseException as exc:  # pragma: no cover
                stop_error.append(exc)

        stopper = threading.Thread(target=stop_in_other_loop)
        stopper.start()
        await asyncio.to_thread(stopper.join, 5)
        assert not stop_error
        assert daemon.status().state == DaemonState.STOPPED

        unblock.set()
        await acquire_task

    asyncio.run(scenario())
    assert daemon.status().state == DaemonState.STOPPED
    assert daemon.media_available is False
    assert server.is_running is False
    assert server.stop_calls == 1
    assert relay_starts == 0


def test_stop_during_relay_start_tears_down_relay_and_media(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=True)
    relay_entered = asyncio.Event()
    relay_release = asyncio.Event()
    relay_stops = 0

    async def start_relay() -> None:
        relay_entered.set()
        await relay_release.wait()

    async def stop_relay() -> None:
        nonlocal relay_stops
        relay_stops += 1

    daemon._start_central_signaling_relay = start_relay  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = stop_relay  # type: ignore[method-assign]

    async def scenario() -> None:
        acquire_task = asyncio.create_task(daemon.acquire_media())
        await asyncio.wait_for(relay_entered.wait(), timeout=5)
        await daemon.stop(goto_sleep_on_stop=False)
        relay_release.set()
        await acquire_task

    asyncio.run(scenario())
    assert daemon.status().state == DaemonState.STOPPED
    assert daemon.media_available is False
    assert server.stop_calls == 1
    assert relay_stops == 1


def test_failed_acquire_then_power_cycle_keeps_idle_reset_working(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an app exits and media recovery fails, clearing the app-owned release
    keeps media_available False now and ensures the next start() still calls
    CommandServer.setup_media_server() so idle sleep works after a power cycle."""
    from reachy_mini.daemon import daemon as daemon_mod
    from reachy_mini.io.protocol import MotorControlMode

    class _FakeWSServer:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(daemon_mod, "WSServer", _FakeWSServer)
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer(fail_start=True)
    daemon = _real_daemon(server, released=True)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    class _FakeBackend:
        def __init__(self) -> None:
            self.ready = threading.Event()
            self.should_stop = threading.Event()
            self.is_shutting_down = False
            self.error: str | None = None
            self._media_server: Any = None
            self.logger = daemon.logger

        def wrapped_run(self) -> None:
            self.ready.set()
            self.should_stop.wait(timeout=5)

        def get_status(self) -> Any:
            return types.SimpleNamespace(error=None)

        def get_tracked_face(self) -> None:
            return None

        def get_motor_control_mode(self) -> MotorControlMode:
            return MotorControlMode.Enabled

        def build_state_json(self) -> str:
            return "{}"

        def close(self) -> None:
            pass

    daemon._setup_backend = lambda **_kwargs: _FakeBackend()  # type: ignore[method-assign]
    daemon._publish_status = lambda: None  # type: ignore[method-assign]

    async def scenario() -> None:
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)
        assert await media_return.take_back(manager, None, "crashing-app") is False
        # Release cleared, yet media stays unavailable while the pipeline is down.
        assert daemon.media_released is False
        assert daemon.media_available is False

        # Power cycle: stop, then start again (even if the camera comes back now).
        await daemon.stop(goto_sleep_on_stop=False)
        server.fail_start = False
        try:
            state = await daemon.start(mockup_sim=True, wake_up_on_start=False)
            assert state == DaemonState.RUNNING
            assert daemon.commands is not None
            assert upstream.command_loop(daemon.commands) is not None
            assert daemon.media_available is True

            # An app crash now still triggers idle sleep and /api/bridge/idle-reset reports pending.
            daemon.commands.request_idle_reset()
            assert await idle_reset.pending(daemon.commands) is True
            daemon.commands.cancel_idle_reset()
            assert await idle_reset.pending(daemon.commands) is False
        finally:
            loop = upstream.command_loop(daemon.commands) if daemon.commands is not None else None
            await daemon.stop(goto_sleep_on_stop=False)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

    asyncio.run(scenario())


def test_a_new_release_during_take_back_is_not_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(fail_start=True, started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=True)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)
        task = asyncio.create_task(media_return.take_back(manager, None, "old-app"))
        assert await asyncio.to_thread(entered.wait, 5)
        await daemon.release_media()
        unblock.set()
        assert await task is False

    asyncio.run(scenario())
    assert daemon.media_released is True


def _install_fake_backend(monkeypatch: pytest.MonkeyPatch, daemon: RealDaemon) -> None:
    from reachy_mini.daemon import daemon as daemon_mod
    from reachy_mini.io.protocol import MotorControlMode

    class _FakeWSServer:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    class _FakeBackend:
        def __init__(self) -> None:
            self.ready = threading.Event()
            self.should_stop = threading.Event()
            self.is_shutting_down = False
            self.error: str | None = None
            self._media_server: Any = None
            self.logger = daemon.logger

        def wrapped_run(self) -> None:
            self.ready.set()
            self.should_stop.wait(timeout=5)

        def get_status(self) -> Any:
            return types.SimpleNamespace(error=None)

        def get_tracked_face(self) -> None:
            return None

        def get_motor_control_mode(self) -> MotorControlMode:
            return MotorControlMode.Enabled

        def build_state_json(self) -> str:
            return "{}"

        def close(self) -> None:
            pass

    monkeypatch.setattr(daemon_mod, "WSServer", _FakeWSServer)
    daemon._setup_backend = lambda **_kwargs: _FakeBackend()  # type: ignore[method-assign]
    daemon._publish_status = lambda: None  # type: ignore[method-assign]


@pytest.mark.parametrize("state", [DaemonState.STOPPED, DaemonState.NOT_INITIALIZED, DaemonState.ERROR])
def test_acquire_outside_running_clears_release_without_starting_pipeline(
    monkeypatch: pytest.MonkeyPatch, state: DaemonState
) -> None:
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=True)
    daemon._status.state = state
    asyncio.run(daemon.acquire_media())
    assert daemon.media_released is False
    assert daemon.media_available is False
    assert server.start_calls == 0


@pytest.mark.parametrize("worker_fails", [False, True])
def test_rapid_restart_during_blocked_recovery_wires_idle_reset_and_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch, worker_fails: bool
) -> None:
    """Stop + start while an app recovery worker is blocked must reconcile the
    release so upstream wires CommandServer.setup_media_server() (idle sleep)
    and a subsequent stop leaves the media pipeline stopped."""
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()

    class _SeqServer(_FakeMediaServer):
        def start(self) -> bool:
            self.start_calls += 1
            if self.start_calls == 1:
                entered.set()
                unblock.wait(timeout=5)
                if worker_fails:
                    if self.start_calls == 1:
                        self.is_running = False
                    return False
            self.is_running = True
            return True

    server = _SeqServer()
    daemon = _real_daemon(server, released=True)
    _install_fake_backend(monkeypatch, daemon)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)
        recovery = asyncio.create_task(media_return.take_back(manager, None, "app"))
        assert await asyncio.to_thread(entered.wait, 5)

        # Complete stop + start on another loop while the first worker is blocked.
        restart_err: list[BaseException] = []

        def restart_in_other_loop() -> None:
            try:

                async def do_restart() -> None:
                    await daemon.stop(goto_sleep_on_stop=False)
                    state = await daemon.start(mockup_sim=True, wake_up_on_start=False)
                    assert state == DaemonState.RUNNING

                asyncio.run(do_restart())
            except BaseException as exc:  # pragma: no cover
                restart_err.append(exc)

        t = threading.Thread(target=restart_in_other_loop)
        t.start()
        await asyncio.to_thread(t.join, 5)
        assert not restart_err

        unblock.set()
        await recovery

        try:
            assert daemon.status().state == DaemonState.RUNNING
            assert daemon.media_released is False
            assert daemon.media_available is True
            assert daemon.commands is not None
            assert upstream.command_loop(daemon.commands) is not None
            daemon.commands.request_idle_reset()
            assert await idle_reset.pending(daemon.commands) is True
            daemon.commands.cancel_idle_reset()
        finally:
            loop = upstream.command_loop(daemon.commands) if daemon.commands is not None else None
            await daemon.stop(goto_sleep_on_stop=False)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

        assert daemon.status().state == DaemonState.STOPPED
        assert server.is_running is False
        assert daemon.media_available is False

    asyncio.run(scenario())


def test_redundant_start_while_running_does_not_break_in_flight_acquire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=True)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        task = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered.wait, 5)
        assert await daemon.start(mockup_sim=True, wake_up_on_start=False) == DaemonState.RUNNING
        unblock.set()
        await task

    asyncio.run(scenario())
    assert daemon.media_released is False
    assert daemon.media_available is True
    assert server.is_running is True


def test_acquire_cannot_override_in_progress_stop_before_stopping_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if stop() pauses after updating the gate and before upstream sets
    DaemonState.STOPPING, an arriving acquire_media() must not start media."""
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=True)
    stop_paused = asyncio.Event()
    allow_stop = asyncio.Event()
    orig_stop = RealDaemon.stop.__wrapped__  # type: ignore[attr-defined]

    async def slow_stop(self: RealDaemon, *args: Any, **kwargs: Any) -> DaemonState:
        stop_paused.set()
        await allow_stop.wait()
        return await orig_stop(self, *args, **kwargs)

    # Re-wrap slow_stop under _stop_daemon.
    monkeypatch.setattr(RealDaemon, "stop", slow_stop)
    upstream.wrap_daemon_stop(media_return._stop_daemon)

    async def scenario() -> None:
        stop_task = asyncio.create_task(daemon.stop(goto_sleep_on_stop=False))
        await asyncio.wait_for(stop_paused.wait(), timeout=5)
        # Daemon state is still RUNNING here, but gate.stopping > 0 blocks acquire.
        assert daemon.status().state == DaemonState.RUNNING
        await daemon.acquire_media()
        allow_stop.set()
        await stop_task

    asyncio.run(scenario())
    assert daemon.status().state == DaemonState.STOPPED
    assert server.start_calls == 0
    assert server.is_running is False
    assert daemon.media_available is False


def test_queued_app_recovery_cannot_override_newer_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an app exits and schedules take_back, a newer release_media() before
    take_back runs must not be overwritten by the queued recovery."""
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=False)
    relay_starts = 0

    async def start_relay() -> None:
        nonlocal relay_starts
        relay_starts += 1

    async def stop_relay() -> None:
        pass

    daemon._start_central_signaling_relay = start_relay  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = stop_relay  # type: ignore[method-assign]

    async def scenario() -> None:
        exit_app = asyncio.Event()
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)

        async def monitor() -> None:
            await daemon.release_media()
            await exit_app.wait()

        async def start_app_orig(mgr: Any, _name: str) -> str:
            mgr.current_app = types.SimpleNamespace(monitor_task=asyncio.create_task(monitor()))
            return "starting"

        await media_return._start_app(start_app_orig, manager, "app1")
        await asyncio.sleep(0)
        exit_app.set()
        await manager.current_app.monitor_task
        # Monitor's done callback has queued take_back, but it hasn't run yet.
        # An operator now issues a fresh release_media().
        await daemon.release_media()
        pending = list(media_return._pending)
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(scenario())
    assert daemon.media_released is True
    assert server.start_calls == 0
    assert relay_starts == 0


def test_app2_starting_during_app1_recovery_keeps_media_working(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Starting app2 while app1's take_back is inside media_server.start()
    must not abort recovery and leave media dark (nor skip app2's own recovery
    if app2 later releases media)."""
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=False)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)
        app1_exit = asyncio.Event()
        app2_exit = asyncio.Event()

        async def start_app_orig(mgr: Any, name: str) -> str:
            if name == "app1":

                async def mon1() -> None:
                    await daemon.release_media()
                    await app1_exit.wait()

                mgr.current_app = types.SimpleNamespace(monitor_task=asyncio.create_task(mon1()))
            else:

                async def mon2() -> None:
                    await app2_exit.wait()

                mgr.current_app = types.SimpleNamespace(monitor_task=asyncio.create_task(mon2()))
            return "starting"

        await media_return._start_app(start_app_orig, manager, "app1")
        await asyncio.sleep(0)
        app1_exit.set()
        await manager.current_app.monitor_task
        assert await asyncio.to_thread(entered.wait, 5)

        # App2 starts while app1's recovery worker is still starting media.
        await media_return._start_app(start_app_orig, manager, "app2")
        unblock.set()
        pending = list(media_return._pending)
        if pending:
            await asyncio.gather(*pending)

        assert daemon.media_released is False
        assert daemon.media_available is True

        app2_exit.set()
        await manager.current_app.monitor_task
        pending = list(media_return._pending)
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(scenario())
    assert daemon.media_released is False
    assert daemon.media_available is True


def test_app2_releasing_during_app1_recovery_still_recovers_on_app2_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If app2 starts during app1's in-flight recovery and also releases media,
    app1's stale recovery aborts cleanly and app2's exit still recovers media."""
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()

    class _TwoPhaseServer(_FakeMediaServer):
        def start(self) -> bool:
            self.start_calls += 1
            if self.start_calls == 1:
                entered.set()
                unblock.wait(timeout=5)
            self.is_running = True
            return True

    server = _TwoPhaseServer()
    daemon = _real_daemon(server, released=False)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)
        app1_exit = asyncio.Event()
        app2_exit = asyncio.Event()

        async def start_app_orig(mgr: Any, name: str) -> str:
            if name == "app1":

                async def mon1() -> None:
                    await daemon.release_media()
                    await app1_exit.wait()

                mgr.current_app = types.SimpleNamespace(monitor_task=asyncio.create_task(mon1()))
            else:

                async def mon2() -> None:
                    await daemon.release_media()
                    await app2_exit.wait()

                mgr.current_app = types.SimpleNamespace(monitor_task=asyncio.create_task(mon2()))
            return "starting"

        await media_return._start_app(start_app_orig, manager, "app1")
        await asyncio.sleep(0)
        app1_exit.set()
        await manager.current_app.monitor_task
        assert await asyncio.to_thread(entered.wait, 5)

        await media_return._start_app(start_app_orig, manager, "app2")
        await asyncio.sleep(0)
        # App2 has released media; unblock app1's stale worker.
        unblock.set()
        for t in list(media_return._pending):
            await t
        assert daemon.media_released is True
        assert server.is_running is False

        # App2 exits: its own recovery runs because app1's pending recovery
        # didn't look like a pre-existing operator release.
        app2_exit.set()
        await manager.current_app.monitor_task
        for t in list(media_return._pending):
            await t

    asyncio.run(scenario())
    assert daemon.media_released is False
    assert daemon.media_available is True


def test_acquire_during_starting_waits_and_acquires_media(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct acquire_media() arriving during Daemon.start()'s wake-up move
    (after upstream skipped media) waits for start to finish and acquires."""
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=True)
    daemon._status.state = DaemonState.STOPPED
    _install_fake_backend(monkeypatch, daemon)
    wake_entered = asyncio.Event()
    wake_release = asyncio.Event()

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    orig_setup = daemon._setup_backend

    def setup_with_wake(**kwargs: Any) -> Any:
        backend = orig_setup(**kwargs)

        def set_mode(_mode: Any) -> None:
            pass

        async def wake_up() -> None:
            wake_entered.set()
            await wake_release.wait()

        backend.set_motor_control_mode = set_mode
        backend.wake_up = wake_up
        return backend

    daemon._setup_backend = setup_with_wake  # type: ignore[method-assign]

    async def scenario() -> None:
        start_task = asyncio.create_task(daemon.start(mockup_sim=True, wake_up_on_start=True))
        await asyncio.wait_for(wake_entered.wait(), timeout=5)
        assert daemon.status().state == DaemonState.STARTING
        acquire_task = asyncio.create_task(daemon.acquire_media())
        await asyncio.sleep(0.05)
        wake_release.set()
        try:
            assert await start_task == DaemonState.RUNNING
            await acquire_task
            assert daemon.media_released is False
            assert daemon.media_available is True
        finally:
            loop = upstream.command_loop(daemon.commands) if daemon.commands is not None else None
            await daemon.stop(goto_sleep_on_stop=False)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

    asyncio.run(scenario())


def test_rapid_restart_while_take_back_observes_stopping_still_wires_idle_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If take_back() starts while the daemon is STOPPING and a full stop+start
    finishes inside SETTLE_POLL, pending_release_gen is already registered so
    Daemon.start() clears the release and wires CommandServer.setup_media_server()."""
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=True)
    daemon._status.state = DaemonState.STOPPING
    _install_fake_backend(monkeypatch, daemon)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        manager = types.SimpleNamespace(daemon=daemon, current_app=None)
        monkeypatch.setattr(media_return, "SETTLE_POLL", 0.2)
        recovery = asyncio.create_task(media_return.take_back(manager, None, "app"))
        await asyncio.sleep(0.02)
        # Complete stop + start while take_back is sleeping in _settled_state.
        await daemon.stop(goto_sleep_on_stop=False)
        try:
            assert await daemon.start(mockup_sim=True, wake_up_on_start=False) == DaemonState.RUNNING
            await recovery
            assert daemon.media_released is False
            assert daemon.media_available is True
            assert daemon.commands is not None
            assert upstream.command_loop(daemon.commands) is not None
            daemon.commands.request_idle_reset()
            assert await idle_reset.pending(daemon.commands) is True
            daemon.commands.cancel_idle_reset()
        finally:
            loop = upstream.command_loop(daemon.commands) if daemon.commands is not None else None
            await daemon.stop(goto_sleep_on_stop=False)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

    asyncio.run(scenario())


def test_cancelling_second_acquire_does_not_orphan_first_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acquire A blocked in media_server.start(), acquire B supersedes A and is
    cancelled: when A finishes, it sees wanted=False and tears down capture."""
    _apply_media_return(monkeypatch)
    entered_a = threading.Event()
    unblock_a = threading.Event()
    entered_b = threading.Event()
    unblock_b = threading.Event()

    class _TwoWorkers(_FakeMediaServer):
        def start(self) -> bool:
            self.start_calls += 1
            call = self.start_calls
            if call == 1:
                entered_a.set()
                unblock_a.wait(timeout=5)
            else:
                entered_b.set()
                unblock_b.wait(timeout=5)
            self.is_running = True
            return True

    server = _TwoWorkers()
    daemon = _real_daemon(server, released=True)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    async def scenario() -> None:
        task_a = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered_a.wait, 5)
        task_b = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered_b.wait, 5)
        task_b.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_b
        unblock_a.set()
        unblock_b.set()
        await task_a
        await daemon.stop(goto_sleep_on_stop=False)

    asyncio.run(scenario())
    assert daemon.status().state == DaemonState.STOPPED
    assert server.is_running is False
    assert server.stop_calls >= 1


def test_stop_after_worker_finish_and_cancel_during_relay_stop_leaves_pipeline_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If stop runs during relay start and relay teardown is cancelled, the
    pipeline is already stopped synchronously before awaiting stop_central_relay."""
    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=True)
    relay_entered = asyncio.Event()
    relay_release = asyncio.Event()
    stop_relay_entered = asyncio.Event()

    async def start_relay() -> None:
        relay_entered.set()
        await relay_release.wait()

    async def stop_relay() -> None:
        stop_relay_entered.set()
        await asyncio.sleep(5)

    daemon._start_central_signaling_relay = start_relay  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = stop_relay  # type: ignore[method-assign]

    async def scenario() -> None:
        task = asyncio.create_task(daemon.acquire_media())
        await asyncio.wait_for(relay_entered.wait(), timeout=5)
        await daemon.stop(goto_sleep_on_stop=False)
        relay_release.set()
        await asyncio.wait_for(stop_relay_entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert daemon.status().state == DaemonState.STOPPED
    assert server.is_running is False
    assert server.stop_calls == 1


def test_release_during_daemon_start_tears_down_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If release_media() completes after Daemon.start() checked _media_released
    (inside setup_media_server), _start_daemon tears down the pipeline."""
    from reachy_mini.daemon.commands import CommandServer

    _apply_media_return(monkeypatch)
    server = _FakeMediaServer()
    daemon = _real_daemon(server, released=False)
    daemon._status.state = DaemonState.STOPPED
    _install_fake_backend(monkeypatch, daemon)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    orig_setup_media = CommandServer.setup_media_server

    def setup_media_with_release(self: CommandServer, media_server: Any) -> None:
        orig_setup_media(self, media_server)
        # Simulate release_media() completing on another loop mid-start.
        t = threading.Thread(target=lambda: asyncio.run(daemon.release_media()))
        t.start()
        t.join(5)

    monkeypatch.setattr(CommandServer, "setup_media_server", setup_media_with_release)

    async def scenario() -> None:
        try:
            assert await daemon.start(mockup_sim=True, wake_up_on_start=False) == DaemonState.RUNNING
            assert daemon.media_released is True
            assert server.is_running is False
            assert daemon.media_available is False
        finally:
            loop = upstream.command_loop(daemon.commands) if daemon.commands is not None else None
            await daemon.stop(goto_sleep_on_stop=False)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

    asyncio.run(scenario())
    assert server.is_running is False


def test_failed_start_after_stale_worker_stops_unowned_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a stale recovery worker finishes right before a new start() fails,
    _start_daemon's finally tears down the unowned pipeline."""
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=True)

    async def noop() -> None:
        pass

    daemon._start_central_signaling_relay = noop  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = noop  # type: ignore[method-assign]

    def failing_setup(**_kwargs: Any) -> Any:
        unblock.set()
        # Give stale worker time to finish while start() is in progress.
        threading.Event().wait(0.05)
        raise RuntimeError("no motors found")

    daemon._setup_backend = failing_setup  # type: ignore[method-assign]

    async def scenario() -> None:
        recovery = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered.wait, 5)
        await daemon.stop(goto_sleep_on_stop=False)
        state = await daemon.start(mockup_sim=True, wake_up_on_start=False)
        assert state == DaemonState.ERROR
        await recovery

    asyncio.run(scenario())
    assert server.is_running is False
    assert daemon.media_available is False


def test_cancelling_acquire_still_cleans_up_when_worker_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=True)
    relay_starts = 0

    async def start_relay() -> None:
        nonlocal relay_starts
        relay_starts += 1

    async def stop_relay() -> None:
        pass

    daemon._start_central_signaling_relay = start_relay  # type: ignore[method-assign]
    daemon._stop_central_signaling_relay = stop_relay  # type: ignore[method-assign]

    async def scenario() -> None:
        task = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered.wait, 5)
        await daemon.stop(goto_sleep_on_stop=False)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        unblock.set()
        # Let the worker thread finish and run its in-thread cleanup.
        deadline = asyncio.get_running_loop().time() + 5
        while server.stop_calls == 0 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert daemon.status().state == DaemonState.STOPPED
    assert server.is_running is False
    assert server.stop_calls == 1
    assert relay_starts == 0
    assert daemon.media_available is False


def test_cancelling_acquire_without_stop_also_stops_orphaned_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_media_return(monkeypatch)
    entered = threading.Event()
    unblock = threading.Event()
    server = _FakeMediaServer(started_event=entered, allow_finish=unblock)
    daemon = _real_daemon(server, released=True)

    async def scenario() -> None:
        task = asyncio.create_task(daemon.acquire_media())
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        unblock.set()
        deadline = asyncio.get_running_loop().time() + 5
        while server.stop_calls == 0 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert server.is_running is False
    assert server.stop_calls == 1
    assert daemon.media_available is False


def test_it_is_a_core_feature() -> None:
    from reachy_bridge_runtime import main

    assert media_return.FEATURE in main.CORE_FEATURES
    assert main.FEATURES[media_return.FEATURE] is media_return.apply
