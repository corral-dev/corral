"""Tests for Option A hybrid chat streaming (`live_stream.py` and service capability gating)."""

from __future__ import annotations

import json
import os
import queue
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from corral.remote import live_stream, protocol
from corral.remote.richmsg import RichMessage
from corral.remote.service import Connection, RemoteService


class _FakeHub:
    def __init__(self) -> None:
        self.watched: list[str] = []
        self.active_streams_payload: list[dict] = []

    def watch_conversation(self, key: str, *, limit: int = 80, after_seq=None, generation=None) -> dict:
        self.watched.append(key)
        page = {
            "messages": [],
            "oldest_seq": 0,
            "newest_seq": 0,
            "has_more": False,
            "generation": 1,
            "resume": "tail",
            "attention": "working",
            "live": True,
        }
        if self.active_streams_payload:
            page["active_streams"] = list(self.active_streams_payload)
        return page

    def conversation_watch_page(self, key: str, *, limit: int = 80, after_seq=None, generation=None) -> dict:
        return self.watch_conversation(key, limit=limit, after_seq=after_seq, generation=generation)

    def unwatch_conversation(self, key: str) -> None:
        pass

    def runtimes(self) -> list[dict]:
        return []


class LiveStreamBrokerTests(unittest.TestCase):
    def test_codex_stream_coalesces_completes_and_reconciles(self) -> None:
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        activity: list[str] = []
        broker = live_stream.LiveStreamBroker(
            emit_event=lambda key, payload: events.put((key, payload)),
            on_turn_activity=lambda key: activity.append(key),
            after_seq_provider=lambda _key: 7,
            enable_socket=False,
            enable_opencode_sse=False,
            flush_interval=0.04,
            complete_grace_seconds=0.3,
        )
        broker.start()
        self.addCleanup(broker.stop)

        tid = "01a0d806-55d8-76a3-bb24-3e3b74232588"
        broker.ingest("codex", tid, {
            "method": "turn/started",
            "params": {"threadId": tid, "turn": {"id": "turn_1"}},
        })
        broker.ingest("codex", tid, {
            "method": "item/started",
            "params": {"threadId": tid, "turnId": "turn_1", "item": {"id": "msg_1", "type": "agentMessage"}},
        })
        broker.ingest("codex", tid, {
            "method": "item/agentMessage/delta",
            "params": {"threadId": tid, "turnId": "turn_1", "itemId": "msg_1", "delta": "Hel"},
        })
        # First chunk emits immediately as `replace`.
        key, first = events.get(timeout=1.0)
        self.assertEqual(key, f"codex:{tid}")
        self.assertEqual(first["op"], "replace")
        self.assertEqual(first["text"], "Hel")
        self.assertEqual(first["after_seq"], 7)
        self.assertFalse(first["complete"])

        # Rapid bursts coalesce before flush_interval.
        broker.ingest("codex", tid, {
            "method": "item/agentMessage/delta",
            "params": {"threadId": tid, "turnId": "turn_1", "itemId": "msg_1", "delta": "lo, "},
        })
        broker.ingest("codex", tid, {
            "method": "item/agentMessage/delta",
            "params": {"threadId": tid, "turnId": "turn_1", "itemId": "msg_1", "delta": "world"},
        })
        _, coalesced = events.get(timeout=1.0)
        self.assertEqual(coalesced["op"], "delta")
        self.assertEqual(coalesced["delta"], "lo, world")
        self.assertFalse(coalesced["complete"])

        # Mid-turn active_streams snapshot stays accurate.
        snaps = broker.active_streams(f"codex:{tid}")
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0]["text"], "Hello, world")

        broker.ingest("codex", tid, {
            "method": "item/completed",
            "params": {
                "threadId": tid,
                "turnId": "turn_1",
                "item": {"id": "msg_1", "type": "agentMessage", "text": "Hello, world"},
            },
        })
        _, completed = events.get(timeout=1.0)
        self.assertTrue(completed["complete"])
        self.assertIn(f"codex:{tid}", activity)

        cleared = broker.reconcile_official(
            f"codex:{tid}",
            [RichMessage(seq=8, role="assistant", text="Hello, world")],
        )
        self.assertEqual(cleared, ["msg_1"])
        self.assertEqual(broker.active_streams(f"codex:{tid}"), [])

    def test_oversized_draft_clears_and_degrades(self) -> None:
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        broker = live_stream.LiveStreamBroker(
            emit_event=lambda key, payload: events.put((key, payload)),
            enable_socket=False,
            enable_opencode_sse=False,
            max_draft_bytes=1024,
            flush_interval=0.02,
        )
        broker.start()
        self.addCleanup(broker.stop)

        sid = "pi-overflow-1"
        broker.ingest("pi", sid, {"type": "message_start", "message": {"id": "m1", "role": "assistant"}})
        broker.ingest("pi", sid, {
            "type": "message_update",
            "message": {"id": "m1", "role": "assistant"},
            "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "a" * 512},
        })
        _, first = events.get(timeout=1.0)
        self.assertEqual(first["op"], "replace")

        broker.ingest("pi", sid, {
            "type": "message_update",
            "message": {"id": "m1", "role": "assistant"},
            "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "b" * 700},
        })
        deadline = time.monotonic() + 1.0
        ops: list[dict] = []
        while time.monotonic() < deadline:
            try:
                _, item = events.get(timeout=0.1)
                ops.append(item)
                if item.get("op") == "clear":
                    break
            except queue.Empty:
                continue
        self.assertTrue(any(item.get("op") == "clear" for item in ops))
        self.assertEqual(broker.active_streams(f"pi:{sid}"), [])

    def test_snapshot_cannot_consume_a_pending_shared_delta(self) -> None:
        events: list[dict] = []
        broker = live_stream.LiveStreamBroker(
            emit_event=lambda _, payload: events.append(payload),
            enable_socket=False,
            enable_opencode_sse=False,
        )
        sid = "01a0d806-55d8-76a3-bb24-3e3b74232588"

        def delta(text: str) -> None:
            broker.ingest("codex", sid, {
                "method": "item/agentMessage/delta",
                "params": {"threadId": sid, "turnId": "turn_1", "itemId": "msg_1", "delta": text},
            })

        with mock.patch.object(broker, "_ensure_flush_thread_locked"):
            delta("A")
            delta("B")
            key = f"codex:{sid}"
            snapshot, = broker.active_streams(key)
            self.assertEqual((snapshot["text"], snapshot["rev"]), ("A", 1))
            delta("C")
            with broker._lock:
                next_delta, = broker._collect_emits_locked(
                    broker._sessions[key], now=time.monotonic(), only_immediate=False,
                )
        self.assertEqual((next_delta["delta"], next_delta["rev"]), ("BC", 2))
        self.assertEqual(events[0]["text"] + next_delta["delta"], "ABC")

    def test_unix_socket_accepts_codex_but_ignores_legacy_pi_publishers(self) -> None:
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="clive-") as td:
            sock_path = Path(td) / "stream.sock"
            broker = live_stream.LiveStreamBroker(
                emit_event=lambda key, payload: events.put((key, payload)),
                socket_path=sock_path,
                enable_socket=True,
                enable_opencode_sse=False,
                flush_interval=0.03,
            )
            broker.start()
            self.addCleanup(broker.stop)

            self.assertEqual(broker.socket_path, sock_path)
            self.assertEqual(sock_path.stat().st_mode & 0o777, 0o600)

            sid = "01a0d806-55d8-76a3-bb24-3e3b74232588"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(sock_path))
                lines = [
                    {"v": 1, "runtime": "pi", "session_id": "pi-s1", "event": {
                        "type": "message_update",
                        "message": {"id": "m1", "role": "assistant"},
                        "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Ignored"},
                    }},
                    {"v": 1, "runtime": "codex", "session_id": sid, "event": {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": sid, "turnId": "t", "itemId": "m", "delta": "Accepted"},
                    }},
                ]
                client.sendall(b"".join(json.dumps(item).encode("utf-8") + b"\n" for item in lines))

            key, first = events.get(timeout=1.5)
            self.assertEqual(key, f"codex:{sid}")
            self.assertEqual(first["text"], "Accepted")
            self.assertEqual(broker.active_streams("pi:pi-s1"), [])

    def test_opencode_v2_event_routing_and_service_capability_gating(self) -> None:
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        broker = live_stream.LiveStreamBroker(
            emit_event=lambda key, payload: events.put((key, payload)),
            enable_socket=False,
            enable_opencode_sse=False,
            flush_interval=0.03,
        )
        broker.start()
        self.addCleanup(broker.stop)

        broker.ingest("opencode", "ses_oc1", {
            "id": "evt_1",
            "type": "session.text.delta",
            "data": {"sessionID": "ses_oc1", "assistantMessageID": "m_oc", "ordinal": 0, "delta": "OpenCode chunk"},
        })
        key, first = events.get(timeout=1.0)
        self.assertEqual(key, "opencode:ses_oc1")
        self.assertEqual(first["text"], "OpenCode chunk")

        hub = _FakeHub()
        hub.active_streams_payload = [{"stream_id": "s1", "rev": 1, "text": "Hi", "after_seq": 0, "complete": False}]
        service = RemoteService(hub=hub)
        service.is_known_device = lambda _k: True
        service.device_access = lambda _k: "full"
        service.reconcile_devices = lambda: 0

        legacy_sent: list[dict] = []
        modern_sent: list[dict] = []
        legacy_conn = Connection("k-legacy", legacy_sent.append)
        modern_conn = Connection("k-modern", modern_sent.append)
        service.attach(legacy_conn)
        service.attach(modern_conn)
        legacy_conn.paired = True
        modern_conn.paired = True

        hello_legacy = service._invoke(legacy_conn, protocol.M_HELLO, {"name": "Old"})
        _ = service._invoke(modern_conn, protocol.M_HELLO, {"name": "New", "want_chat_streaming": True})
        self.assertTrue(hello_legacy["capabilities"][protocol.CAPABILITY_CHAT_STREAMING])
        self.assertFalse(legacy_conn.chat_streaming)
        self.assertTrue(modern_conn.chat_streaming)

        watch_legacy = service._invoke(legacy_conn, protocol.M_SESSION_WATCH, {"key": "opencode:ses_oc1"})
        watch_modern = service._invoke(modern_conn, protocol.M_SESSION_WATCH, {"key": "opencode:ses_oc1"})
        self.assertNotIn("active_streams", watch_legacy)
        self.assertEqual(watch_modern["active_streams"], hub.active_streams_payload)

        service._dispatch_event(
            "session:opencode:ses_oc1",
            {"kind": "stream", "op": "delta", "stream_id": "s1", "rev": 2, "delta": "!", "complete": False},
        )
        self.assertEqual(legacy_sent, [])
        self.assertEqual(len(modern_sent), 1)
        self.assertEqual(modern_sent[0]["d"]["kind"], "stream")

        # Also verify stopped OpenCode service discovery degrades quietly to None.
        with (
            mock.patch.dict(os.environ, {"CORRAL_OPENCODE_SERVER_URL": "", "OPENCODE_SERVER_URL": ""}),
            mock.patch("corral.remote.live_stream._opencode_state_dir", return_value=Path("/nonexistent")),
        ):
            self.assertIsNone(live_stream._resolve_opencode_service())


