"""Slow read-only RPCs must not hold the serial encrypted channel.

A Mac/iPhone client with many sessions pipelines reads (`session.get`,
`session.messages`, `session.prompts`, `terminal.peek`) with keystrokes,
mark-read and `terminal.attach`. Before this, `HostChannel._on_data` ran every
handler on the channel's reader thread, so one cold multi-MB parse delayed the
next frame by up to seconds (measured: 67/942 RPCs >= 1 s, max 20.2 s on the
client; `session.prompts` 607-983 ms followed by an 83 ms `terminal.attach`).
`RemoteService.dispatch` now moves a fixed whitelist of read-only methods to
bounded per-connection workers; everything ordering sensitive stays inline.

These tests drive the real `HostChannel` queue, decryption and encrypted
response writer, so the concurrency, ordering and saturation are the shipped
ones, not a mock of the dispatcher.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from corral.remote import crypto, protocol, ratelimit
from corral.remote import service as service_module
from corral.remote.service import Connection, RemoteService
from corral.remote.transport.channel import HostChannel

# A following frame must not wait for the blocked read. The bound is generous
# for a loaded machine but far below the 10 s the fake read can stay blocked.
_FOLLOWING_FRAME_BOUND = 1.0


class _DispatchHub:
    """Only the methods these tests route; slow reads block on an event."""

    def __init__(self) -> None:
        self.slow_started = threading.Event()
        self.release_slow = threading.Event()
        self.resume_started = threading.Event()
        self.release_resume = threading.Event()
        self.active_resumes = 0
        self.max_active_resumes = 0
        self.list_started = threading.Event()
        self.release_list = threading.Event()
        self.active_reads = 0
        self.max_active_reads = 0
        self.attach_calls: list[tuple] = []
        self.inputs: list[bytes] = []
        self.sent_text: list[tuple] = []
        self.watch_calls = 0
        self.unwatch_calls = 0
        self.conversation_started = threading.Event()
        self.release_conversation = threading.Event()
        self.conversation_watch_calls: list[tuple] = []
        self.conversation_page_calls: list[tuple] = []
        self.conversation_unwatch_calls = 0
        self.watching_conversations: dict[str, int] = {}
        self.ready = True
        self._lock = threading.Lock()

    # -- slow read (session.get is whitelisted) --------------------------
    def session_detail(self, key: str) -> dict:
        with self._lock:
            self.active_reads += 1
            self.max_active_reads = max(self.max_active_reads, self.active_reads)
        try:
            self.slow_started.set()
            self.release_slow.wait(10.0)
            return {"key": key, "title": "slow read"}
        finally:
            with self._lock:
                self.active_reads -= 1

    def resume_session(self, key: str) -> dict:
        with self._lock:
            self.active_resumes += 1
            self.max_active_resumes = max(self.max_active_resumes, self.active_resumes)
        try:
            self.resume_started.set()
            self.release_resume.wait(10.0)
            return {"key": key, "hosted": True, "live": True}
        finally:
            with self._lock:
                self.active_resumes -= 1

    # -- frames that must stay on the reader thread ----------------------
    def terminal_attach(self, key, viewer, cols, rows, *, vote, active=True):
        self.attach_calls.append((key, cols, rows, vote))
        return {"cols": cols, "rows": rows}

    def terminal_input(self, key, data, viewer="", *, passive=False):
        with self._lock:
            self.inputs.append(data)

    def send_text(self, key, text, submit):
        self.sent_text.append((key, text, submit))

    # -- sessions.list/watch payload: blocked to prove head-of-line --------
    def list_snapshot(self, query: str = "", limit: int = 0,
                      since_version: str = "", retained_keys=None) -> dict:
        self.list_started.set()
        self.release_list.wait(10.0)
        return {"sessions": [], "version": "v1"}

    def list_sessions(self, query: str = "", limit: int = 0) -> list:
        self.list_started.set()
        self.release_list.wait(10.0)
        return []

    def watch_sessions(self) -> None:
        with self._lock:
            self.watch_calls += 1

    def unwatch_sessions(self) -> None:
        with self._lock:
            self.unwatch_calls += 1

    def watch_conversation(
        self, key: str, *, limit: int = 80, after_seq=None, generation=None,
    ) -> dict:
        with self._lock:
            self.active_reads += 1
            self.max_active_reads = max(self.max_active_reads, self.active_reads)
            self.conversation_watch_calls.append((key, limit, after_seq, generation))
            self.watching_conversations[key] = self.watching_conversations.get(key, 0) + 1
        try:
            self.conversation_started.set()
            self.release_conversation.wait(10.0)
            return {
                "messages": [{"seq": 1, "role": "assistant", "text": "first"}],
                "oldest_seq": 1,
                "newest_seq": 1,
                "generation": generation or 1,
                "resume": "tail",
            }
        finally:
            with self._lock:
                self.active_reads -= 1

    def conversation_watch_page(
        self, key: str, *, limit: int = 80, after_seq=None, generation=None,
    ) -> dict:
        with self._lock:
            self.conversation_page_calls.append((key, limit, after_seq, generation))
        return {
            "messages": [
                {"seq": 1, "role": "assistant", "text": "first"},
                {"seq": 2, "role": "assistant", "text": "arrived before reply"},
            ],
            "oldest_seq": 1,
            "newest_seq": 2,
            "generation": generation or 1,
            "resume": "replay" if after_seq is not None else "tail",
        }

    def unwatch_conversation(self, key: str) -> None:
        with self._lock:
            self.conversation_unwatch_calls += 1
            self.watching_conversations[key] = self.watching_conversations.get(key, 0) - 1

    def wait_ready(self, timeout: float) -> bool:
        return self.ready


class _ChannelFixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "CORRAL_CACHE_DIR": tmp.name,
            "CORRAL_STATE_DIR": tmp.name,
            "CORRAL_ISOLATE_MANAGED_HOSTS": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        ratelimit.TERMINAL_TYPING.reset()
        ratelimit.INPUT_ACTIONS.reset()
        self.addCleanup(ratelimit.TERMINAL_TYPING.reset)
        self.addCleanup(ratelimit.INPUT_ACTIONS.reset)
        self.hub = _DispatchHub()
        self.service = RemoteService(self.hub)  # type: ignore[arg-type]
        for target, value in (
            ("is_known_device", True),
            ("device_access", "full"),
        ):
            patcher = mock.patch.object(self.service, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.messages: list[dict] = []
        self.changed = threading.Condition()
        self.connection = Connection("aa" * 32, self._record)
        self.connection.paired = True
        # Real serial HostChannel queue, decryption and encrypted writer.
        self.client_secure = crypto.SecureChannel(b"a" * 32, b"b" * 32, b"c" * 32)
        self.channel = HostChannel(
            self.service, crypto.generate_private_key_bytes(), b"x" * 16, self._wire_reply,
        )
        self.channel._secure = crypto.SecureChannel(b"b" * 32, b"a" * 32, b"c" * 32)
        self.channel._confirmed = True
        self.channel._connection = self.connection
        self.channel._owns_logical_connection = False
        self.addCleanup(self._stop_channel)
        self.addCleanup(self.hub.release_slow.set)
        self.addCleanup(self.hub.release_list.set)
        self.addCleanup(self.hub.release_conversation.set)

    def _record(self, message: dict) -> None:
        with self.changed:
            self.messages.append(message)
            self.changed.notify_all()

    def _wire_reply(self, frame_type: int, payload: bytes) -> None:
        self.assertEqual(frame_type, protocol.FRAME_DATA)
        self._record(protocol.loads(self.client_secure.decrypt(payload)))

    def _send(self, req_id: int, method: str, params: dict | None = None) -> None:
        message = protocol.request(req_id, method, params or {})
        self.channel.submit(protocol.FRAME_DATA, self.client_secure.encrypt(protocol.dumps(message)))

    def _response(self, req_id: int, timeout: float = 5.0) -> dict:
        def match() -> dict | None:
            for message in self.messages:
                if message.get("t") == "res" and message.get("id") == req_id:
                    return message
            return None

        with self.changed:
            if not self.changed.wait_for(lambda: match() is not None, timeout):
                self.fail(f"no response for request {req_id} within {timeout}s: {self.messages}")
            message = match()
        assert message is not None
        return message

    def _wait_for(self, predicate, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("condition not reached in time")

    def _response_ids(self) -> list[int]:
        with self.changed:
            return [m["id"] for m in self.messages if m.get("t") == "res"]

    def _stop_channel(self) -> None:
        self.channel.close()
        if self.channel._worker is not None:
            self.channel._worker.join(timeout=2)
            self.assertFalse(self.channel._worker.is_alive())


class HeadOfLineTests(_ChannelFixture):
    def test_slow_read_does_not_delay_following_terminal_frames(self) -> None:
        self._send(1, protocol.M_SESSION_GET, {"key": "codex:slow"})
        self.assertTrue(self.hub.slow_started.wait(2.0), "slow read never started")

        started = time.perf_counter()
        self._send(2, protocol.M_TERMINAL_ATTACH, {"key": "codex:live", "cols": 100, "rows": 30})
        self._send(3, protocol.M_INPUT_TEXT, {"key": "codex:live", "text": "keep typing"})
        attach = self._response(2, timeout=_FOLLOWING_FRAME_BOUND)
        typed = self._response(3, timeout=_FOLLOWING_FRAME_BOUND)
        elapsed = time.perf_counter() - started

        self.assertTrue(attach["ok"], attach)
        self.assertTrue(typed["ok"], typed)
        self.assertLess(elapsed, _FOLLOWING_FRAME_BOUND)
        self.assertEqual(self.hub.attach_calls, [("codex:live", 100, 30, True)])
        self.assertEqual(self.hub.sent_text, [("codex:live", "keep typing", True)])
        # The slow read is still running: it was genuinely concurrent, not a
        # fake finished handler.
        self.assertNotIn(1, self._response_ids())

        self.hub.release_slow.set()
        slow = self._response(1)
        self.assertTrue(slow["ok"], slow)
        self.assertEqual(slow["d"]["key"], "codex:slow")

    def test_saturation_is_retryable_unavailable_not_an_unbounded_queue(self) -> None:
        bound = service_module._MAX_CONCURRENT_READS
        sent = bound + 1
        for req_id in range(1, sent + 1):
            self._send(req_id, protocol.M_SESSION_GET, {"key": f"codex:{req_id}"})
        self._wait_for(lambda: self.hub.max_active_reads == bound, timeout=10.0)

        started = time.perf_counter()
        rejected = self._response(sent, timeout=3.0)
        self.assertLess(time.perf_counter() - started, 3.0)
        self.assertFalse(rejected["ok"], rejected)
        self.assertEqual(rejected["e"]["code"], protocol.E_UNAVAILABLE)
        self.assertLessEqual(self.hub.max_active_reads, bound)
        self.assertEqual(self.hub.active_reads, bound)
        # Exactly one response came back before any slot was released: the
        # excess request was refused, never queued behind the running reads.
        self.assertEqual(self._response_ids(), [sent])

        self.hub.release_slow.set()
        for req_id in range(1, sent):
            self.assertTrue(self._response(req_id)["ok"])
        self.assertLessEqual(self.hub.max_active_reads, bound)

    def test_two_terminal_inputs_are_applied_in_arrival_order_behind_a_slow_read(self) -> None:
        self._send(1, protocol.M_SESSION_GET, {"key": "codex:slow"})
        self.assertTrue(self.hub.slow_started.wait(2.0), "slow read never started")

        self._send(2, protocol.M_TERMINAL_INPUT, {
            "key": "codex:live", "data": "YQ==",  # b"a"
        })
        self._send(3, protocol.M_TERMINAL_INPUT, {
            "key": "codex:live", "data": "Yg==",  # b"b"
        })
        self.assertTrue(self._response(2)["ok"])
        self.assertTrue(self._response(3)["ok"])
        self.assertEqual(self.hub.inputs, [b"a", b"b"])
        # Both receipts were written by the single reader thread in order.
        ids = [req for req in self._response_ids() if req in (2, 3)]
        self.assertEqual(ids, [2, 3])

        self.hub.release_slow.set()
        self.assertTrue(self._response(1)["ok"])


class SessionsListHeadOfLineTests(_ChannelFixture):
    """sessions.list/watch payloads must not hold the serial channel.

    C1: list payload construction belongs on the bounded per-connection
    read workers; watch keeps subscribe/unsubscribe inline in arrival order
    while only its payload runs off-thread. Async completion must never
    re-subscribe after unwatch/disconnect.
    """

    def _slots_in_use(self) -> int:
        return service_module._MAX_CONCURRENT_READS - self.connection.read_slots._value  # type: ignore[attr-defined]

    def test_blocked_sessions_list_does_not_delay_terminal_input(self) -> None:
        self._send(1, protocol.M_SESSIONS_LIST, {})
        self.assertTrue(self.hub.list_started.wait(2.0), "list payload never started")

        started = time.perf_counter()
        self._send(2, protocol.M_TERMINAL_INPUT, {"key": "codex:live", "data": "YQ=="})
        self._send(3, protocol.M_TERMINAL_INPUT, {"key": "codex:live", "data": "Yg=="})
        second = self._response(2, timeout=_FOLLOWING_FRAME_BOUND)
        third = self._response(3, timeout=_FOLLOWING_FRAME_BOUND)
        elapsed = time.perf_counter() - started

        self.assertTrue(second["ok"], second)
        self.assertTrue(third["ok"], third)
        self.assertLess(elapsed, _FOLLOWING_FRAME_BOUND)
        self.assertEqual(self.hub.inputs, [b"a", b"b"])
        self.assertNotIn(1, self._response_ids())

        self.hub.release_list.set()
        first = self._response(1)
        self.assertTrue(first["ok"], first)

    def test_blocked_watch_payload_does_not_delay_input(self) -> None:
        self._send(1, protocol.M_SESSIONS_WATCH, {})
        self.assertTrue(self.hub.list_started.wait(2.0), "watch payload never started")

        started = time.perf_counter()
        self._send(2, protocol.M_TERMINAL_INPUT, {"key": "codex:live", "data": "YQ=="})
        typed = self._response(2, timeout=_FOLLOWING_FRAME_BOUND)
        elapsed = time.perf_counter() - started

        self.assertTrue(typed["ok"], typed)
        self.assertLess(elapsed, _FOLLOWING_FRAME_BOUND)
        self.assertEqual(self.hub.inputs, [b"a"])
        # Subscribe happened inline, in arrival order, before the payload.
        self.assertIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 1)

        self.hub.release_list.set()
        watched = self._response(1)
        self.assertTrue(watched["ok"], watched)

    def test_watch_then_unwatch_never_resubscribes_late(self) -> None:
        self._send(1, protocol.M_SESSIONS_WATCH, {})
        self.assertTrue(self.hub.list_started.wait(2.0), "watch payload never started")
        self.assertIn(protocol.CH_SESSIONS, self.connection.channels)

        self._send(2, protocol.M_SESSIONS_UNWATCH, {})
        unwatch = self._response(2, timeout=_FOLLOWING_FRAME_BOUND)
        self.assertTrue(unwatch["ok"], unwatch)
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 1)
            self.assertEqual(self.hub.unwatch_calls, 1)

        self.hub.release_list.set()
        watched = self._response(1, timeout=5.0)
        self.assertTrue(watched["ok"], watched)
        # Async completion must not re-subscribe after unwatch.
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 1)
            self.assertEqual(self.hub.unwatch_calls, 1)

    def test_watch_then_disconnect_never_resubscribes(self) -> None:
        self._send(1, protocol.M_SESSIONS_WATCH, {})
        self.assertTrue(self.hub.list_started.wait(2.0), "watch payload never started")

        self.service.detach(self.connection)
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            watch_calls = self.hub.watch_calls
            unwatch_calls = self.hub.unwatch_calls
        self.assertEqual(watch_calls, 1)
        self.assertEqual(unwatch_calls, 1)

        self.hub.release_list.set()
        time.sleep(0.3)
        # No late subscription after disconnect; counts stay balanced.
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, watch_calls)
            self.assertEqual(self.hub.unwatch_calls, unwatch_calls)
        # Slot was released: a fresh connection is unaffected.
        self.assertEqual(self._slots_in_use(), 0)

    def test_duplicate_watch_keeps_single_subscription(self) -> None:
        self._send(1, protocol.M_SESSIONS_WATCH, {})
        self.assertTrue(self.hub.list_started.wait(2.0), "watch payload never started")
        self.hub.list_started.clear()

        self._send(2, protocol.M_SESSIONS_WATCH, {})
        self.hub.list_started.wait(2.0)
        # Both payloads share the release gate; both must complete without a
        # second hub subscription.
        self.hub.release_list.set()
        first = self._response(1, timeout=5.0)
        second = self._response(2, timeout=5.0)
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 1)
            self.assertEqual(self.hub.unwatch_calls, 0)

    def test_unpaired_watch_gets_no_subscription_no_slot_leak(self) -> None:
        self.connection.paired = False
        self._send(1, protocol.M_SESSIONS_WATCH, {})
        denied = self._response(1, timeout=3.0)
        self.assertFalse(denied["ok"], denied)
        self.assertEqual(denied["e"]["code"], protocol.E_UNAUTHORIZED)
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 0)
        self.assertFalse(self.hub.list_started.is_set())
        self.assertEqual(self._slots_in_use(), 0)

    def test_revoked_watch_gets_no_subscription_no_slot_leak(self) -> None:
        with mock.patch.object(self.service, "is_known_device", return_value=False):
            self._send(1, protocol.M_SESSIONS_WATCH, {})
            denied = self._response(1, timeout=3.0)
        self.assertFalse(denied["ok"], denied)
        self.assertEqual(denied["e"]["code"], protocol.E_UNAUTHORIZED)
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 0)
        self.assertFalse(self.hub.list_started.is_set())
        self.assertEqual(self._slots_in_use(), 0)

    def test_startup_watch_defers_without_subscription_or_slot_leak(self) -> None:
        self.hub.ready = False
        try:
            self._send(1, protocol.M_SESSIONS_WATCH, {})
            denied = self._response(1, timeout=20.0)
        finally:
            self.hub.ready = True
        self.assertFalse(denied["ok"], denied)
        self.assertEqual(denied["e"]["code"], protocol.E_UNAVAILABLE)
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 0)
        self.assertFalse(self.hub.list_started.is_set())
        self.assertEqual(self._slots_in_use(), 0)

    def test_saturated_watch_is_unavailable_without_subscription(self) -> None:
        bound = service_module._MAX_CONCURRENT_READS
        for req_id in range(10, 10 + bound):
            self._send(req_id, protocol.M_SESSION_GET, {"key": f"codex:{req_id}"})
        self._wait_for(lambda: self.hub.max_active_reads == bound, timeout=10.0)

        self._send(1, protocol.M_SESSIONS_LIST, {})
        rejected = self._response(1, timeout=3.0)
        self.assertFalse(rejected["ok"], rejected)
        self.assertEqual(rejected["e"]["code"], protocol.E_UNAVAILABLE)
        self.assertFalse(self.hub.list_started.is_set())

        self._send(2, protocol.M_SESSIONS_WATCH, {})
        rejected_watch = self._response(2, timeout=3.0)
        self.assertFalse(rejected_watch["ok"], rejected_watch)
        self.assertEqual(rejected_watch["e"]["code"], protocol.E_UNAVAILABLE)
        self.assertNotIn(protocol.CH_SESSIONS, self.connection.channels)
        with self.hub._lock:
            self.assertEqual(self.hub.watch_calls, 0)

        self.hub.release_slow.set()
        for req_id in range(10, 10 + bound):
            self.assertTrue(self._response(req_id)["ok"])
        self.assertEqual(self._slots_in_use(), 0)


class ConversationWatchHeadOfLineTests(_ChannelFixture):
    """A cold session.watch loads off-thread without late re-subscription."""

    def _watching(self, key: str = "codex:slow") -> int:
        with self.hub._lock:
            return self.hub.watching_conversations.get(key, 0)

    def test_blocked_conversation_watch_does_not_delay_input(self) -> None:
        self._send(1, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self.assertTrue(self.hub.conversation_started.wait(2.0), "conversation read never started")

        started = time.perf_counter()
        self._send(2, protocol.M_TERMINAL_INPUT, {"key": "codex:live", "data": "YQ=="})
        typed = self._response(2, timeout=_FOLLOWING_FRAME_BOUND)
        elapsed = time.perf_counter() - started
        self.assertTrue(typed["ok"], typed)
        self.assertLess(elapsed, _FOLLOWING_FRAME_BOUND)
        self.assertEqual(self.hub.inputs, [b"a"])
        self.assertNotIn(1, self._response_ids())

        self.hub.release_conversation.set()
        watched = self._response(1)
        self.assertTrue(watched["ok"], watched)
        # The post-attach page, not the pre-attach cold page, is returned.
        self.assertEqual([m["seq"] for m in watched["d"]["messages"]], [1, 2])
        self.assertIn(protocol.session_channel("codex:slow"), self.connection.channels)
        self.assertEqual(self._watching(), 1)

    def test_unwatch_during_cold_read_never_resubscribes(self) -> None:
        self._send(1, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self.assertTrue(self.hub.conversation_started.wait(2.0))
        self._send(2, protocol.M_SESSION_UNWATCH, {"key": "codex:slow"})
        self.assertTrue(self._response(2, timeout=_FOLLOWING_FRAME_BOUND)["ok"])
        self.assertNotIn(protocol.session_channel("codex:slow"), self.connection.channels)

        self.hub.release_conversation.set()
        self.assertTrue(self._response(1)["ok"])
        self.assertEqual(self._watching(), 0)
        self.assertEqual(self.hub.conversation_unwatch_calls, 1)
        self.assertNotIn(protocol.session_channel("codex:slow"), self.connection.channels)
        self.assertNotIn("codex:slow", self.connection.session_watch_pending)

    def test_disconnect_during_cold_read_balances_temporary_watch(self) -> None:
        self._send(1, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self.assertTrue(self.hub.conversation_started.wait(2.0))
        self.service.detach(self.connection)
        self.hub.release_conversation.set()
        self._wait_for(lambda: self._watching() == 0)
        self.assertEqual(self.hub.conversation_unwatch_calls, 1)
        self.assertNotIn(protocol.session_channel("codex:slow"), self.connection.channels)
        self.assertNotIn("codex:slow", self.connection.session_watch_pending)

    def test_two_pending_watches_leave_exactly_one_subscription(self) -> None:
        self._send(1, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self.assertTrue(self.hub.conversation_started.wait(2.0))
        self._send(2, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self._wait_for(lambda: len(self.hub.conversation_watch_calls) == 2)
        self.hub.release_conversation.set()
        self.assertTrue(self._response(1)["ok"])
        self.assertTrue(self._response(2)["ok"])
        self._wait_for(lambda: self._watching() == 1)
        self.assertEqual(self.hub.conversation_unwatch_calls, 1)
        self.assertIn(protocol.session_channel("codex:slow"), self.connection.channels)
        self.assertNotIn("codex:slow", self.connection.session_watch_pending)

    def test_duplicate_watch_after_attach_does_not_double_count(self) -> None:
        self._send(1, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self.hub.release_conversation.set()
        self.assertTrue(self._response(1)["ok"])
        self._send(2, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        self.assertTrue(self._response(2)["ok"])
        self.assertEqual(len(self.hub.conversation_watch_calls), 1)
        self.assertEqual(len(self.hub.conversation_page_calls), 2)
        self.assertEqual(self._watching(), 1)
        self.assertEqual(self.hub.conversation_unwatch_calls, 0)

    def test_resume_cursor_reaches_cold_and_post_attach_pages(self) -> None:
        params = {"key": "codex:slow", "after_seq": 12, "generation": 3}
        self._send(1, protocol.M_SESSION_WATCH, params)
        self.hub.release_conversation.set()
        watched = self._response(1)
        self.assertTrue(watched["ok"], watched)
        self.assertEqual(watched["d"]["resume"], "replay")
        expected = ("codex:slow", 80, 12, 3)
        self.assertEqual(self.hub.conversation_watch_calls, [expected])
        self.assertEqual(self.hub.conversation_page_calls, [expected])

    def test_saturated_watch_has_no_pending_subscription(self) -> None:
        bound = service_module._MAX_CONCURRENT_READS
        for req_id in range(10, 10 + bound):
            self._send(req_id, protocol.M_SESSION_GET, {"key": f"codex:{req_id}"})
        self._wait_for(lambda: self.hub.max_active_reads == bound, timeout=10.0)
        self._send(1, protocol.M_SESSION_WATCH, {"key": "codex:slow"})
        rejected = self._response(1, timeout=3.0)
        self.assertFalse(rejected["ok"], rejected)
        self.assertEqual(rejected["e"]["code"], protocol.E_UNAVAILABLE)
        self.assertEqual(self.hub.conversation_watch_calls, [])
        self.assertNotIn("codex:slow", self.connection.session_watch_pending)
        self.hub.release_slow.set()
        for req_id in range(10, 10 + bound):
            self.assertTrue(self._response(req_id)["ok"])

    def test_slow_session_resume_does_not_block_terminal_input_or_attach(self) -> None:
        self._send(1, protocol.M_SESSION_RESUME, {"key": "pi:cold"})
        self.assertTrue(self.hub.resume_started.wait(3.0))

        started = time.monotonic()
        self._send(2, protocol.M_TERMINAL_ATTACH, {"key": "pi:active", "cols": 100, "rows": 30})
        self._send(3, protocol.M_TERMINAL_INPUT, {"key": "pi:active", "data": "aGk="})
        attach_res = self._response(2, timeout=3.0)
        input_res = self._response(3, timeout=3.0)
        elapsed = time.monotonic() - started

        self.assertTrue(attach_res["ok"], attach_res)
        self.assertTrue(input_res["ok"], input_res)
        self.assertLess(elapsed, _FOLLOWING_FRAME_BOUND)
        self.assertEqual(self.hub.inputs, [b"hi"])

        self.hub.release_resume.set()
        resume_res = self._response(1, timeout=3.0)
        self.assertTrue(resume_res["ok"], resume_res)

    def test_stop_follows_earlier_restart_of_same_session_including_alias(self) -> None:
        running = True
        key = "pi:canonical"

        def restart(target):
            nonlocal running
            running = False
            self.hub.resume_started.set()
            if not self.hub.release_resume.wait(5):
                raise AssertionError("restart barrier timed out")
            running = True
            return {"key": target}

        def stop(target):
            nonlocal running
            running = False

        with (
            mock.patch.object(self.hub, "restart_session", restart, create=True),
            mock.patch.object(self.hub, "stop_session", stop, create=True),
            mock.patch.object(self.hub, "resolve_session_key", return_value=key, create=True),
        ):
            try:
                self._send(20, protocol.M_SESSION_RESTART, {"key": key})
                self.assertTrue(self.hub.resume_started.wait(3))
                self._send(21, protocol.M_SESSION_STOP, {"key": "pi:alias", "confirm": True})
                self._send(22, protocol.M_TERMINAL_INPUT, {"key": "pi:other", "data": "aGk="})
                self.assertTrue(self._response(22, timeout=3)["ok"])
                self.assertNotIn(21, self._response_ids())
                self.hub.release_resume.set()
                self.assertTrue(self._response(20)["ok"])
                self.assertTrue(self._response(21)["ok"])
                self.assertFalse(running)
            finally:
                self.hub.release_resume.set()

    def test_lifecycle_saturation_returns_unavailable_without_blocking(self) -> None:
        bound = service_module._MAX_CONCURRENT_LIFECYCLE
        for req_id in range(20, 20 + bound):
            self._send(req_id, protocol.M_SESSION_RESUME, {"key": f"pi:{req_id}"})
        self._wait_for(lambda: self.hub.max_active_resumes == bound, timeout=10.0)

        self._send(99, protocol.M_SESSION_RESUME, {"key": "pi:overflow"})
        rejected = self._response(99, timeout=3.0)
        self.assertFalse(rejected["ok"], rejected)
        self.assertEqual(rejected["e"]["code"], protocol.E_UNAVAILABLE)

        self.hub.release_resume.set()
        for req_id in range(20, 20 + bound):
            self.assertTrue(self._response(req_id)["ok"])


class WhitelistTests(unittest.TestCase):
    def test_only_slow_read_only_methods_are_offloaded(self) -> None:
        self.assertEqual(
            service_module._CONCURRENT_READ_METHODS,
            frozenset({
                protocol.M_SESSION_GET,
                protocol.M_SESSION_MESSAGES,
                protocol.M_SESSION_TOOL_DETAIL,
                protocol.M_SESSION_PROMPTS,
                protocol.M_SESSION_USER_PROMPTS,
                protocol.M_SESSION_SKILLS,
                protocol.M_SESSION_FILES,
                protocol.M_SESSION_MODELS,
                protocol.M_MEDIA_IMAGE,
                protocol.M_MEDIA_FILE,
                protocol.M_SEARCH,
                protocol.M_SEARCH_FULLTEXT,
                protocol.M_PROJECTS_LIST,
                protocol.M_RUNTIMES_LIST,
                protocol.M_TERMINAL_PEEK,
                protocol.M_SESSIONS_LIST,
                protocol.M_SESSION_EXPORT,
                protocol.M_QUOTAS_SNAPSHOT,
                protocol.M_PLUGIN_LIST,
            }),
        )
        self.assertEqual(
            service_module._CONCURRENT_LIFECYCLE_METHODS,
            frozenset({
                protocol.M_SESSION_NEW,
                protocol.M_SESSION_RESUME,
                protocol.M_SESSION_RESTART,
                protocol.M_SESSION_HANDOFF,
                protocol.M_SESSION_COPY,
                protocol.M_SESSION_STOP,
                protocol.M_SESSION_DELETE,
                protocol.M_SESSION_SET_MODEL,
            }),
        )
        # Ordering-sensitive frames must never join the generic read whitelist.
        # sessions.watch keeps subscribe/unsubscribe inline; session.watch uses
        # its epoch-guarded split above. Only their expensive payloads leave the
        # serial reader, through dedicated dispatchers.
        for method in (
            protocol.M_INPUT_TEXT,
            protocol.M_INPUT_KEYS,
            protocol.M_COMMAND_STATUS,
            protocol.M_TERMINAL_INPUT,
            protocol.M_TERMINAL_ATTACH,
            protocol.M_TERMINAL_RESIZE,
            protocol.M_TERMINAL_DETACH,
            protocol.M_TERMINAL_THEME,
            protocol.M_TERMINAL_PROMPT,
            protocol.M_SESSION_WATCH,
            protocol.M_SESSION_UNWATCH,
            protocol.M_SESSIONS_WATCH,
            protocol.M_SESSIONS_UNWATCH,
            protocol.M_SESSION_MARK_READ,
            protocol.M_LAYOUT_WATCH,
            protocol.M_SESSION_NEW,
            protocol.M_SESSION_RESUME,
            protocol.M_SESSION_RESTART,
            protocol.M_SESSION_HANDOFF,
            protocol.M_SESSION_COPY,
            protocol.M_SESSION_STOP,
            protocol.M_SESSION_DELETE,
            protocol.M_SESSION_PIN,
            protocol.M_PUSH_REGISTER,
            protocol.M_SHELL_OPEN,
            protocol.M_SHELL_CLOSE,
        ):
            self.assertNotIn(method, service_module._CONCURRENT_READ_METHODS, method)


if __name__ == "__main__":
    unittest.main()
