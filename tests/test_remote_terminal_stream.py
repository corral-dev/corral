"""Desktop raw terminal stream: snapshot + ordered output, widest-viewer sizing."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from corral import embed
from corral.remote import protocol, ratelimit
from corral.remote import terminal_stream as ts
from corral.remote.service import _READONLY_METHODS, Connection, RemoteService
from corral.terminal_navigation_state import NavigationFrame

_STATE = "120|30|4|7|1|0|1|0|1|0|0|1|0|0|1|0|29|bar|1"


class PureHelperTests(unittest.TestCase):
    def test_control_output_unescape_keeps_utf8_and_restores_controls(self) -> None:
        raw = b"\\033[1m\xe4\xb8\xad\\134x\\015\\012"
        self.assertEqual(embed.unescape_control_output(raw), b"\x1b[1m\xe4\xb8\xad\\x\r\n")
        self.assertEqual(embed.unescape_control_output(b"plain"), b"plain")

    def test_pane_state_modes_restore_cursor_keys_mouse_and_shape(self) -> None:
        state = ts.PaneState(_STATE)
        self.assertEqual((state.cols, state.rows, state.cursor_x, state.cursor_y), (120, 30, 4, 7))
        modes = state.modes().decode()
        self.assertIn("\x1b[8;5H", modes)
        self.assertIn("\x1b[?1h", modes)  # application cursor keys
        self.assertIn("\x1b[?1000h", modes)
        self.assertIn("\x1b[?1006h", modes)
        self.assertIn("\x1b[5 q", modes)  # blinking bar
        self.assertNotIn("r", modes.split("H")[0])  # full-screen region is not re-sent

    def test_theme_report_is_osc_11_then_10_and_needs_a_background(self) -> None:
        self.assertEqual(
            ts.theme_report("#FFFFFF", "#1f2328"),
            b"\x1b]11;rgb:ffff/ffff/ffff\x07\x1b]10;rgb:1f1f/2323/2828\x07",
        )
        self.assertEqual(ts.theme_report("14171f"), b"\x1b]11;rgb:1414/1717/1f1f\x07")
        self.assertIsNone(ts.theme_report("", "#ffffff"))
        self.assertIsNone(ts.theme_report("white"))

    def test_snapshot_joins_lines_and_enters_alternate_screen_when_on(self) -> None:
        state = ts.PaneState(_STATE.replace("|1|0|1|0|1|", "|1|1|1|0|1|", 1))
        data = ts.build_snapshot(state, ["main 1", "main 2"], ["alt"]).decode()
        self.assertIn("main 1\x1b[0m\r\nmain 2", data)
        self.assertLess(data.index("main 2"), data.index("\x1b[?1049h"))
        self.assertLess(data.index("\x1b[?1049h"), data.index("alt"))


class FlushPacingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stream = ts.TerminalStream("pi:a", "pane-a", lambda payload: None, lambda: "pane-a")

    def _pending(self, count: int) -> None:
        self.stream._on_data("%1", b"x" * count, 1)

    def test_first_pending_output_after_idle_does_not_wait(self) -> None:
        self._pending(1)
        self.assertEqual(self.stream._coalesce_delay(0.0, 100.0), 0.0)

    def test_only_small_successive_output_uses_remaining_window(self) -> None:
        self._pending(32)
        self.assertAlmostEqual(self.stream._coalesce_delay(100.0, 100.004), 0.008)
        self.assertEqual(self.stream._coalesce_delay(100.0, 100.02), 0.0)

    def test_large_or_empty_burst_does_not_wait(self) -> None:
        self.assertEqual(self.stream._coalesce_delay(100.0, 100.001), 0.0)
        self._pending(ts._COALESCE_MAX_PENDING_BYTES)
        self.assertEqual(self.stream._coalesce_delay(100.0, 100.001), 0.0)


class _FakeChannel:
    """Ordered responses whose barrier the test controls."""

    def __init__(self) -> None:
        self.dead = False
        self.on_data = None
        self.output_seq = 0
        self.capture_lines = ["hello"]

    def request_ordered(self, *args, timeout=0):
        if args[0] == "display-message":
            return [_STATE], self.output_seq
        return list(self.capture_lines), self.output_seq

    def request(self, *args, timeout=0):
        return ["120|30"]


class BarrierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[dict] = []
        self.channel = _FakeChannel()
        self.stream = ts.TerminalStream("claude:a", "pane-a", self.events.append, lambda: "pane-a")
        self.stream._channel = self.channel
        patch = mock.patch.object(embed, "active_channel", return_value=self.channel)
        patch.start()
        self.addCleanup(patch.stop)

    def _feed(self, seq: int, data: bytes) -> None:
        self.channel.output_seq = seq
        self.stream._on_data("%1", data, seq)

    def test_requested_retention_is_bounded_and_does_not_shrink_on_reconnect(self) -> None:
        self.stream.request_snapshot(history_lines=100_000)
        self.assertEqual(self.stream._history_lines, 10_000)
        self.stream.request_snapshot()
        self.assertEqual(self.stream._history_lines, 10_000)
        with mock.patch.object(self.channel, "request_ordered", wraps=self.channel.request_ordered) as commands:
            self.stream._snapshot()
        capture = next(call.args for call in commands.call_args_list if call.args[0] == "capture-pane")
        self.assertIn("-J", capture)
        self.assertIn("-10000", capture)

    def test_output_already_in_the_capture_is_not_sent_again(self) -> None:
        self._feed(1, b"before")
        self._feed(2, b"also-before")
        self.channel.output_seq = 2
        self.stream._snapshot()
        self._feed(3, b"after")
        self.stream._flush()
        kinds = [(e["kind"], e["seq"]) for e in self.events]
        self.assertEqual(kinds, [("snapshot", 1), ("output", 2)])
        self.assertEqual(base64.b64decode(self.events[1]["data"]), b"after")
        self.assertEqual((self.events[0]["cols"], self.events[0]["rows"]), (120, 30))

    def test_slow_tick_size_probe_does_not_stall_live_output_or_snapshot_ordering(self) -> None:
        first_snapshot = threading.Event()
        probe_started = threading.Event()
        release_probe = threading.Event()
        events_ready = threading.Event()
        resized_ready = threading.Event()

        def on_event(payload: dict) -> None:
            self.events.append(payload)
            if payload.get("kind") == "snapshot" and payload.get("seq") == 1:
                first_snapshot.set()
            elif payload.get("kind") == "output":
                events_ready.set()
            elif payload.get("kind") == "snapshot" and payload.get("seq", 0) >= 3:
                resized_ready.set()

        class _SlowProbeChannel(_FakeChannel):
            def request(self, *args, timeout=0):
                if not first_snapshot.is_set():
                    return ["120|30"]
                probe_started.set()
                release_probe.wait(5.0)
                return ["100|30"]

        channel = _SlowProbeChannel()
        stream = ts.TerminalStream("pi:a", "pane-a", on_event, lambda: "pane-a")
        stream._channel = channel
        with mock.patch.object(embed, "active_channel", return_value=channel), \
             mock.patch.object(ts, "_TICK_SECONDS", 0.05):
            stream.start()
            try:
                self.assertTrue(first_snapshot.wait(3.0), "initial snapshot did not arrive")
                self.assertTrue(probe_started.wait(3.0), "background size probe did not start")
                started = time.monotonic()
                channel.output_seq = 1
                stream._on_data("%1", b"live-while-probing", 1)
                self.assertTrue(events_ready.wait(0.5), "live output stalled behind slow _tick probe")
                self.assertLess(time.monotonic() - started, 0.5)

                release_probe.set()
                self.assertTrue(resized_ready.wait(3.0), "resized snapshot did not arrive after probe")
            finally:
                release_probe.set()
                stream.stop()
                stream._thread.join(timeout=2.0)

        kinds = [e["kind"] for e in self.events]
        self.assertEqual(kinds[:3], ["snapshot", "output", "snapshot"])
        self.assertEqual([e["seq"] for e in self.events[:3]], [1, 2, 3])
        self.assertEqual(base64.b64decode(self.events[1]["data"]), b"live-while-probing")

    def test_native_navigation_holds_frames_then_discards_intermediate_bytes(self) -> None:
        self.stream._snapshot()
        before = list(self.events)
        self._feed(1, b"intermediate native Find editor")
        with mock.patch.object(ts, "frame_state", return_value=NavigationFrame("search", True)):
            self.stream._flush()
            self.stream._snapshot()
        self.assertEqual(self.events, before)
        self.assertEqual(self.stream._barrier, 0)
        self.channel.capture_lines = ["selected native prompt", "draft preserved"]
        with mock.patch.object(ts, "frame_state", return_value=NavigationFrame("finished", False)):
            self.stream._flush()
            self.assertEqual(self.events, before)
            self.stream._snapshot()
            self._feed(2, b"ordinary next output")
            self.stream._flush()
        self.assertEqual([event["seq"] for event in self.events], [1, 2, 3])
        self.assertIn(b"selected native prompt", base64.b64decode(self.events[1]["data"]))
        self.assertNotIn(b"Find editor", b"".join(base64.b64decode(e["data"]) for e in self.events))
        self.assertEqual(base64.b64decode(self.events[2]["data"]), b"ordinary next output")

    def test_capture_straddling_a_navigation_epoch_is_never_published(self) -> None:
        self.stream._snapshot()
        self._feed(1, b"pending native search")
        with mock.patch.object(ts, "frame_state", side_effect=[NavigationFrame(), NavigationFrame("search", True)]):
            self.stream._snapshot()
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.stream._barrier, 0)
        self.assertTrue(self.stream._need_snapshot.is_set())

    def test_oversized_optional_history_does_not_break_live_sequence_or_output(self) -> None:
        self.stream._snapshot()
        self._feed(1, b"pending ordinary output")
        self.stream.request_snapshot(history_lines=10_000)
        self.channel.capture_lines = ["\x1b[38;2;120;140;160m" + "x" * 360] * 10_000
        self.stream._snapshot()
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.stream._history_lines, ts.HISTORY_LINES)
        self.assertEqual(self.stream._barrier, 0)
        self.stream._flush()
        self._feed(2, b"next normal output")
        self.stream._flush()
        self.assertEqual([event["seq"] for event in self.events], [1, 2, 3])
        self.assertEqual(base64.b64decode(self.events[1]["data"]), b"pending ordinary output")
        self.assertEqual(base64.b64decode(self.events[2]["data"]), b"next normal output")
        for event in self.events:
            protocol.dumps(protocol.event("term:claude:a", event))

    def test_sequence_numbers_are_consecutive_across_kinds(self) -> None:
        self.stream._snapshot()
        for seq in range(1, 4):
            self._feed(seq, b"x%d" % seq)
            self.stream._flush()
        self.stream._snapshot()
        self.assertEqual([e["seq"] for e in self.events], [1, 2, 3, 4, 5])

    def test_large_burst_is_split_into_bounded_events(self) -> None:
        self.stream._snapshot()
        self._feed(1, b"a" * (ts._MAX_EVENT_BYTES * 2 + 10))
        self.stream._flush()
        outputs = [e for e in self.events if e["kind"] == "output"]
        self.assertEqual(len(outputs), 3)
        self.assertEqual(sum(len(base64.b64decode(e["data"])) for e in outputs), ts._MAX_EVENT_BYTES * 2 + 10)

    def test_unhosted_session_ends_the_stream(self) -> None:
        stream = ts.TerminalStream("claude:b", "gone", self.events.append, lambda: "")
        with mock.patch.object(embed, "active_channel", return_value=None):
            stream._snapshot()
        self.assertEqual(self.events[-1]["kind"], "ended")

    def test_start_publishes_the_first_screen_without_waiting_a_tick(self) -> None:
        """A cold attach must not pay the worker's one-second idle wait.

        Measured on this host 2026-11-16: without the start wake the first
        snapshot lands at 1030-1140 ms, with it at 18-64 ms. The assertion
        stays far below `_TICK_SECONDS` so a regression fails loudly on any
        machine instead of only on a quiet one.
        """
        started = time.monotonic()
        self.stream.start()
        self.addCleanup(self.stream.stop)
        deadline = started + ts._TICK_SECONDS / 2
        while time.monotonic() < deadline and not self.events:
            time.sleep(0.01)
        self.assertTrue(self.events, "first snapshot waited for the tick sleep")
        self.assertLess(time.monotonic() - started, ts._TICK_SECONDS / 2)


class _TerminalHub:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def terminal_attach(self, key, viewer, cols, rows, *, vote, active=True):
        self.calls.append(("attach", key, cols, rows, vote))
        return {"cols": cols, "rows": rows}

    def terminal_resize(self, key, viewer, cols, rows, *, vote, active=True):
        self.calls.append(("resize", key, cols, rows, vote))
        return {"cols": cols, "rows": rows}

    def terminal_resync(self, key, **kwargs):
        self.calls.append(("resync", key, kwargs) if kwargs else ("resync", key))

    def terminal_theme(self, key, report):
        self.calls.append(("theme", key, report))

    def terminal_input(self, key, data, viewer="", *, passive=False):
        self.calls.append(("input", key, data))

    def terminal_detach(self, key, viewer):
        self.calls.append(("detach", key))

    def terminal_peek(self, key):
        self.calls.append(("peek", key))
        import base64 as _base64

        return {"cols": 80, "rows": 24, "data": _base64.b64encode(b"peek").decode("ascii")}


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        from test_remote_service import FakeHub

        class Hub(_TerminalHub, FakeHub):
            def __init__(self) -> None:
                FakeHub.__init__(self)
                _TerminalHub.__init__(self)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        lan = mock.patch("corral.remote.lan.local_hints", return_value=[])
        lan.start()
        self.addCleanup(lan.stop)
        ratelimit.TERMINAL_TYPING.reset()
        self.hub = Hub()
        self.service = RemoteService(self.hub)  # type: ignore[arg-type]
        self.sent: list[dict] = []

    def _paired(self, mode: str = "full") -> Connection:
        code = self.service.begin_pairing(mode=mode)
        connection = Connection("ab" * 32, self.sent.append)
        self.service.attach(connection)
        self._call(connection, protocol.M_PAIR, {"code": code, "name": "Mac"})
        return connection

    def _call(self, connection: Connection, method: str, params: dict | None = None) -> dict:
        self.sent.clear()
        self.service.handle(connection, protocol.request(1, method, params or {}))
        return self.sent[-1]

    def test_capability_is_advertised(self) -> None:
        connection = self._paired()
        hello = self._call(connection, protocol.M_HELLO, {"name": "Mac"})
        self.assertTrue(hello["d"]["capabilities"][protocol.CAPABILITY_TERMINAL_STREAM])

    def test_attach_votes_and_reattach_resyncs(self) -> None:
        connection = self._paired()
        reply = self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "codex:a", "cols": 132, "rows": 40})
        self.assertTrue(reply["ok"])
        self.assertIn(("attach", "codex:a", 132, 40, True), self.hub.calls)
        self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "codex:a", "cols": 100, "rows": 40})
        self.assertIn(("resize", "codex:a", 100, 40, True), self.hub.calls)
        self.assertIn(("resync", "codex:a"), self.hub.calls)

    def test_readonly_device_watches_without_a_size_vote_and_cannot_type(self) -> None:
        connection = self._paired(mode="readonly")
        self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "codex:a", "cols": 132, "rows": 40})
        self.assertIn(("attach", "codex:a", 132, 40, False), self.hub.calls)
        blocked = self._call(connection, protocol.M_TERMINAL_INPUT, {"key": "codex:a", "data": "aGk="})
        self.assertEqual(blocked["e"]["code"], protocol.E_UNAUTHORIZED)
        self.assertNotIn(protocol.M_TERMINAL_INPUT, _READONLY_METHODS)

    def test_attach_and_theme_report_the_viewer_colours(self) -> None:
        connection = self._paired()
        light = ts.theme_report("#ffffff", "#1f2328")
        self._call(connection, protocol.M_TERMINAL_ATTACH,
                   {"key": "codex:a", "cols": 80, "rows": 24, "background": "#ffffff", "foreground": "#1f2328"})
        self.assertIn(("theme", "codex:a", light), self.hub.calls)
        reply = self._call(connection, protocol.M_TERMINAL_THEME, {"key": "codex:a", "background": "#14171f"})
        self.assertTrue(reply["ok"])
        self.assertIn(("theme", "codex:a", ts.theme_report("#14171f")), self.hub.calls)
        bad = self._call(connection, protocol.M_TERMINAL_THEME, {"key": "codex:a", "background": "dark"})
        self.assertEqual(bad["e"]["code"], protocol.E_USAGE)

    def test_readonly_device_does_not_report_colours(self) -> None:
        connection = self._paired(mode="readonly")
        self._call(connection, protocol.M_TERMINAL_ATTACH,
                   {"key": "codex:a", "cols": 80, "rows": 24, "background": "#ffffff"})
        self.assertFalse([c for c in self.hub.calls if c[0] == "theme"])
        blocked = self._call(connection, protocol.M_TERMINAL_THEME, {"key": "codex:a", "background": "#ffffff"})
        self.assertEqual(blocked["e"]["code"], protocol.E_UNAUTHORIZED)

    def test_readonly_can_request_retained_text_without_input_or_a_size_vote(self) -> None:
        connection = self._paired(mode="readonly")
        reply = self._call(connection, protocol.M_TERMINAL_RESYNC, {"key": "codex:a", "history": 10_000})
        self.assertTrue(reply["ok"])
        self.assertIn(("resync", "codex:a", {"history_lines": 10_000}), self.hub.calls)
        bad = self._call(connection, protocol.M_TERMINAL_RESYNC, {"key": "codex:a", "history": 10_001})
        self.assertTrue(bad["ok"])
        self.assertEqual(self.hub.calls[-1], ("resync", "codex:a", {"history_lines": 10_000}))
        self.assertFalse([c for c in self.hub.calls if c[0] in {"input", "resize", "attach"}])

    def test_bad_size_is_a_usage_error(self) -> None:
        connection = self._paired()
        reply = self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "codex:a", "cols": 0, "rows": 40})
        self.assertEqual(reply["e"]["code"], protocol.E_USAGE)

    def test_input_is_raw_bytes(self) -> None:
        connection = self._paired()
        data = base64.b64encode(b"\x1b[A\x03").decode()
        self.assertTrue(self._call(connection, protocol.M_TERMINAL_INPUT, {"key": "codex:a", "data": data})["ok"])
        self.assertIn(("input", "codex:a", b"\x1b[A\x03"), self.hub.calls)

    def test_disconnect_withdraws_the_viewer(self) -> None:
        connection = self._paired()
        self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "codex:a", "cols": 80, "rows": 24})
        self.service.detach(connection)
        self.assertIn(("detach", "codex:a"), self.hub.calls)

    def test_stream_events_use_the_data_plane(self) -> None:
        connection = self._paired()
        data_frames: list[dict] = []
        connection.data_send = data_frames.append
        self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "codex:a", "cols": 80, "rows": 24})
        self.service._dispatch_event("term:codex:a", {"kind": "output", "seq": 1, "data": ""})
        self.assertEqual(data_frames[-1]["c"], "term:codex:a")

    def test_peek_returns_a_snapshot_without_voting_or_subscribing(self) -> None:
        connection = self._paired()
        reply = self._call(connection, protocol.M_TERMINAL_PEEK, {"key": "codex:a"})
        self.assertTrue(reply["ok"])
        self.assertEqual(
            (reply["d"]["cols"], reply["d"]["rows"]),
            (80, 24),
        )
        self.assertEqual(base64.b64decode(reply["d"]["data"]), b"peek")
        self.assertIn(("peek", "codex:a"), self.hub.calls)
        # No size vote, no channel subscription, no follow-up snapshot request.
        self.assertFalse([c for c in self.hub.calls if c[0] in ("attach", "resize", "resync")])
        self.assertNotIn("term:codex:a", connection.channels)
        self.assertIn(protocol.M_TERMINAL_PEEK, _READONLY_METHODS)

    def test_peek_is_readable_without_a_size_vote_and_rejects_shell_keys(self) -> None:
        connection = self._paired(mode="readonly")
        reply = self._call(connection, protocol.M_TERMINAL_PEEK, {"key": "codex:a"})
        self.assertTrue(reply["ok"])
        self.assertIn(("peek", "codex:a"), self.hub.calls)
        blocked = self._call(connection, protocol.M_TERMINAL_PEEK, {"key": "shell:1234abcd"})
        self.assertEqual(blocked["e"]["code"], protocol.E_UNAUTHORIZED)


@unittest.skipUnless(shutil.which("tmux"), "needs real tmux")
class RealTmuxStreamTests(unittest.TestCase):
    SOCKET = "corral-test-stream"
    SESSION = "stream-it"

    def setUp(self) -> None:
        subprocess.run(["tmux", "-L", self.SOCKET, "kill-server"], capture_output=True)
        subprocess.run(
            ["tmux", "-L", self.SOCKET, "-f", "/dev/null", "new-session", "-d", "-s", self.SESSION,
             "-x", "80", "-y", "24", "/bin/sh"],
            check=True, capture_output=True,
        )
        self.addCleanup(subprocess.run, ["tmux", "-L", self.SOCKET, "kill-server"], capture_output=True)
        for target, value in (
            ("_BASE_ARGV", ("tmux", "-L", self.SOCKET)),
            ("tmux_argv", lambda name=None: ("tmux", "-L", self.SOCKET)),
        ):
            patch = mock.patch.object(embed.keepalive, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(embed.close_channel)
        self.events: list[dict] = []
        self.lock = threading.Lock()
        self.stream = ts.TerminalStream("claude:it", self.SESSION, self._emit, lambda: self.SESSION)
        self.addCleanup(self.stream.stop)
        time.sleep(0.3)

    def _emit(self, payload: dict) -> None:
        with self.lock:
            self.events.append(payload)

    def _wait(self, predicate, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                found = [e for e in self.events if predicate(e)]
            if found:
                return found[-1]
            time.sleep(0.05)
        self.fail(f"no matching event in {timeout}s: {[e['kind'] for e in self.events]}")

    def _stream_text(self) -> bytes:
        with self.lock:
            return b"".join(base64.b64decode(e.get("data", "")) for e in self.events)

    def test_snapshot_then_live_output_in_order(self) -> None:
        subprocess.run(["tmux", "-L", self.SOCKET, "send-keys", "-t", self.SESSION,
                        "printf 'mark-%s\\n' before", "Enter"], check=True)
        time.sleep(0.4)
        self.stream.start()
        snapshot = self._wait(lambda e: e["kind"] == "snapshot")
        self.assertEqual((snapshot["cols"], snapshot["rows"]), (80, 24))
        self.assertIn(b"mark-before", base64.b64decode(snapshot["data"]))
        self.assertTrue(self.stream.send_input(b"printf 'live-%s\\n' after\r"))
        self._wait(lambda e: e["kind"] == "output" and b"live-after" in base64.b64decode(e["data"]))
        with self.lock:
            seqs = [e["seq"] for e in self.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        # Raw stream: the shell echo carries real escape/control bytes, not tmux key names.
        self.assertIn(b"\r\n", self._stream_text())

    def test_desktop_vote_resizes_pane_and_resnapshots(self) -> None:
        self.stream.start()
        self._wait(lambda e: e["kind"] == "snapshot")
        effective = self.stream.vote("remote:mac:1", 132, 40)
        self.assertEqual(effective, (132, 40))
        snapshot = self._wait(lambda e: e["kind"] == "snapshot" and e["cols"] == 132)
        self.assertEqual(snapshot["rows"], 40)
        self.assertEqual(embed.pane_size(self.SESSION), (132, 40))
        # The user moves to a TUI window: a background Mac renewal keeps its grid.
        self.addCleanup(embed.release_host_view, self.SESSION, "tui:1")
        embed.desired_host_size(self.SESSION, "tui:1", 160, 30, time.time())
        self.assertEqual(self.stream.vote("remote:mac:1", 132, 40, active=False), (160, 30))
        self._wait(lambda e: e["kind"] == "snapshot" and e["cols"] == 160 and e["rows"] == 30)
        self.assertEqual(embed.pane_size(self.SESSION), (160, 30))
        # Back on the Mac (window became key, or typing): the pane follows it.
        self.stream.activate("remote:mac:1")
        self._wait(lambda e: e["kind"] == "snapshot" and e["cols"] == 132 and e["rows"] == 40)
        self.assertEqual(embed.pane_size(self.SESSION), (132, 40))
        self.stream.withdraw("remote:mac:1")

    def test_aliases_keep_one_live_channel_and_stable_grid_after_partial_detach(self) -> None:
        from corral.remote.sessions import SessionHub

        events = []
        hub = SessionHub(scan_limit=1)
        self.addCleanup(hub.stop)
        hub._on_event = lambda channel, payload: events.append((channel, payload))
        with (
            mock.patch.object(hub, "_keepalive_name", return_value=self.SESSION),
            mock.patch.object(hub, "_hosted_name", return_value=self.SESSION),
        ):
            hub.terminal_attach("antigravity:old", "mac", 85, 30, vote=True, active=False)
            hub.terminal_attach("antigravity:new", "mac", 77, 30, vote=True, active=True)
            stream = hub._terminals["antigravity:new"][0]
            self.assertIs(stream, hub._terminals["antigravity:old"][0])
            deadline = time.monotonic() + 5
            while not any(p.get("kind") == "snapshot" and p.get("cols") == 77 for _, p in events):
                if time.monotonic() >= deadline:
                    self.fail("the shared stream never delivered the active grid")
                time.sleep(0.02)
            for _ in range(8):
                hub.terminal_resize("antigravity:old", "mac", 85, 30, vote=True, active=False)
                self.assertEqual(embed.pane_size(self.SESSION), (77, 30))
            hub.terminal_detach("antigravity:old", "mac")
            self.assertIs(embed.active_channel(self.SESSION), stream._channel)
            self.assertTrue(stream.send_input(b"printf 'alias-%s\\n' survives\r"))
            deadline = time.monotonic() + 5
            while not any(channel == "term:antigravity:new" and p.get("kind") == "output"
                          and b"alias-survives" in base64.b64decode(p["data"]) for channel, p in events):
                if time.monotonic() >= deadline:
                    self.fail("detaching the old alias stopped the surviving live output")
                time.sleep(0.02)
            self.assertEqual(embed.pane_size(self.SESSION), (77, 30))

    @unittest.skipUnless(embed.supports_theme_report(), "needs tmux >= 3.5")
    def test_reported_colours_answer_the_agents_background_query(self) -> None:
        self.stream.start()
        self._wait(lambda e: e["kind"] == "snapshot")
        self.stream.set_theme(ts.theme_report("#ffffff", "#1f2328"))
        time.sleep(0.4)
        probe = os.path.join(tempfile.mkdtemp(), "probe.py")
        with open(probe, "w") as handle:
            handle.write(
                "import os, select, sys, termios, tty\n"
                "fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setraw(fd)\n"
                "os.write(1, b'\\x1b]11;?\\x07'); buf = b''\n"
                "while select.select([fd], [], [], 2)[0]:\n"
                "    buf += os.read(fd, 64)\n"
                "    if b'\\x07' in buf or b'\\x1b\\\\' in buf: break\n"
                "termios.tcsetattr(fd, termios.TCSADRAIN, old)\n"
                "print('BG=' + buf.decode('ascii', 'replace').split('rgb:')[-1][:14])\n"
            )
        subprocess.run(["tmux", "-L", self.SOCKET, "send-keys", "-t", self.SESSION,
                        f"python3 {probe}", "Enter"], check=True)
        self._wait(lambda e: e["kind"] == "output" and b"BG=ffff/ffff/ffff" in base64.b64decode(e["data"]))

    def test_alternate_screen_snapshot_keeps_both_screens(self) -> None:
        subprocess.run(["tmux", "-L", self.SOCKET, "send-keys", "-t", self.SESSION,
                        "echo main-line; printf '\\033[?1049h\\033[Halt-line'", "Enter"], check=True)
        time.sleep(0.5)
        self.stream.start()
        data = base64.b64decode(self._wait(lambda e: e["kind"] == "snapshot")["data"])
        self.assertIn(b"main-line", data[: data.index(b"\x1b[?1049h")])
        self.assertIn(b"alt-line", data[data.index(b"\x1b[?1049h"):])

    def test_peek_snapshot_needs_no_stream_vote_or_channel(self) -> None:
        subprocess.run(["tmux", "-L", self.SOCKET, "send-keys", "-t", self.SESSION,
                        "printf 'peek-%s\\n' cold", "Enter"], check=True)
        time.sleep(0.4)
        snapshot = ts.peek_snapshot(self.SESSION)
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        cols, rows, data = snapshot
        self.assertEqual((cols, rows), (80, 24))
        self.assertIn(b"peek-cold", data)
        # Subprocess-only: the shared control-channel pool is untouched and no
        # viewer vote resized the pane.
        self.assertIsNone(embed.active_channel(self.SESSION))
        self.assertEqual(embed.pane_size(self.SESSION), (80, 24))

    def test_peek_snapshot_returns_none_for_a_missing_pane(self) -> None:
        self.assertIsNone(ts.peek_snapshot("corral-test-stream-no-such-pane"))


class ReopenBackoffTests(unittest.TestCase):
    """Repeated dead-channel reopens back off rather than hammering tmux every second."""

    def test_dead_channel_reopen_uses_backoff(self) -> None:
        clock = [100.0]
        opened: list[mock.Mock] = []

        def fake_open(_name: str, on_data=None):
            ch = mock.Mock(name=f"ch-{len(opened)}", dead=True, on_data=on_data)
            opened.append(ch)
            return ch

        stream = ts.TerminalStream("pi:abc", "corral-pi-abc", lambda _p: None, lambda: "corral-pi-abc")
        with (
            mock.patch.object(ts.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(ts.embed, "open_channel", side_effect=fake_open),
            mock.patch.object(ts.embed, "active_channel", return_value=None),
        ):
            self.assertIsNotNone(stream._live_channel())
            self.assertEqual(len(opened), 1)
            # First drop right after initial open still reopens and arms 2s backoff.
            clock[0] = 101.0
            self.assertIsNotNone(stream._live_channel())
            self.assertEqual(len(opened), 2)
            # Subsequent rapid dies inside the 2s window do not respawn subprocesses.
            clock[0] = 101.5
            self.assertIsNone(stream._live_channel())
            self.assertEqual(len(opened), 2)
            clock[0] = 103.1
            self.assertIsNotNone(stream._live_channel())
            self.assertEqual(len(opened), 3)
            # Explicit user interaction clears the pending backoff immediately.
            clock[0] = 103.2
            stream.request_snapshot()
            self.assertIsNotNone(stream._live_channel())
            self.assertEqual(len(opened), 4)


class StartupThemePropagationTests(unittest.TestCase):
    def setUp(self) -> None:
        from test_remote_service import FakeHub

        class RecordingHub(_TerminalHub, FakeHub):
            def __init__(self) -> None:
                FakeHub.__init__(self)
                _TerminalHub.__init__(self)
                self.osc_calls: list[tuple] = []
                self.noted_theme: bytes | None = None

            def note_terminal_theme(self, osc_report: bytes | None) -> None:
                if osc_report:
                    self.noted_theme = osc_report

            def new_session(self, runtime_id, cwd, *, whitelist=None, osc_report=None):
                self.osc_calls.append(("new", runtime_id, osc_report))
                return {"key": f"{runtime_id}:new", "title": "新会话"}

            def resume_session(self, key, *, osc_report=None):
                self.osc_calls.append(("resume", key, osc_report))
                return {"key": key, "title": "已恢复"}

            def restart_session(self, key, *, osc_report=None):
                self.osc_calls.append(("restart", key, osc_report))
                return {"key": key, "title": "已重启"}

            def copy_session(self, key, *, osc_report=None):
                self.osc_calls.append(("copy", key, osc_report))
                return {"key": f"{key}:copy", "title": "副本"}

            def handoff_session(self, key, target_runtime_id, *, osc_report=None):
                self.osc_calls.append(("handoff", key, target_runtime_id, osc_report))
                return {"key": f"{target_runtime_id}:handoff", "title": "接力"}

            def ensure_terminal_hosted(self, key, *, osc_report=None):
                self.osc_calls.append(("ensure", key, osc_report))
                return f"corral-{key}"

            def terminal_attach(self, key, viewer, cols, rows, *, vote, active=True, osc_report=None):
                self.osc_calls.append(("attach", key, vote, osc_report))
                return super().terminal_attach(key, viewer, cols, rows, vote=vote, active=active)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        lan = mock.patch("corral.remote.lan.local_hints", return_value=[])
        lan.start()
        self.addCleanup(lan.stop)
        ratelimit.SESSION_CREATE.reset()
        ratelimit.INPUT_ACTIONS.reset()
        self.hub = RecordingHub()
        self.service = RemoteService(self.hub)  # type: ignore[arg-type]
        self.sent: list[dict] = []

    def _paired(self, mode: str = "full") -> Connection:
        code = self.service.begin_pairing(mode=mode)
        connection = Connection("cd" * 32, self.sent.append)
        self.service.attach(connection)
        self._call(connection, protocol.M_PAIR, {"code": code, "name": "Mac"})
        return connection

    def _call(self, connection: Connection, method: str, params: dict | None = None) -> dict:
        self.sent.clear()
        self.service.handle(connection, protocol.request(1, method, params or {}))
        return self.sent[-1]

    def test_hello_and_launch_rpcs_propagate_terminal_theme(self) -> None:
        connection = self._paired()
        light = ts.theme_report("#ffffff", "#181c22")
        self._call(connection, protocol.M_HELLO, {"name": "Mac", "background": "#ffffff", "foreground": "#181c22"})
        self.assertEqual(self.hub.noted_theme, light)

        dark = ts.theme_report("#14171f", "#e8ebf0")
        self._call(connection, protocol.M_SESSION_NEW, {"runtime": "pi"})
        self._call(
            connection,
            protocol.M_SESSION_RESUME,
            {"key": "pi:1", "background": "#14171f", "foreground": "#e8ebf0"},
        )
        self._call(connection, protocol.M_SESSION_RESTART, {"key": "pi:1"})
        self._call(connection, protocol.M_SESSION_COPY, {"key": "pi:1"})
        self._call(connection, protocol.M_SESSION_HANDOFF, {"key": "pi:1", "runtime": "codex"})
        self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "pi:2", "cols": 80, "rows": 24})
        self._call(connection, protocol.M_TERMINAL_ATTACH, {"key": "pi:2", "cols": 80, "rows": 24})

        self.assertIn(("new", "pi", light), self.hub.osc_calls)
        self.assertIn(("resume", "pi:1", dark), self.hub.osc_calls)
        self.assertIn(("restart", "pi:1", dark), self.hub.osc_calls)
        self.assertIn(("copy", "pi:1", dark), self.hub.osc_calls)
        self.assertIn(("handoff", "pi:1", "codex", dark), self.hub.osc_calls)
        self.assertIn(("attach", "pi:2", True, dark), self.hub.osc_calls)
        self.assertIn(("ensure", "pi:2", dark), self.hub.osc_calls)

        with mock.patch(
            "corral.remote.service.shell_terminal.open_shell",
            return_value={"key": "shell:12345678"},
        ) as open_shell:
            reply = self._call(connection, protocol.M_SHELL_OPEN, {"cwd": ""})
            self.assertTrue(reply["ok"])
            open_shell.assert_called_once_with("", 100, 30, osc_report=dark)

    def test_readonly_hello_and_attach_do_not_overwrite_theme(self) -> None:
        ro = self._paired(mode="readonly")
        self._call(ro, protocol.M_HELLO, {"name": "Viewer", "background": "#ffffff", "foreground": "#181c22"})
        self.assertIsNone(self.hub.noted_theme)
        self._call(ro, protocol.M_TERMINAL_ATTACH, {"key": "pi:1", "cols": 80, "rows": 24, "background": "#ffffff"})
        self.assertIn(("attach", "pi:1", False, None), self.hub.osc_calls)


if __name__ == "__main__":
    unittest.main()