class _StreamRaceHub(_FakeHub):
    """Fake hub whose watch page publishes deltas inside the response window.

    ``pre_bursts`` land after channel attachment and before the page snapshot,
    so the snapshot already reflects them (the straddle case). ``after_page``
    runs between the snapshot and the return, for durable/history-reset frames.
    ``bursts`` land after the snapshot was taken.
    """

    KEY = "codex:stream"

    def __init__(self) -> None:
        super().__init__()
        self.service: RemoteService | None = None
        self.text = "A"
        self.rev = 1
        self.pre_bursts: list[str] = []
        self.bursts: list[str] = []
        self.before_page: list = []
        self.after_page: list = []
        self.after_publish = None
        self.skip_next = 0

    def snapshot(self) -> list[dict]:
        if self.rev == 0:
            return []
        return [
            {
                "stream_id": "s1",
                "rev": self.rev,
                "role": "assistant",
                "text": self.text,
                "after_seq": 0,
                "complete": False,
                "timestamp": 1.0,
            }
        ]

    def _page(self) -> dict:
        return {
            "messages": [],
            "oldest_seq": 0,
            "newest_seq": 0,
            "has_more": False,
            "generation": 1,
            "resume": "tail",
            "attention": "working",
            "live": True,
            "active_streams": self.snapshot(),
        }

    def watch_conversation(self, key: str, *, limit: int = 80, after_seq=None, generation=None) -> dict:
        self.watched.append(key)
        return self._page()

    def conversation_watch_page(self, key: str, *, limit: int = 80, after_seq=None, generation=None) -> dict:
        for action in self.before_page:
            action()
        for chunk in self.pre_bursts:
            self.publish(chunk)
        page = self._page()
        for action in self.after_page:
            action()
        for chunk in self.bursts:
            self.publish(chunk)
        return page

    def _event(self, payload: dict) -> None:
        assert self.service is not None
        self.service._dispatch_event(protocol.session_channel(self.KEY), payload)

    def publish_durable(self, seq: int, text: str) -> None:
        self._event({
            "version": 1,
            "kind": "delta",
            "session": self.KEY,
            "from_seq": seq,
            "to_seq": seq,
            "messages": [{"seq": seq, "role": "assistant", "text": text}],
        })

    def publish_history_reset(self, generation: int) -> None:
        self._event({
            "kind": "history_reset",
            "session": self.KEY,
            "generation": generation,
            "messages": [],
            "resume": "tail",
        })

    def publish_clear(self) -> None:
        self.rev = 0
        self.text = ""
        self._event({"kind": "stream", "session": self.KEY, "op": "clear", "stream_id": "s1"})

    def publish_replace(self, text: str) -> None:
        self.rev = 1
        self.text = text
        self._event({
            "kind": "stream",
            "op": "replace",
            "stream_id": "s1",
            "rev": 1,
            "role": "assistant",
            "text": text,
            "after_seq": 0,
            "complete": False,
        })

    def publish(self, chunk: str) -> None:
        self.rev += 1 + self.skip_next
        self.skip_next = 0
        self.text += chunk
        self._event(
            {
                "kind": "stream",
                "op": "delta",
                "stream_id": "s1",
                "rev": self.rev,
                "delta": chunk,
                "after_seq": 0,
                "complete": False,
            }
        )
        if self.after_publish is not None:
            self.after_publish()


