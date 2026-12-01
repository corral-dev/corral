"""Host-side recovery from stalled sends, transient bind failures and worker crashes."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
import unittest
from unittest import mock

from corral.remote import crypto, protocol
from corral.remote.config import RemoteState
from corral.remote.daemon import RemoteDaemon
from corral.remote.sessions import SessionHub
from corral.remote.transport import local as local_mod
from corral.remote.transport import writer as writer_mod


class _StalledSocket:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.finished = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, _frame: bytes) -> None:
        self.started.set()
        try:
            await self.release.wait()
        finally:
            self.finished.set()

    async def close(self) -> None:
        self.closed.set()


class _BacklogSocket:
    """Socket whose transport exposes write-buffer progress, or the lack of it."""

    def __init__(self, buffered: int, drain_per_step: int, steps: int, step: float) -> None:
        self.transport = self
        self.buffered = buffered
        self.drain_per_step = drain_per_step
        self.steps = steps
        self.step = step
        self.started = asyncio.Event()
        self.finished = asyncio.Event()
        self.closed = asyncio.Event()

    def get_write_buffer_size(self) -> int:
        return self.buffered

    async def send(self, _frame: bytes) -> None:
        self.started.set()
        try:
            for _ in range(self.steps):
                if self.buffered <= 0:
                    break
                await asyncio.sleep(self.step)
                self.buffered = max(0, self.buffered - self.drain_per_step)
        finally:
            self.finished.set()

    async def close(self) -> None:
        self.closed.set()


async def _wait_for_budget_release(budget: writer_mod.LaneBudget) -> None:
    while budget.pending_frames:
        await asyncio.sleep(0.001)


class LaneRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_send_releases_budget_after_socket_is_retired(self) -> None:
        budget = writer_mod.LaneBudget(max_bytes=32, max_frames=1)
        socket_conn = _StalledSocket()
        reset = asyncio.Event()
        writer = writer_mod.LaneWriter(
            asyncio.get_running_loop(), socket_conn, budget=budget,
            on_lane_reset=lambda _reason: reset.set(),
        )
        with (
            mock.patch.object(writer_mod, "_SEND_TIMEOUT", 0.05),
            mock.patch.object(writer_mod, "_SEND_CLOSE_TIMEOUT", 0.05),
            mock.patch.object(writer_mod.observe, "event"),
        ):
            try:
                self.assertTrue(writer.submit(b"a" * 32, b"first"))
                await asyncio.wait_for(socket_conn.started.wait(), 1)
                self.assertEqual(budget.pending_bytes, 32)
                await asyncio.wait_for(reset.wait(), 1)
                await asyncio.wait_for(socket_conn.finished.wait(), 1)
                await asyncio.wait_for(_wait_for_budget_release(budget), 1)
                self.assertTrue(socket_conn.closed.is_set())
                self.assertTrue(writer.closed)
                self.assertEqual(budget.pending_bytes, 0)
                self.assertEqual(budget.pending_frames, 0)
                replacement = _StalledSocket()
                replacement.release.set()
                successor = writer_mod.LaneWriter(
                    asyncio.get_running_loop(), replacement, budget=budget,
                )
                self.assertTrue(successor.submit(b"b" * 32, b"second"))
                await asyncio.wait_for(replacement.finished.wait(), 1)
                await asyncio.wait_for(_wait_for_budget_release(budget), 1)
                self.assertEqual(budget.pending_frames, 0)
            finally:
                socket_conn.release.set()

    async def test_send_without_drain_progress_is_retired(self) -> None:
        budget = writer_mod.LaneBudget(max_bytes=32, max_frames=1)
        socket_conn = _BacklogSocket(buffered=4096, drain_per_step=0, steps=40, step=0.02)
        reset = asyncio.Event()
        writer = writer_mod.LaneWriter(
            asyncio.get_running_loop(), socket_conn, budget=budget,
            on_lane_reset=lambda _reason: reset.set(),
        )
        with (
            mock.patch.object(writer_mod, "_SEND_STALL_SECONDS", 0.05),
            mock.patch.object(writer_mod, "_SEND_POLL_SECONDS", 0.01),
            mock.patch.object(writer_mod, "_SEND_TIMEOUT", 5.0),
            mock.patch.object(writer_mod, "_SEND_CLOSE_TIMEOUT", 0.05),
            mock.patch.object(writer_mod.observe, "event"),
        ):
            self.assertTrue(writer.submit(b"a" * 32, b"stalled"))
            await asyncio.wait_for(socket_conn.started.wait(), 1)
            await asyncio.wait_for(reset.wait(), 1)
            await asyncio.wait_for(_wait_for_budget_release(budget), 1)
            self.assertTrue(socket_conn.closed.is_set())
            self.assertEqual(budget.pending_frames, 0)

    async def test_slow_but_draining_send_survives_the_stall_window(self) -> None:
        """A slow link is not a stuck link: the window only counts time without progress."""
        budget = writer_mod.LaneBudget(max_bytes=32, max_frames=1)
        socket_conn = _BacklogSocket(buffered=4096, drain_per_step=256, steps=30, step=0.02)
        reset = asyncio.Event()
        writer = writer_mod.LaneWriter(
            asyncio.get_running_loop(), socket_conn, budget=budget,
            on_lane_reset=lambda _reason: reset.set(),
        )
        with (
            mock.patch.object(writer_mod, "_SEND_STALL_SECONDS", 0.05),
            mock.patch.object(writer_mod, "_SEND_POLL_SECONDS", 0.01),
            mock.patch.object(writer_mod, "_SEND_TIMEOUT", 0.05),
            mock.patch.object(writer_mod, "_SEND_CLOSE_TIMEOUT", 0.05),
            mock.patch.object(writer_mod.observe, "event"),
        ):
            self.assertTrue(writer.submit(b"a" * 32, b"slow"))
            await asyncio.wait_for(socket_conn.finished.wait(), 2)
            await asyncio.wait_for(_wait_for_budget_release(budget), 2)
            self.assertFalse(reset.is_set())
            self.assertFalse(socket_conn.closed.is_set())
            self.assertFalse(writer.closed)
            self.assertEqual(budget.pending_frames, 0)


    async def test_busy_event_loop_is_not_blamed_on_the_socket(self) -> None:
        """A host stall must not retire a lane; only the socket's own idleness may."""
        budget = writer_mod.LaneBudget(max_bytes=32, max_frames=1)
        socket_conn = _BacklogSocket(buffered=4096, drain_per_step=0, steps=1000, step=0.01)
        reset = asyncio.Event()
        writer = writer_mod.LaneWriter(
            asyncio.get_running_loop(), socket_conn, budget=budget,
            on_lane_reset=lambda _reason: reset.set(),
        )
        with (
            mock.patch.object(writer_mod, "_SEND_STALL_SECONDS", 0.2),
            mock.patch.object(writer_mod, "_SEND_POLL_SECONDS", 0.02),
            mock.patch.object(writer_mod, "_SEND_LOOP_LAG_SECONDS", 0.1),
            mock.patch.object(writer_mod, "_SEND_CLOSE_TIMEOUT", 0.05),
            mock.patch.object(writer_mod.observe, "event"),
        ):
            self.assertTrue(writer.submit(b"a" * 32, b"busy-host"))
            await asyncio.wait_for(socket_conn.started.wait(), 1)
            time.sleep(0.6)  # the whole event loop, watchdog included, is blocked
            await asyncio.sleep(0.05)
            self.assertFalse(reset.is_set(), "host stall was treated as a socket stall")
            await asyncio.wait_for(reset.wait(), 2)
            await asyncio.wait_for(_wait_for_budget_release(budget), 2)
            self.assertEqual(budget.pending_frames, 0)


class LocalListenerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_channel_setup_failure_does_not_leak_admission_slots(self) -> None:
        class Socket:
            remote_address = ("127.0.0.1", 12345)

            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        state = RemoteState(host_id="slots-test", host_name="fixture")
        server = local_mod.LocalServer(mock.Mock(), state, crypto.generate_private_key_bytes())
        sockets = [Socket() for _ in range(local_mod._MAX_LOCAL_CHANNELS + 2)]
        with (
            mock.patch.object(local_mod, "HostChannel", side_effect=OSError("setup failed")) as channel,
            mock.patch.object(local_mod.observe, "event"),
            mock.patch.object(local_mod.observe, "log_exception"),
        ):
            for socket_conn in sockets:
                try:
                    await server._handle(socket_conn)
                except OSError:
                    pass  # The old implementation leaks this slot before cleanup.
        self.assertEqual(channel.call_count, len(sockets))
        self.assertEqual(server._channels, 0)
        self.assertTrue(all(socket_conn.closed for socket_conn in sockets))

    async def test_failed_setup_releases_slot_before_slow_socket_close(self) -> None:
        class SlowSocket:
            remote_address = ("127.0.0.1", 12345)

            def __init__(self) -> None:
                self.closing = asyncio.Event()
                self.release = asyncio.Event()

            async def close(self) -> None:
                self.closing.set()
                await self.release.wait()

        state = RemoteState(host_id="failed-close-test", host_name="fixture")
        server = local_mod.LocalServer(mock.Mock(), state, crypto.generate_private_key_bytes())
        socket_conn = SlowSocket()
        with (
            mock.patch.object(local_mod, "HostChannel", side_effect=OSError("setup failed")),
            mock.patch.object(local_mod.observe, "log_exception"),
        ):
            task = asyncio.create_task(server._handle(socket_conn))
            try:
                await asyncio.wait_for(socket_conn.closing.wait(), 1)
                self.assertEqual(server._channels, 0)
            finally:
                socket_conn.release.set()
                await asyncio.wait_for(task, 1)

    async def test_overflow_socket_close_does_not_hold_admission_lock(self) -> None:
        class SlowSocket:
            remote_address = ("127.0.0.1", 12345)

            def __init__(self) -> None:
                self.closing = asyncio.Event()
                self.release = asyncio.Event()

            async def close(self) -> None:
                self.closing.set()
                await self.release.wait()

        state = RemoteState(host_id="overflow-test", host_name="fixture")
        server = local_mod.LocalServer(mock.Mock(), state, crypto.generate_private_key_bytes())
        server._channels = local_mod._MAX_LOCAL_CHANNELS
        socket_conn = SlowSocket()
        with mock.patch.object(local_mod.observe, "event"):
            task = asyncio.create_task(server._handle(socket_conn))
            try:
                await asyncio.wait_for(socket_conn.closing.wait(), 1)
                self.assertFalse(server._channels_lock.locked())
            finally:
                socket_conn.release.set()
                await asyncio.wait_for(task, 1)

    async def test_listener_retries_after_a_transient_port_conflict(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("0.0.0.0", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        state = RemoteState(host_id="listener-test", host_name="fixture", local_port=port)
        server = local_mod.LocalServer(mock.Mock(), state, crypto.generate_private_key_bytes())
        stop = asyncio.Event()
        failed = asyncio.Event()
        listening = asyncio.Event()

        def record(event: str, **_fields: object) -> None:
            if event == "remote_local_listen_failed":
                failed.set()
            elif event == "remote_local_listening":
                listening.set()

        with (
            mock.patch.object(local_mod, "_LISTEN_RETRY_SECONDS", 0.05, create=True),
            mock.patch.object(local_mod.observe, "event", side_effect=record),
        ):
            task = asyncio.create_task(server.run(stop))
            try:
                await asyncio.wait_for(failed.wait(), 2)
                blocker.close()
                await asyncio.wait_for(listening.wait(), 2)
                self.assertEqual(server.port, port)
                self.assertFalse(server.listen_failed)
                websockets = local_mod._websockets()
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}", subprotocols=[protocol.SUBPROTOCOL],
                ) as connection:
                    frame = await asyncio.wait_for(connection.recv(), 1)
                    self.assertEqual(protocol.decode_frame(frame)[0], protocol.FRAME_DEVICE_OPEN)
            finally:
                blocker.close()
                stop.set()
                await asyncio.wait_for(task, 2)

    async def test_stop_interrupts_listener_retry_without_reopening(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("0.0.0.0", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        state = RemoteState(host_id="stop-test", host_name="fixture", local_port=port)
        server = local_mod.LocalServer(mock.Mock(), state, crypto.generate_private_key_bytes())
        stop, failed = asyncio.Event(), asyncio.Event()

        def record(event: str, **_fields: object) -> None:
            if event == "remote_local_listen_failed":
                failed.set()

        with (
            mock.patch.object(local_mod, "_LISTEN_RETRY_SECONDS", 30.0),
            mock.patch.object(local_mod.observe, "event", side_effect=record),
        ):
            task = asyncio.create_task(server.run(stop))
            try:
                await asyncio.wait_for(failed.wait(), 2)
                stop.set()
                await asyncio.wait_for(task, 1)
                self.assertEqual(server.port, 0)
                self.assertIsNone(server._server)
            finally:
                blocker.close()
                stop.set()
                if not task.done():
                    await asyncio.wait_for(task, 1)


class TransportSupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_exception_restarts_without_restarting_host(self) -> None:
        daemon = RemoteDaemon.__new__(RemoteDaemon)
        stop = asyncio.Event()
        recovered = asyncio.Event()
        calls = 0

        async def run_transport(stop_event: asyncio.Event) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("temporary transport failure")
            recovered.set()
            await stop_event.wait()

        with (
            mock.patch("corral.remote.daemon._TRANSPORT_RETRY_SECONDS", 0.01, create=True),
            mock.patch.object(writer_mod.observe, "log_exception") as log_error,
        ):
            runner = getattr(daemon, "_supervise_transport", None)
            self.assertIsNotNone(runner, "transport tasks need a retry supervisor")
            task = asyncio.create_task(runner("local", run_transport, stop))
            try:
                await asyncio.wait_for(recovered.wait(), 1)
                self.assertEqual(calls, 2)
                log_error.assert_called_once()
            finally:
                stop.set()
                await asyncio.wait_for(task, 1)

    async def test_daemon_restarts_transport_while_initial_scan_is_blocked(self) -> None:
        daemon = RemoteDaemon.__new__(RemoteDaemon)
        scan_release = threading.Event()
        local_started, relay_recovered = asyncio.Event(), asyncio.Event()
        stops: list[asyncio.Event] = []
        relay_calls = 0
        daemon.state = RemoteState(host_id="daemon-test", host_name="fixture")
        daemon.hub = mock.Mock()
        daemon.hub.start.side_effect = lambda: scan_release.wait(3)
        daemon.service = mock.Mock()
        daemon.mdns = None
        daemon.local = mock.Mock()
        daemon.relay = mock.Mock()
        daemon.local.listen_failed = False

        async def local_run(stop: asyncio.Event) -> None:
            stops.append(stop)
            local_started.set()
            await stop.wait()

        async def relay_run(stop: asyncio.Event) -> None:
            nonlocal relay_calls
            relay_calls += 1
            if relay_calls == 1:
                raise OSError("relay failed")
            relay_recovered.set()
            await stop.wait()

        async def idle_loop(stop: asyncio.Event) -> None:
            await stop.wait()

        daemon.local.run = local_run
        daemon.relay.run = relay_run
        daemon._reconcile_loop = idle_loop
        daemon._install_watch_loop = idle_loop
        loop = asyncio.get_running_loop()
        with (
            mock.patch.object(loop, "add_signal_handler"),
            mock.patch("corral.remote.daemon._TRANSPORT_RETRY_SECONDS", 0.01),
            mock.patch("corral.remote.daemon.remote_config.write_status_snapshot"),
            mock.patch("corral.remote.daemon.remote_config.write_pid"),
            mock.patch("corral.remote.daemon.remote_config.clear_pid"),
            mock.patch("corral.remote.daemon.remote_config.clear_status_snapshot"),
            mock.patch.object(writer_mod.observe, "event"),
            mock.patch.object(writer_mod.observe, "log_exception"),
        ):
            task = asyncio.create_task(daemon.run())
            try:
                await asyncio.wait_for(local_started.wait(), 1)
                await asyncio.wait_for(relay_recovered.wait(), 1)
                self.assertFalse(scan_release.is_set())
                self.assertEqual(relay_calls, 2)
            finally:
                scan_release.set()
                if stops:
                    stops[0].set()
                await asyncio.wait_for(task, 3)
            daemon.hub.stop.assert_called_once()
            daemon.service.stop.assert_called_once()

    async def test_stop_cancels_transport_retry(self) -> None:
        daemon = RemoteDaemon.__new__(RemoteDaemon)
        stop, failed = asyncio.Event(), asyncio.Event()
        calls = 0

        async def run_transport(_stop: asyncio.Event) -> None:
            nonlocal calls
            calls += 1
            failed.set()
            raise OSError("temporary transport failure")

        with (
            mock.patch("corral.remote.daemon._TRANSPORT_RETRY_SECONDS", 30.0, create=True),
            mock.patch.object(writer_mod.observe, "log_exception"),
        ):
            runner = getattr(daemon, "_supervise_transport", None)
            self.assertIsNotNone(runner, "transport tasks need a retry supervisor")
            task = asyncio.create_task(runner("local", run_transport, stop))
            await asyncio.wait_for(failed.wait(), 1)
            stop.set()
            await asyncio.wait_for(task, 1)
            self.assertEqual(calls, 1)


class WorkerRecoveryTests(unittest.TestCase):
    def test_worker_failure_is_logged_and_retried_without_restarting_service(self) -> None:
        hub = SessionHub.__new__(SessionHub)
        hub._stop = threading.Event()
        retried = threading.Event()
        calls = 0

        def worker() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("temporary store failure")
            retried.set()
            hub._stop.wait(2)

        with (
            mock.patch.object(writer_mod.observe, "log_exception") as log_error,
            mock.patch("corral.remote.sessions._WORKER_RETRY_SECONDS", 0.01, create=True),
        ):
            runner = getattr(hub, "_supervise_worker", None)
            self.assertIsNotNone(runner, "remote workers need a retry supervisor")
            thread = threading.Thread(target=runner, args=(worker,), daemon=True)
            thread.start()
            try:
                self.assertTrue(retried.wait(1))
                self.assertEqual(calls, 2)
                log_error.assert_called_once()
            finally:
                hub._stop.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_state_failure_keeps_pending_title_updates_for_retry(self) -> None:
        hub = SessionHub.__new__(SessionHub)
        hub._stop = threading.Event()
        hub._state_wake = threading.Event()
        hub._state_wake.set()
        hub._scan_results_lock = threading.Lock()
        hub._scan_changed = True
        hub._scan_title_keys = {"fixture-session"}
        hub._sessions_watchers = 0
        hub.store = mock.Mock()
        hub.store.refresh_state.return_value = False
        hub.store.all_sessions.return_value = []
        hub._follow_key_migrations = mock.Mock(side_effect=[OSError("temporary state failure"), None])
        hub._announce_key_migrations = mock.Mock()
        hub._reconcile_terminal_owners = mock.Mock()
        hub._detect_attention_changes = mock.Mock()
        hub._detect_live_changes = mock.Mock()
        hub._detect_status_changes = mock.Mock()
        hub._detect_marker_changes = mock.Mock(return_value=False)
        delivered: list[set[str]] = []

        def emit(keys: set[str]) -> None:
            delivered.append(keys)
            hub._stop.set()

        hub._emit_title_events = emit
        with (
            mock.patch("corral.remote.sessions._WORKER_RETRY_SECONDS", 0.01),
            mock.patch.object(writer_mod.observe, "log_exception") as log_error,
        ):
            thread = threading.Thread(target=hub._supervise_worker, args=(hub._state_loop,), daemon=True)
            thread.start()
            try:
                thread.join(2)
                self.assertFalse(thread.is_alive(), "state worker did not publish the pending title")
                self.assertEqual(delivered, [{"fixture-session"}])
                log_error.assert_called_once()
            finally:
                hub._stop.set()
                hub._state_wake.set()
                thread.join(1)

    def test_refresh_failure_retries_without_duplicating_state_worker(self) -> None:
        hub = SessionHub.__new__(SessionHub)
        hub._stop = threading.Event()
        hub._lock = threading.Lock()
        hub._state_thread = None
        hub._state_wake = threading.Event()
        hub._loading_done = threading.Event()
        hub._loading_done.set()
        hub._history_watcher = None
        hub._scan_backoff = mock.Mock()
        hub._scan_backoff.stretch.side_effect = lambda reconcile, gap: (reconcile, gap)
        hub._search_demanded_at = 0.0
        hub.store = mock.Mock()
        state_started = threading.Event()
        recovered = threading.Event()
        state_starts = 0
        ticks = 0

        def state_worker() -> None:
            nonlocal state_starts
            state_starts += 1
            state_started.set()
            hub._stop.wait(3)

        def tick(_now: float) -> None:
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                raise OSError("temporary database failure")
            recovered.set()
            hub._stop.set()

        hub._state_loop = state_worker
        hub._tick_idle_reclamation = tick
        with (
            mock.patch("corral.schedprio.demote_background"),
            mock.patch("corral.remote.sessions._scan_index_stamp", return_value=None),
            mock.patch("corral.remote.sessions._STATE_TICK", 0.01),
            mock.patch("corral.remote.sessions._WORKER_RETRY_SECONDS", 0.01),
            mock.patch.object(writer_mod.observe, "log_exception") as log_error,
        ):
            thread = threading.Thread(target=hub._supervise_worker, args=(hub._refresh_loop,), daemon=True)
            thread.start()
            try:
                self.assertTrue(state_started.wait(1))
                self.assertTrue(recovered.wait(2))
            finally:
                hub._stop.set()
                thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(state_starts, 1)
            self.assertEqual(ticks, 2)
            log_error.assert_called_once()