class _DraftRevisions:
    """Revision guards the Apple client applies to stream drafts.

    This mirrors only ``ConversationStore``'s arithmetic: a snapshot sets text
    and revision, ``replace`` is accepted at ``rev >= current``, ``delta``
    appends at ``rev > current``, and ``history_reset`` for a newer generation
    drops drafts. The host invariant under test is protocol level (what the
    wire carries and in which order); client-side apply ordering between a
    response and pushed events is client-owned and out of scope here.
    """

    def __init__(self) -> None:
        self.drafts: dict[str, dict] = {}
        self.generation = 1

    def text(self, stream_id: str) -> str:
        return str((self.drafts.get(stream_id) or {}).get("text") or "")

    def apply_watch(self, payload: dict) -> None:
        drafts: dict[str, dict] = {}
        for snapshot in payload.get("active_streams") or []:
            stream_id = str(snapshot.get("stream_id") or "")
            text = str(snapshot.get("text") or "")
            if not stream_id or not text.strip():
                continue
            drafts[stream_id] = {"text": text, "rev": int(snapshot.get("rev") or 0)}
        self.drafts = drafts

    def apply_event(self, event: dict) -> None:
        data = event.get("d") or {}
        kind = str(data.get("kind") or "")
        if kind == "history_reset":
            if int(data.get("generation") or 0) > self.generation:
                self.generation = int(data.get("generation") or 0)
                self.drafts = {}
            return
        if kind != "stream":
            return
        stream_id = str(data.get("stream_id") or "")
        if not stream_id:
            return
        op = str(data.get("op") or "").lower()
        rev = int(data.get("rev") or 0)
        if op == "clear":
            self.drafts.pop(stream_id, None)
            return
        draft = self.drafts.get(stream_id)
        if op == "replace":
            text = str(data.get("text") or "")
            if draft is not None:
                if rev < draft["rev"]:
                    return
                draft["text"] = text
                draft["rev"] = rev
                return
            if text.strip():
                self.drafts[stream_id] = {"text": text, "rev": rev}
            return
        if op == "delta":
            chunk = str(data.get("delta") or "")
            if draft is not None:
                if rev <= draft["rev"]:
                    return
                draft["text"] += chunk
                draft["rev"] = rev
                return
            if rev == 1 and chunk.strip():
                self.drafts[stream_id] = {"text": chunk, "rev": rev}


class StreamBaselineHandoffTests(unittest.TestCase):
    """A watch snapshot is written before the deltas that follow it."""

    def test_watch_cannot_overtake_event_already_entering_writer(self) -> None:
        channel = "session:codex:race"
        sent: list[dict] = []
        event_entered = threading.Event()
        release_event = threading.Event()
        watch_started = threading.Event()
        response_written = threading.Event()

        def send(frame: dict) -> None:
            if frame.get("t") == "evt":
                event_entered.set()
                if not release_event.wait(timeout=3):
                    raise AssertionError("test did not release event writer")
            sent.append(frame)
            if frame.get("t") == "res":
                response_written.set()

        connection = Connection("race", send)
        event = protocol.event(channel, {"kind": "stream", "op": "clear", "stream_id": "s1"})
        event_thread = threading.Thread(target=connection.emit_event, args=(channel, event), daemon=True)

        def write_watch() -> None:
            watch_started.set()
            with connection.channel_baseline(channel) as baseline:
                connection.emit(protocol.response(1, {"active_streams": []}))
                baseline.snapshot({"active_streams": []})

        watch_thread = threading.Thread(target=write_watch, daemon=True)
        try:
            event_thread.start()
            self.assertTrue(event_entered.wait(timeout=3))
            watch_thread.start()
            self.assertTrue(watch_started.wait(timeout=3))
            self.assertFalse(response_written.wait(timeout=0.1), "watch overtook an admitted event")
        finally:
            release_event.set()
            event_thread.join(timeout=3)
            watch_thread.join(timeout=3)
        self.assertFalse(event_thread.is_alive())
        self.assertFalse(watch_thread.is_alive())
        self.assertEqual([frame["t"] for frame in sent], ["evt", "res"])

    def test_channel_gate_bookkeeping_releases_only_after_last_waiter(self) -> None:
        connection = Connection("gates", lambda _frame: None)
        channel = "session:codex:gate"
        got_reference = threading.Event()
        entered = threading.Event()
        release = threading.Event()
        original_gate = connection._channel_gate

        def track_gate(key: str):
            gate = original_gate(key)
            if threading.current_thread() is not threading.main_thread():
                got_reference.set()
            return gate

        def second_watch() -> None:
            with connection.channel_baseline(channel):
                entered.set()
                release.wait(timeout=3)

        worker = threading.Thread(target=second_watch, daemon=True)
        try:
            with mock.patch.object(connection, "_channel_gate", side_effect=track_gate):
                with connection.channel_baseline(channel):
                    worker.start()
                    self.assertTrue(got_reference.wait(timeout=3))
                    self.assertEqual(connection._channel_gates[channel][1], 2)
                    self.assertFalse(entered.is_set())
                self.assertTrue(entered.wait(timeout=3))
                self.assertEqual(connection._channel_gates[channel][1], 1)
        finally:
            release.set()
            if worker.ident is not None:
                worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertNotIn(channel, connection._channel_gates)
        for index in range(50):
            with connection.channel_baseline(f"session:codex:{index}"):
                pass
        self.assertEqual(connection._channel_gates, {})

    def test_hold_count_overflow_emits_one_resync_after_watch_response(self) -> None:
        channel = "session:codex:bounded"
        sent: list[dict] = []
        connection = Connection("bounded", sent.append)
        with mock.patch("corral.remote.service._MAX_HELD_EVENT_COUNT", 2):
            with connection.channel_baseline(channel) as baseline:
                for seq in range(1, 7):
                    connection.emit_event(channel, protocol.event(channel, {
                        "kind": "delta", "from_seq": seq, "messages": [{"seq": seq, "text": str(seq)}],
                    }))
                connection.emit(protocol.response(1, {"active_streams": []}))
                baseline.snapshot({"active_streams": []})
        self.assertEqual([frame["t"] for frame in sent], ["res", "evt"])
        self.assertEqual(sent[1]["d"], {"resync": True})
        connection.emit_event(channel, protocol.event(channel, {"kind": "attention", "attention": "working"}))
        self.assertEqual(sent[-1]["d"]["kind"], "attention", "normal delivery resumes after the gap")

    def test_hold_byte_overflow_counts_coalesced_stream_chunks(self) -> None:
        channel = "session:codex:bounded-bytes"
        sent: list[dict] = []
        connection = Connection("bounded", sent.append)
        first = protocol.event(channel, {
            "kind": "stream", "stream_id": "s1", "op": "delta", "rev": 1, "delta": "A" * 40,
        })
        second = protocol.event(channel, {
            "kind": "stream", "stream_id": "s1", "op": "delta", "rev": 2, "delta": "B" * 40,
        })
        limit = len(protocol.dumps(first)) + len(protocol.dumps(second)) - 1
        with mock.patch("corral.remote.service._MAX_HELD_EVENT_BYTES", limit):
            with connection.channel_baseline(channel) as baseline:
                connection.emit_event(channel, first)
                connection.emit_event(channel, second)
                connection.emit(protocol.response(1, {"active_streams": []}))
                baseline.snapshot({"active_streams": []})
        self.assertEqual([frame["t"] for frame in sent], ["res", "evt"])
        self.assertEqual(sent[1]["d"], {"resync": True})

    def _service(self, hub: _StreamRaceHub) -> RemoteService:
        service = RemoteService(hub=hub)  # type: ignore[arg-type]
        service.is_known_device = lambda _key: True
        service.device_access = lambda _key: "full"
        service.reconcile_devices = lambda: 0
        hub.service = service
        return service

    def _connection(
        self,
        service: RemoteService,
        frames: list[dict],
        *,
        device: str = "aa",
        chat_streaming: bool = True,
    ) -> Connection:
        connection = Connection(device * 32, frames.append)
        connection.paired = True
        connection.access = "full"
        connection.chat_streaming = chat_streaming
        service.attach(connection)
        connection.paired = True
        return connection

    def _dispatch_watch(self, service: RemoteService, connection: Connection, req_id: int = 1) -> None:
        request = protocol.request(req_id, protocol.M_SESSION_WATCH, {"key": _StreamRaceHub.KEY})
        service.dispatch(connection, request, reply=connection.send)

    def _wait_for(self, predicate, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("condition not met before timeout")

    @staticmethod
    def _responses(frames: list[dict], req_id: int | None = None) -> list[dict]:
        return [
            item for item in frames
            if item.get("t") == "res" and (req_id is None or item.get("id") == req_id)
        ]

    @staticmethod
    def _events(frames: list[dict]) -> list[dict]:
        return [item for item in frames if item.get("t") == "evt"]

    def test_delta_burst_inside_watch_page_is_written_after_the_baseline(self) -> None:
        hub = _StreamRaceHub()
        hub.bursts = ["B", "C"]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(frames) and self._events(frames))

        response = self._responses(frames)[0]
        baseline, = response["d"]["active_streams"]
        events = self._events(frames)
        self.assertEqual((baseline["rev"], baseline["text"]), (1, "A"))
        self.assertLess(frames.index(response), frames.index(events[0]))
        self.assertEqual(len(events), 1, "held deltas coalesce per stream")
        self.assertEqual((events[0]["d"]["op"], events[0]["d"]["rev"]), ("delta", 3))
        self.assertEqual(events[0]["d"]["delta"], "BC")
        self.assertEqual(baseline["text"] + events[0]["d"]["delta"], hub.text)

    def test_one_watchers_page_does_not_hold_another_watcher(self) -> None:
        hub = _StreamRaceHub()
        service = self._service(hub)
        first_frames: list[dict] = []
        first = self._connection(service, first_frames, device="aa")
        self._dispatch_watch(service, first)
        self._wait_for(lambda: self._responses(first_frames))

        hub.bursts = ["B"]
        received_immediately: list[bool] = []
        hub.after_publish = lambda: received_immediately.append(bool(self._events(first_frames)))
        second_frames: list[dict] = []
        second = self._connection(service, second_frames, device="bb")
        self._dispatch_watch(service, second)
        self._wait_for(lambda: self._responses(second_frames) and self._events(second_frames))

        self.assertEqual(received_immediately, [True])
        first_event = self._events(first_frames)[0]
        self.assertEqual((first_event["d"]["rev"], first_event["d"]["delta"]), (2, "B"))
        second_response = self._responses(second_frames)[0]
        second_event = self._events(second_frames)[0]
        baseline, = second_response["d"]["active_streams"]
        self.assertEqual((baseline["rev"], baseline["text"]), (1, "A"))
        self.assertLess(second_frames.index(second_response), second_frames.index(second_event))
        self.assertEqual(baseline["text"] + second_event["d"]["delta"], hub.text)

    def test_rewatch_baseline_stays_ahead_of_its_following_delta(self) -> None:
        hub = _StreamRaceHub()
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection, req_id=1)
        self._wait_for(lambda: self._responses(frames, 1))
        hub.publish("B")
        self._wait_for(lambda: self._events(frames))
        hub.bursts = ["C"]
        self._dispatch_watch(service, connection, req_id=2)
        self._wait_for(lambda: len(self._responses(frames)) == 2 and len(self._events(frames)) == 2)

        first_response, second_response = self._responses(frames)
        first_delta, second_delta = self._events(frames)
        first_baseline, = first_response["d"]["active_streams"]
        second_baseline, = second_response["d"]["active_streams"]
        self.assertEqual((first_baseline["rev"], first_baseline["text"]), (1, "A"))
        self.assertEqual((second_baseline["rev"], second_baseline["text"]), (2, "AB"))
        order = [
            frames.index(first_response),
            frames.index(first_delta),
            frames.index(second_response),
            frames.index(second_delta),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(second_baseline["text"] + second_delta["d"]["delta"], hub.text)

    def test_watch_snapshot_uses_the_control_lane_when_stream_frames_do(self) -> None:
        hub = _StreamRaceHub()
        service = self._service(hub)
        control: list[dict] = []
        data: list[dict] = []
        modern = self._connection(service, control, device="cc")
        modern.data_send = data.append
        service.handle(
            modern,
            protocol.request(1, protocol.M_SESSION_WATCH, {"key": _StreamRaceHub.KEY}),
        )
        self.assertTrue(self._responses(control))
        self.assertEqual(data, [])

        legacy_control: list[dict] = []
        legacy_data: list[dict] = []
        legacy = self._connection(service, legacy_control, device="dd", chat_streaming=False)
        legacy.data_send = legacy_data.append
        service.handle(
            legacy,
            protocol.request(2, protocol.M_SESSION_WATCH, {"key": _StreamRaceHub.KEY}),
        )
        self.assertEqual(legacy_control, [])
        self.assertTrue(self._responses(legacy_data))
        self.assertNotIn("active_streams", legacy_data[0]["d"])

    def test_straddled_delta_is_rebased_on_the_baseline_that_was_written(self) -> None:
        """A chunk queued before the snapshot read is not replayed on top of it.

        Protocol-level proof: the response is written first and carries rev 2 /
        ``AB``; the only following frame is ``rev 3 delta C``. Applying the
        client's revision guards in wire order yields ``ABC`` — the host never
        sends ``rev 3 delta BC``, which would render ``ABBC``.
        """
        hub = _StreamRaceHub()
        hub.pre_bursts = ["B"]
        hub.bursts = ["C"]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(frames) and self._events(frames))

        response = self._responses(frames)[0]
        baseline, = response["d"]["active_streams"]
        events = self._events(frames)
        self.assertEqual((baseline["rev"], baseline["text"]), (2, "AB"))
        self.assertEqual(len(frames), 2, "only the baseline and one rebased delta")
        self.assertLess(frames.index(response), frames.index(events[0]))
        self.assertEqual(len(events), 1)
        self.assertEqual(
            (events[0]["d"]["op"], events[0]["d"]["rev"], events[0]["d"]["delta"]),
            ("delta", 3, "C"),
        )

        client = _DraftRevisions()
        client.apply_watch(response["d"])
        for event in events:
            client.apply_event(event)
        self.assertEqual(client.text("s1"), "ABC")
        self.assertEqual(client.text("s1"), hub.text)

    def test_held_delta_reports_the_first_revision_of_its_run(self) -> None:
        """A merged delta says which revisions its text covers.

        The baseline is rev 2 / ``AB``; the queued pre-snapshot chunk ``B`` is
        dropped and the surviving ``C`` (rev 3) plus ``D`` (rev 4) merge into one
        frame with ``first_rev 3`` and ``rev 4``, so a client can tell exactly
        where the run starts after the snapshot.
        """
        hub = _StreamRaceHub()
        hub.pre_bursts = ["B"]
        hub.bursts = ["C", "D"]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(frames) and self._events(frames))

        baseline, = self._responses(frames)[0]["d"]["active_streams"]
        delta = self._events(frames)[0]["d"]
        self.assertEqual((baseline["rev"], baseline["text"]), (2, "AB"))
        self.assertEqual((delta["first_rev"], delta["rev"], delta["delta"]), (3, 4, "CD"))

    def test_non_contiguous_deltas_are_not_merged(self) -> None:
        """A missing revision stays visible instead of being compressed away."""
        hub = _StreamRaceHub()
        hub.pre_bursts = ["B"]
        hub.after_page = [
            lambda: hub.publish("C"),
            # The broker advanced past one revision with no delivered chunk.
            lambda: setattr(hub, "skip_next", 1),
        ]
        hub.bursts = ["D"]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: len(self._events(frames)) >= 2)

        baseline, = self._responses(frames)[0]["d"]["active_streams"]
        first, second = (item["d"] for item in self._events(frames))
        self.assertEqual((baseline["rev"], baseline["text"]), (2, "AB"))
        self.assertEqual((first["first_rev"], first["rev"], first["delta"]), (3, 3, "C"))
        # `D` is rev 5: it must not merge into `C`, and `first_rev 5` tells a
        # client that revision 4 is missing so it can refetch.
        self.assertEqual((second["first_rev"], second["rev"], second["delta"]), (5, 5, "D"))

        client = _DraftRevisions()
        client.apply_watch(self._responses(frames)[0]["d"])
        for event in self._events(frames):
            client.apply_event(event)
        self.assertEqual(client.text("s1"), "ABCD")

    def test_durable_and_history_reset_frames_keep_their_order_when_held(self) -> None:
        """Coalescing never moves a delta across a durable or reset frame.

        The pre-snapshot chunk ``C`` is already inside the emitted baseline, so
        it must be dropped rather than merged forward; the post-reset chunk
        ``D`` is delivered in its own frame after ``history_reset``.
        """
        hub = _StreamRaceHub()
        hub.text = "AB"
        hub.rev = 2
        hub.pre_bursts = ["C"]
        hub.after_page = [
            lambda: hub.publish_durable(5, "official"),
            lambda: hub.publish_history_reset(2),
        ]
        hub.bursts = ["D"]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: len(frames) >= 4)

        response = self._responses(frames)[0]
        baseline, = response["d"]["active_streams"]
        self.assertEqual((baseline["rev"], baseline["text"]), (3, "ABC"))
        self.assertEqual(frames[0], response)
        durable, reset, delta = frames[1:]
        self.assertEqual((durable.get("d") or {}).get("kind"), "delta")
        self.assertEqual((reset.get("d") or {}).get("kind"), "history_reset")
        self.assertEqual((delta.get("d") or {}).get("kind"), "stream")
        self.assertEqual((delta["d"]["op"], delta["d"]["rev"]), ("delta", 4))
        self.assertEqual(delta["d"]["delta"], "D")
        self.assertNotIn("C", delta["d"]["delta"], "pre-reset text is not replayed after the reset")

        client = _DraftRevisions()
        client.apply_watch(response["d"])
        for event in (durable, reset, delta):
            client.apply_event(event)
        # The reset owns the post-reset state; the following rev-4 delta has no
        # draft to apply to and therefore adds no stale resumable text.
        self.assertEqual(client.drafts, {})
        self.assertEqual(client.generation, 2)

    def test_rewatch_straddle_rebases_on_the_second_snapshot(self) -> None:
        hub = _StreamRaceHub()
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection, req_id=1)
        self._wait_for(lambda: self._responses(frames, 1))
        hub.publish("B")
        self._wait_for(lambda: self._events(frames))
        hub.pre_bursts = ["C"]
        hub.bursts = ["D"]
        self._dispatch_watch(service, connection, req_id=2)
        self._wait_for(lambda: len(self._responses(frames)) == 2 and len(self._events(frames)) == 2)

        first_response, second_response = self._responses(frames)
        live_delta, rebased = self._events(frames)
        first_baseline, = first_response["d"]["active_streams"]
        second_baseline, = second_response["d"]["active_streams"]
        self.assertEqual((first_baseline["rev"], first_baseline["text"]), (1, "A"))
        self.assertEqual((second_baseline["rev"], second_baseline["text"]), (3, "ABC"))
        self.assertEqual((live_delta["d"]["rev"], live_delta["d"]["delta"]), (2, "B"))
        self.assertEqual((rebased["d"]["rev"], rebased["d"]["delta"]), (4, "D"))
        order = [
            frames.index(first_response),
            frames.index(live_delta),
            frames.index(second_response),
            frames.index(rebased),
        ]
        self.assertEqual(order, sorted(order))

        client = _DraftRevisions()
        client.apply_watch(first_response["d"])
        client.apply_event(live_delta)
        client.apply_watch(second_response["d"])
        client.apply_event(rebased)
        self.assertEqual(client.text("s1"), "ABCD")
        self.assertEqual(client.text("s1"), hub.text)

    def test_straddling_page_does_not_hold_another_watcher(self) -> None:
        hub = _StreamRaceHub()
        service = self._service(hub)
        watched_frames: list[dict] = []
        watcher = self._connection(service, watched_frames, device="aa")
        self._dispatch_watch(service, watcher)
        self._wait_for(lambda: self._responses(watched_frames))
        hub.publish("B")
        self._wait_for(lambda: self._events(watched_frames))

        delivered_during_page: list[int] = []
        hub.pre_bursts = ["C"]
        hub.after_page = [lambda: delivered_during_page.append(len(self._events(watched_frames)))]
        hub.bursts = ["D"]
        straddling: list[dict] = []
        second = self._connection(service, straddling, device="bb")
        self._dispatch_watch(service, second)
        self._wait_for(lambda: self._responses(straddling) and self._events(straddling))

        # The already-attached watcher received `C` while the new page was held.
        self.assertEqual(delivered_during_page, [2])
        watched = [(item["d"]["rev"], item["d"]["delta"]) for item in self._events(watched_frames)]
        self.assertEqual(watched, [(2, "B"), (3, "C"), (4, "D")])
        baseline, = self._responses(straddling)[0]["d"]["active_streams"]
        self.assertEqual((baseline["rev"], baseline["text"]), (3, "ABC"))
        self.assertEqual(
            (self._events(straddling)[0]["d"]["rev"], self._events(straddling)[0]["d"]["delta"]),
            (4, "D"),
        )

    def test_baseline_and_following_delta_share_the_control_lane(self) -> None:
        hub = _StreamRaceHub()
        hub.bursts = ["B"]
        service = self._service(hub)
        control: list[dict] = []
        data: list[dict] = []
        connection = self._connection(service, control, device="cc")
        connection.data_send = data.append

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(control) and self._events(control))

        response = self._responses(control)[0]
        delta = self._events(control)[0]
        self.assertEqual(data, [], "stream response and frames never split across lanes")
        self.assertEqual(control.index(response) + 1, control.index(delta))
        self.assertEqual((delta["d"]["rev"], delta["d"]["delta"]), (2, "B"))

    def test_failed_baseline_write_does_not_release_unbaselined_stream_frames(self) -> None:
        hub = _StreamRaceHub()
        hub.pre_bursts = ["B"]
        hub.bursts = ["C"]
        hub.after_page = [lambda: hub.publish_durable(5, "official")]
        service = self._service(hub)
        delivered: list[dict] = []

        def send(item: dict) -> None:
            if item.get("t") == "res":
                raise RuntimeError("baseline write failed")
            delivered.append(item)

        connection = Connection("ee" * 32, send)
        connection.paired = True
        connection.access = "full"
        connection.chat_streaming = True
        service.attach(connection)
        connection.paired = True

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._events(delivered))

        events = self._events(delivered)
        self.assertTrue(any((item.get("d") or {}).get("kind") == "delta" for item in events))
        self.assertFalse(
            any((item.get("d") or {}).get("kind") == "stream" for item in events),
            "a stream frame without its baseline must not be delivered",
        )

    def test_held_clear_cannot_delete_the_draft_the_snapshot_carries(self) -> None:
        """An ambiguous clear asks for a new baseline without erasing the draft."""
        hub = _StreamRaceHub()
        hub.before_page = [hub.publish_clear, lambda: hub.publish_replace("A")]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(frames) and self._events(frames))

        response = self._responses(frames)[0]
        baseline, = response["d"]["active_streams"]
        self.assertEqual((baseline["rev"], baseline["text"]), (1, "A"))
        event, = self._events(frames)
        self.assertEqual(event["d"], {"resync": True})
        self.assertGreater(frames.index(event), frames.index(response))
        client = _DraftRevisions()
        client.apply_watch(response["d"])
        client.apply_event(event)
        self.assertEqual(client.text("s1"), "A")
        hub.before_page = []
        self._dispatch_watch(service, connection, req_id=2)
        self._wait_for(lambda: len(self._responses(frames)) == 2)
        client.apply_watch(self._responses(frames)[1]["d"])
        self.assertEqual(client.text("s1"), "A")

    def test_clear_after_snapshot_capture_triggers_fresh_baseline(self) -> None:
        hub = _StreamRaceHub()
        hub.after_page = [hub.publish_clear]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(frames) and self._events(frames))
        first = self._responses(frames)[0]
        self.assertEqual(first["d"]["active_streams"][0]["text"], "A")
        marker, = self._events(frames)
        self.assertEqual(marker["d"], {"resync": True})
        self.assertGreater(frames.index(marker), frames.index(first))

        hub.after_page = []
        self._dispatch_watch(service, connection, req_id=2)
        self._wait_for(lambda: len(self._responses(frames)) == 2)
        latest = self._responses(frames)[1]
        self.assertEqual(latest["d"].get("active_streams") or [], [])
        client = _DraftRevisions()
        client.apply_watch(first["d"])
        client.apply_watch(latest["d"])
        self.assertEqual(client.text("s1"), "")

    def test_held_clear_for_an_ended_draft_is_still_delivered(self) -> None:
        hub = _StreamRaceHub()
        hub.before_page = [hub.publish_clear]
        service = self._service(hub)
        frames: list[dict] = []
        connection = self._connection(service, frames)

        self._dispatch_watch(service, connection)
        self._wait_for(lambda: self._responses(frames) and self._events(frames))

        response = self._responses(frames)[0]
        self.assertEqual(response["d"].get("active_streams") or [], [])
        clear = self._events(frames)[0]
        self.assertEqual((clear["d"]["kind"], clear["d"]["op"]), ("stream", "clear"))
        self.assertEqual(clear["d"]["stream_id"], "s1")
        self.assertEqual(frames.index(response), 0)


if __name__ == "__main__":
    unittest.main()
