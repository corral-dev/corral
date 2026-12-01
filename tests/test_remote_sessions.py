"""corral.remote.sessions：会话载荷字段与置顶/搜索/删除后布局一致性。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from corral import split_layout
from corral.embed import Cell, InjectionResult
from corral.i18n import t
from corral.remote import sessions as remote_sessions
from corral.remote.screen import ScreenEncoder
from corral.remote.sessions import ActionError, SessionHub


def _session(
    *,
    source: str = "claude",
    sid: object = "abc123",
    short_id: object = "abc123",
    title: str = "示例会话",
    cwd: str = "/tmp/proj",
    mtime: object = 1_700_000_000.0,
    attention: str = "none",
    last_user: str = "你好",
    last_agent: str = "好的",
) -> dict:
    return {
        "source": source,
        "id": sid,
        "short_id": short_id,
        "cwd": cwd,
        "cwd_display": cwd,
        "mtime": mtime,
        "display_time": "01-01 12:00",
        "size_kb": 1.5,
        "status_tag": "ended",
        "live": False,
        "keepalive_name": None,
        "fallback_title": title,
        "attention_kind": attention,
        "last_user_msg": last_user,
        "last_agent_msg": last_agent,
        "path": "/tmp/hist.jsonl",
    }


class SessionHubPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._env = mock.patch.dict(
            os.environ, {"CORRAL_CACHE_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        split_layout.reset_default_layout_db()
        self.addCleanup(split_layout.reset_default_layout_db)
        self.hub = SessionHub(scan_limit=10)
        # Payload fixtures replace the current list; never discover user history.
        prepare = mock.patch.object(self.hub.store, "prepare_search")
        prepare.start()
        self.addCleanup(prepare.stop)
        self.hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(self.hub.layout_db.close)

    def tearDown(self) -> None:
        self.hub.stop()

    def test_projects_with_unknown_directory_can_cross_wire(self) -> None:
        from corral.projects import project_entries
        from corral.remote import protocol

        entries = project_entries(
            {"claude": [_session(cwd=""), _session(cwd="/workspace/example")]},
            scan_filesystem=False,
        )
        with mock.patch.object(self.hub.store, "projects", return_value=entries):
            payload = self.hub.projects()
        decoded = protocol.loads(protocol.dumps(protocol.response(1, {"projects": payload})))
        projects = decoded["d"]["projects"]
        self.assertEqual(len(projects), 2)
        unknown = next(item for item in projects if not item["path"])
        self.assertIsInstance(unknown["name"], str)
        self.assertTrue(unknown["name"])
        self.assertEqual(unknown["name"], unknown["label"])
        self.assertEqual(unknown["cwd"], "")
        known = next(item for item in projects if item["path"])
        self.assertEqual(known["name"], "example")

    def test_session_payload_coerces_id_and_mtime_for_ios_decoder(self) -> None:
        """手机端 id/short_id 按 String、mtime 按 Double 解码；类型错会整表空白。"""
        session = _session(sid=42, short_id=42, mtime="1700000000")
        with mock.patch.object(self.hub.store, "get_title", return_value="标题"):
            payload = self.hub.session_payload(session, None)
        self.assertEqual(payload["id"], "42")
        self.assertEqual(payload["short_id"], "42")
        self.assertEqual(payload["mtime"], 1_700_000_000.0)
        self.assertIsInstance(payload["pinned"], bool)
        self.assertFalse(payload["pinned"])
        self.assertEqual(payload["attention"], "none")

    def test_list_marker_matches_tui_active_marker(self) -> None:
        """Phone dots come from the TUI rule, never from a merely live process."""
        import time as _time

        now = _time.time()
        idle_live = _session(sid="idle", attention="none", mtime=now - 3600)
        idle_live["live"] = True
        idle_live["keepalive_name"] = "pane-idle"
        recent = _session(sid="recent", attention="none", mtime=now - 5)
        recent["live"] = True
        recent["keepalive_name"] = "pane-recent"
        external = _session(sid="external", attention="none", mtime=now - 5)
        external["live"] = True
        working = _session(sid="working", attention="working", mtime=now - 3600)
        with mock.patch.object(self.hub.store, "get_title", return_value="t"):
            markers = {
                item["id"]: self.hub.session_payload(item, None)["marker"]
                for item in (idle_live, recent, external, working)
            }
        self.assertEqual(
            markers,
            {"idle": "", "recent": "recent", "external": "", "working": "working"},
        )

    def test_list_rows_carry_attention_membership(self) -> None:
        import time as _time

        now = _time.time()
        rows = {
            "working": _session(sid="working", attention="working", mtime=now - 86_400),
            "unread": _session(sid="unread", attention="unread", mtime=now - 7_200),
            "ended": _session(sid="ended", attention="none", mtime=now - 600),
            "stale": _session(sid="stale", attention="none", mtime=now - 7_200),
        }
        rows["viewed"] = _session(sid="viewed", attention="none", mtime=now - 7_200)
        rows["viewed"]["viewed_at"] = now - 60
        with mock.patch.object(self.hub.store, "get_title", return_value="t"):
            flags = {
                sid: self.hub.session_payload(item, None)["needs_attention"]
                for sid, item in rows.items()
            }
        self.assertEqual(
            flags,
            {"working": True, "unread": True, "ended": True, "stale": False, "viewed": True},
        )

    def test_attention_expiry_is_detected_without_history_change(self) -> None:
        import time as _time

        session = _session(sid="a", attention="none", mtime=_time.time() - 600)
        self.hub.store.sessions = {"claude": [session]}
        self.assertTrue(self.hub._detect_marker_changes())
        self.assertFalse(self.hub._detect_marker_changes())
        session["mtime"] = _time.time() - 7_200
        self.assertTrue(self.hub._detect_marker_changes())

    def test_marker_expiry_is_detected_without_history_change(self) -> None:
        import time as _time

        session = _session(sid="m", attention="none", mtime=_time.time() - 5)
        session["keepalive_name"] = "pane-m"
        self.hub.store.sessions = {"claude": [session]}
        self.assertTrue(self.hub._detect_marker_changes())
        self.assertFalse(self.hub._detect_marker_changes())
        session["mtime"] = _time.time() - 3600
        self.assertTrue(self.hub._detect_marker_changes())

    def test_open_detail_receives_marker_without_list_subscription(self) -> None:
        import time as _time

        from sesskit.titles import STATUS_ABORTED

        events = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        session = _session(sid="quota", attention="none", mtime=_time.time())
        session.update(live=True, keepalive_name="pane-quota")
        self.hub.store.sessions = {"claude": [session]}
        # Canonical key differs after a provisional session is retired.
        watch = remote_sessions._ConversationWatch("claude:placeholder", mock.Mock())
        watch.canonical_key = "claude:quota"
        watch.watchers = 1
        self.hub._conversations[watch.key] = watch
        self.assertEqual(self.hub._sessions_watchers, 0)
        self.hub._detect_marker_changes()
        self.assertEqual(events[-1][1]["summary"]["marker"], "recent")
        events.clear()
        session["status_tag"] = STATUS_ABORTED
        self.assertTrue(self.hub._detect_marker_changes())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "session:claude:placeholder")
        self.assertEqual(events[0][1]["kind"], "metadata")
        self.assertEqual(events[0][1]["summary"]["marker"], "")
        self.assertEqual(events[0][1]["summary"]["attention"], "none")
        self.assertTrue(events[0][1]["summary"]["live"])
        events.clear()
        self.assertFalse(self.hub._detect_marker_changes())
        self.assertEqual(events, [])
        session["attention_kind"] = "working"
        self.hub._detect_marker_changes()
        self.assertEqual(events[-1][1]["summary"]["marker"], "working")

    def test_recent_expiry_updates_open_detail_metadata(self) -> None:
        import time as _time

        events = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        session = _session(sid="recent", mtime=_time.time())
        session["keepalive_name"] = "pane-recent"
        self.hub.store.sessions = {"claude": [session]}
        watch = remote_sessions._ConversationWatch("claude:recent", mock.Mock())
        watch.watchers = 1
        self.hub._conversations[watch.key] = watch
        self.hub._detect_marker_changes()
        events.clear()
        session["mtime"] = _time.time() - 3600
        self.hub._detect_marker_changes()
        self.assertEqual(events[-1][1]["summary"]["marker"], "")

    def test_unchanged_capture_skips_screen_parsing_and_encoding(self) -> None:
        session = _session(sid="live")
        session["keepalive_name"] = "pane-live"
        watch = remote_sessions._ScreenWatch("claude:live", ScreenEncoder())
        state = (0, 0, True, False, False, 0, 80, 24)
        grid = [[Cell(ch="o"), Cell(ch="k")]]
        with (
            mock.patch.object(self.hub.store, "find_session", return_value=session),
            mock.patch.object(remote_sessions.embed, "pane_state", return_value=state),
            mock.patch.object(remote_sessions.embed, "capture", return_value="ok"),
            mock.patch.object(remote_sessions.embed, "parse_screen", return_value=grid) as parse_screen,
        ):
            self.assertIsNotNone(self.hub._capture_frame(watch))
            self.assertIsNone(self.hub._capture_frame(watch))
        parse_screen.assert_called_once_with("ok", 80, 24)

    def test_session_payload_carries_no_group_for_phone(self) -> None:
        """移动端没有分组概念：载荷不再带 group，桌面整组置顶也不得带进来。"""
        layout = split_layout.SplitLayoutStore()
        layout.set_group("/tmp/proj", ["claude:a", "codex:b"])
        layout.toggle_group_pin(layout.get_group("claude:a").group_id)
        session = _session(sid="a")
        with mock.patch.object(self.hub.store, "get_title", return_value="A"):
            payload = self.hub.session_payload(session, layout)
        self.assertNotIn("group", payload)
        self.assertFalse(payload["pinned"])

    def test_toggle_pin_independent_session_returns_true_then_false(self) -> None:
        self.assertTrue(self.hub.toggle_pin("claude:solo"))
        layout = self.hub.layout_db.read()
        self.assertIn("claude:solo", layout.pinned_session_keys)
        self.assertFalse(self.hub.toggle_pin("claude:solo"))
        layout = self.hub.layout_db.read()
        self.assertNotIn("claude:solo", layout.pinned_session_keys)

    def test_toggle_pin_group_member_pins_only_that_session(self) -> None:
        """移动端 pin 一条只钉那一条：桌面分屏组、整组置顶都不参与。"""
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        self.assertTrue(self.hub.toggle_pin("claude:a"))
        # 移动端读必须走不提升的快照：默认 read() 的 normalize 会把成员独立钉
        # 提升成整组置顶（桌面侧栏展示用），不能拿它断言手机置顶状态。
        layout = self.hub.layout_db.read_with_promote(skip_promote=True)
        gid = layout.get_group("claude:a").group_id
        self.assertIn("claude:a", layout.pinned_session_keys)
        self.assertNotIn(gid, layout.pinned_group_ids)
        self.assertNotIn("codex:b", layout.pinned_session_keys)
        # 手机列表只靠独立置顶归入置顶区
        session = _session(sid="a")
        with mock.patch.object(self.hub.store, "get_title", return_value="A"):
            payload = self.hub.session_payload(session, layout)
        self.assertTrue(payload["pinned"])

    def test_toggle_pin_twice_unpins_group_member_session(self) -> None:
        """组内会话 pin 两次回到未置顶，不得触碰桌面整组置顶。"""
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        self.assertTrue(self.hub.toggle_pin("claude:a"))
        self.assertFalse(self.hub.toggle_pin("claude:a"))
        layout = self.hub.layout_db.read_with_promote(skip_promote=True)
        gid = layout.get_group("claude:a").group_id
        self.assertNotIn("claude:a", layout.pinned_session_keys)
        self.assertNotIn(gid, layout.pinned_group_ids)

    def test_desktop_write_does_not_persist_phone_pin_as_group_pin(self) -> None:
        """手机 pin 只是独立钉：别的桌面写操作不得把它固化成显式组钉。"""
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        self.assertTrue(self.hub.toggle_pin("claude:a"))
        gid = self.hub.layout_db.read().get_group("claude:a").group_id
        self.hub.layout_db.set_collapsed(gid, True)
        self.assertFalse(self.hub.toggle_pin("claude:a"))
        layout = self.hub.layout_db.read()
        self.assertNotIn(gid, layout.pinned_group_ids)
        self.assertNotIn("claude:a", layout.pinned_session_keys)

    def test_desktop_explicit_group_pin_survives_phone_pin_cycle(self) -> None:
        """桌面显式钉整组：手机 pin/unpin 同组另一条不得清掉它。"""
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        gid = self.hub.layout_db.read().get_group("claude:a").group_id
        snapshot = self.hub.layout_db.toggle_group_pin(gid)
        self.assertIn(gid, snapshot.pinned_group_ids)
        self.assertTrue(self.hub.toggle_pin("claude:a"))
        phone = self.hub.layout_db.read_with_promote(skip_promote=True)
        self.assertIn("claude:a", phone.pinned_session_keys)
        self.assertFalse(self.hub.toggle_pin("claude:a"))
        phone = self.hub.layout_db.read_with_promote(skip_promote=True)
        self.assertNotIn("claude:a", phone.pinned_session_keys)
        layout = self.hub.layout_db.read()
        self.assertIn(gid, layout.pinned_group_ids)

    def test_desktop_group_pin_does_not_leak_into_phone_list(self) -> None:
        """桌面显式钉整组：手机列表仍按独立钉判定，不进置顶区。"""
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        gid = self.hub.layout_db.read().get_group("claude:a").group_id
        snapshot = self.hub.layout_db.toggle_group_pin(gid)
        self.assertIn(gid, snapshot.pinned_group_ids)
        sessions = [_session(sid="a"), _session(sid="b", source="codex")]
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=sessions),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            listed = self.hub.list_sessions()
        by_key = {item["key"]: item for item in listed}
        self.assertFalse(by_key["claude:a"]["pinned"])
        self.assertFalse(by_key["codex:b"]["pinned"])
        self.assertNotIn("group", by_key["claude:a"])
        # 窗口保留是另一回事：桌面侧栏按 layout 画整组置顶，成员必须有行。
        layout = self.hub.layout_db.read()
        self.assertTrue(remote_sessions._session_is_priority(sessions[0], layout))
        self.assertTrue(remote_sessions._session_is_priority(sessions[1], layout))
        self.assertFalse(remote_sessions._session_is_priority(sessions[0], None))

    def test_group_pinned_members_keep_rows_beyond_the_window(self) -> None:
        """整组置顶的成员落在 80 行之外也要下发，否则 Mac 置顶区无行可画。"""
        members = [
            _session(sid="pin1", mtime=1), _session(sid="pin2", mtime=2),
            _session(sid="pin3", mtime=3),
        ]
        self.hub.layout_db.set_group("/tmp/proj", ["claude:pin1", "claude:pin2", "claude:pin3"])
        gid = self.hub.layout_db.read().get_group("claude:pin1").group_id
        self.hub.layout_db.toggle_group_pin(gid)
        idle = [
            _session(sid=f"idle{index}", mtime=1_700_000_000 + index)
            for index in range(120)
        ]
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=idle + members),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            listed = self.hub.list_sessions()
        by_key = {item["key"]: item for item in listed}
        self.assertEqual(len(listed), remote_sessions._PHONE_LIST_LIMIT)
        for key in ("claude:pin1", "claude:pin2", "claude:pin3"):
            self.assertIn(key, by_key, key)
            # 桌面上按整组置顶渲染，手机置顶区仍只认独立钉。
            self.assertFalse(by_key[key]["pinned"], key)

    def test_derived_group_pin_keeps_sibling_rows_beyond_the_window(self) -> None:
        """成员独立钉提升出的派生组钉：桌面同样整组置顶，同组成员也要有行。"""
        siblings = [_session(sid="a", mtime=1), _session(sid="b", source="codex", mtime=2)]
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        self.assertTrue(self.hub.toggle_pin("claude:a"))
        idle = [
            _session(sid=f"idle{index}", mtime=1_700_000_000 + index)
            for index in range(120)
        ]
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=idle + siblings),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            listed = self.hub.list_sessions()
        by_key = {item["key"]: item for item in listed}
        self.assertIn("claude:a", by_key)
        self.assertIn("codex:b", by_key)
        self.assertTrue(by_key["claude:a"]["pinned"])
        self.assertFalse(by_key["codex:b"]["pinned"])

    def test_stale_pin_keys_do_not_crowd_out_other_rows(self) -> None:
        """已删会话的残留置顶键不得占用窗口名额。"""
        self.hub.layout_db.toggle_session_pin("claude:gone")
        idle = [
            _session(sid=f"idle{index}", mtime=1_700_000_000 + index)
            for index in range(120)
        ]
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=idle),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            listed = self.hub.list_sessions()
        self.assertEqual(len(listed), remote_sessions._PHONE_LIST_LIMIT)
        self.assertNotIn("claude:gone", {item["key"] for item in listed})

    def test_list_search_ignores_desktop_group_name(self) -> None:
        sessions = [
            _session(sid="a", title="alpha"),
            _session(source="codex", sid="b", title="beta"),
        ]
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=sessions),
            mock.patch.object(self.hub.store, "get_title", side_effect=lambda s: s["fallback_title"]),
        ):
            limited = self.hub.list_sessions(limit=1)
            self.assertEqual(len(limited), 1)
            miss = self.hub.list_sessions(query="zzz-no-match")
            self.assertEqual(miss, [])

    def test_default_list_keeps_waiting_and_caps_idle_history(self) -> None:
        """手机首包不能把几百条闲置历史整表塞出去，但等待中/置顶必须留下。"""
        sessions = [
            _session(sid=f"idle{index}", title=f"闲置 {index}", mtime=1_700_000_000 + index)
            for index in range(120)
        ]
        sessions.append(_session(sid="wait", title="等你回答", attention="waiting", mtime=1))
        sessions.append(_session(sid="pin", title="置顶", mtime=2))
        self.hub.layout_db.toggle_session_pin("claude:pin")
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=sessions),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            listed = self.hub.list_sessions()
            searched = self.hub.list_sessions(query="等你回答")
        keys = {item["key"] for item in listed}
        self.assertIn("claude:wait", keys)
        self.assertIn("claude:pin", keys)
        self.assertEqual(len(listed), remote_sessions._PHONE_LIST_LIMIT)
        self.assertEqual([item["key"] for item in searched], ["claude:wait"])

    def test_default_list_builds_payloads_only_for_the_window(self) -> None:
        """截窗必须发生在组摘要之前，不能先为几百条闲置会话做完整打包。"""
        sessions = [
            _session(sid=f"idle{index}", title=f"闲置 {index}", mtime=1_700_000_000 + index)
            for index in range(120)
        ]
        calls = {"n": 0}
        real = SessionHub.session_payload

        def wrapped(hub, session, layout=None):
            calls["n"] += 1
            return real(hub, session, layout)

        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=sessions),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
            mock.patch.object(SessionHub, "session_payload", wrapped),
        ):
            listed = self.hub.list_sessions()
        self.assertEqual(len(listed), remote_sessions._PHONE_LIST_LIMIT)
        self.assertEqual(calls["n"], remote_sessions._PHONE_LIST_LIMIT)

    def test_list_snapshot_skips_sessions_when_version_matches(self) -> None:
        sessions = [_session(sid="a", title="alpha"), _session(sid="b", title="beta")]
        calls = {"n": 0}
        real = SessionHub.session_payload

        def wrapped(hub, session, layout=None):
            calls["n"] += 1
            return real(hub, session, layout)

        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=sessions),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            first = self.hub.list_snapshot()
            payload_calls_after_first = 0
            with mock.patch.object(SessionHub, "session_payload", wrapped):
                again = self.hub.list_snapshot(since_version=str(first["version"]))
                payload_calls_after_first = calls["n"]
        self.assertFalse(first["unchanged"])
        self.assertEqual(len(first["sessions"]), 2)
        self.assertTrue(again["unchanged"])
        self.assertNotIn("sessions", again)
        self.assertEqual(again["version"], first["version"])
        self.assertEqual(payload_calls_after_first, 0)

    def test_list_snapshot_repeats_provisional_aliases(self) -> None:
        """客户端保留的新建会话旧键，必须能从每个列表回包（含未变）收敛。"""
        promoted = _session(source="opencode", sid="ses_a", title="real")
        promoted["keepalive_name"] = "corral-opencode-72e038c8"
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=[promoted]),
            mock.patch.object(
                self.hub.store,
                "session_key_migrations",
                return_value={"opencode:3ffbe30a": "opencode:ses_a"},
            ),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            first = self.hub.list_snapshot()
            again = self.hub.list_snapshot(since_version=str(first["version"]))
        expected = {
            "opencode:72e038c8": "opencode:ses_a",
            "opencode:3ffbe30a": "opencode:ses_a",
        }
        self.assertEqual(first["aliases"], expected)
        self.assertTrue(again["unchanged"])
        self.assertNotIn("sessions", again)
        self.assertEqual(again["aliases"], expected)

    def test_list_aliases_use_full_pane_ident(self) -> None:
        """UUID ident 必须整段剥离；完整 id 窗格不产生自指别名。"""
        prefixed = _session(source="opencode", sid="ses_e9345886", title="prefixed")
        prefixed["keepalive_name"] = "corral-opencode-ses_e934"
        full = _session(source="codex", sid="01a16be0-2fbd-7f93-b144-53babd0010fe", title="full")
        full["keepalive_name"] = "corral-codex-01a16be0-2fbd-7f93-b144-53babd0010fe"
        with (
            mock.patch.object(self.hub.store, "all_sessions", return_value=[prefixed, full]),
            mock.patch.object(self.hub.store, "session_key_migrations", return_value={}),
            mock.patch.object(
                self.hub.store, "get_title", side_effect=lambda item: item["fallback_title"]
            ),
        ):
            snapshot = self.hub.list_snapshot()
        self.assertEqual(
            snapshot["aliases"],
            {"opencode:ses_e934": "opencode:ses_e9345886"},
        )

    def test_delete_session_removes_layout_membership(self) -> None:
        self.hub.layout_db.set_group("/tmp/proj", ["claude:a", "codex:b"])
        self.hub.layout_db.toggle_session_pin("claude:solo")
        session = _session(sid="a")
        runtime = mock.Mock()
        with (
            mock.patch.object(self.hub, "require_session", return_value=session),
            mock.patch.object(self.hub, "_runtime_of", return_value=runtime),
            mock.patch.object(self.hub.store, "mark_deleted"),
            mock.patch.object(self.hub.store, "abort_delete"),
        ):
            self.hub.delete_session("claude:a")
        runtime.delete_session.assert_called_once_with(session)
        layout = self.hub.layout_db.read()
        # 只剩一个成员时应解散组
        self.assertIsNone(layout.get_group("codex:b"))
        self.assertEqual(layout.groups, {})

    def test_delete_running_session_stops_before_erasing_history(self) -> None:
        session = _session(sid="running")
        session["keepalive_name"] = "corral-claude-fixture"
        runtime = mock.Mock()
        calls = mock.Mock()
        calls.attach_mock(runtime.delete_session, "delete")
        with (
            mock.patch.object(self.hub, "require_session", return_value=session),
            mock.patch.object(self.hub, "_runtime_of", return_value=runtime),
            mock.patch("corral.keepalive.kill") as kill,
            mock.patch("corral.embed.pane_liveness", return_value="dead") as probe,
        ):
            calls.attach_mock(kill, "stop")
            calls.attach_mock(probe, "probe")
            self.hub.delete_session("claude:running")
        self.assertEqual(calls.mock_calls, [
            mock.call.stop("corral-claude-fixture"),
            mock.call.probe("corral-claude-fixture"),
            mock.call.delete(session),
        ])

    def test_delete_does_not_erase_history_when_stop_is_unconfirmed(self) -> None:
        for state in ("alive", "unknown"):
            with self.subTest(state=state):
                session = _session(sid="running")
                session["keepalive_name"] = "corral-claude-fixture"
                runtime = mock.Mock()
                self.hub.layout_db.set_group("/tmp/proj", ["claude:running", "codex:other"])
                with (
                    mock.patch.object(self.hub, "require_session", return_value=session),
                    mock.patch.object(self.hub, "_runtime_of", return_value=runtime),
                    mock.patch("corral.keepalive.kill", return_value=False),
                    mock.patch("corral.embed.pane_liveness", return_value=state),
                ):
                    with self.assertRaises(ActionError):
                        self.hub.delete_session("claude:running")
                runtime.delete_session.assert_not_called()
                self.assertNotIn("claude:running", self.hub.store._deleted)
                self.assertIsNotNone(self.hub.layout_db.read().get_group("claude:running"))

    def test_delete_failure_releases_provisional_and_canonical_tombstones(self) -> None:
        session = _session(sid="canonical")
        runtime = mock.Mock()
        runtime.delete_session.side_effect = OSError("fixture disk failure")
        with (
            mock.patch.object(self.hub, "require_session", return_value=session),
            mock.patch.object(self.hub, "_runtime_of", return_value=runtime),
        ):
            with self.assertRaises(ActionError):
                self.hub.delete_session("claude:provisional")
        self.assertNotIn("claude:canonical", self.hub.store._deleted)
        self.assertNotIn("claude:provisional", self.hub.store._deleted)

    def test_second_conversation_watcher_still_gets_history(self) -> None:
        """第二路 session.watch 也必须拿到首屏窗口，不能因为共享订阅计数变成空列表。"""
        path = Path(self._tmp.name) / "claude.jsonl"
        path.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "你好"}],
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            first = self.hub.watch_conversation("claude:a")
            second = self.hub.watch_conversation("claude:a")
        self.assertEqual(len(first["messages"]), 1)
        self.assertEqual(first["messages"][0]["text"], "你好")
        self.assertEqual(len(second["messages"]), 1)
        self.assertEqual(second["messages"][0]["text"], "你好")
        self.assertEqual(first["has_more"], False)
        self.hub.unwatch_conversation("claude:a")
        self.hub.unwatch_conversation("claude:a")

    def test_conversation_watch_page_refreshes_replay_without_double_count(self) -> None:
        """The async post-attach page closes the gap without another watcher."""
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["一", "二", "三"])
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            first = self.hub.watch_conversation("claude:a")
            page = self.hub.conversation_watch_page(
                "claude:a", after_seq=1, generation=first["generation"],
            )
            watchers = self.hub._conversations["claude:a"].watchers
        self.assertEqual(watchers, 1)
        self.assertEqual(page["resume"], "replay")
        self.assertEqual([item["seq"] for item in page["messages"]], [2, 3])
        self.hub.unwatch_conversation("claude:a")

    def test_message_page_is_bounded_and_supports_before_cursor(self) -> None:
        items = [
            remote_sessions.richmsg.RichMessage(index, "assistant", f"消息 {index}")
            for index in range(1, 7)
        ]
        page = remote_sessions._message_page(items, limit=3)
        self.assertEqual([item["seq"] for item in page["messages"]], [4, 5, 6])
        self.assertTrue(page["has_more"])
        self.assertEqual(page["oldest_seq"], 4)
        self.assertEqual(page["from"], 4)
        self.assertEqual(page["to"], 6)
        self.assertEqual(page["total"], 6)
        self.assertEqual(page["generation"], 1)

        earlier = remote_sessions._message_page(items, limit=3, before_seq=4)
        self.assertEqual([item["seq"] for item in earlier["messages"]], [1, 2, 3])
        self.assertFalse(earlier["has_more"])

    def test_tool_detail_returns_bodies_omitted_from_wire(self) -> None:
        path = Path(self._tmp.name) / "claude-tools.jsonl"
        path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "uuid": "a1",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": "改完了"},
                                    {
                                        "type": "tool_use",
                                        "id": "toolu_1",
                                        "name": "Bash",
                                        "input": {"command": "echo hello"},
                                    },
                                ],
                            },
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "type": "user",
                            "uuid": "u1",
                            "message": {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_1",
                                        "content": "hello\n",
                                    }
                                ],
                            },
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        session = _session(sid="tools")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            page = self.hub.message_page("claude:tools")
            wire_tools = page["messages"][0].get("tools") or []
            self.assertTrue(wire_tools)
            self.assertNotIn("output", wire_tools[0])
            seq = page["messages"][0]["seq"]
            detail = self.hub.tool_detail("claude:tools", seq=seq)
        self.assertGreaterEqual(detail["total"], 1)
        self.assertIn("hello", detail["tools"][0].get("output", ""))

    def test_opening_session_parses_history_once(self) -> None:
        path = Path(self._tmp.name) / "claude.jsonl"
        path.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "你好"}],
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        session = _session(sid="a")
        session["path"] = str(path)
        reads = {"all": 0}
        original = remote_sessions.richmsg.RichReader.read_all

        def counting(reader, *args, **kwargs):
            reads["all"] += 1
            return original(reader, *args, **kwargs)

        with mock.patch.object(self.hub, "require_session", return_value=session):
            with mock.patch.object(
                remote_sessions.richmsg.RichReader, "read_all", counting
            ):
                first = self.hub.watch_conversation("claude:a")
                page = self.hub.message_page("claude:a")
                prompts = self.hub.prompts("claude:a")
        self.assertEqual(reads["all"], 1)
        self.assertEqual(len(first["messages"]), 1)
        self.assertEqual(len(page["messages"]), 1)
        self.assertEqual(first["generation"], page["generation"])
        self.assertEqual(prompts, [])

    def test_disk_cache_avoids_full_reread_on_new_hub(self) -> None:
        path = Path(self._tmp.name) / "claude.jsonl"
        path.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "缓存命中"}],
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            self.hub.watch_conversation("claude:a")

        hub2 = SessionHub(scan_limit=10)
        self.addCleanup(hub2.stop)
        reads = {"all": 0}
        original = remote_sessions.richmsg.RichReader.read_all

        def counting(reader, *args, **kwargs):
            reads["all"] += 1
            return original(reader, *args, **kwargs)

        with mock.patch.object(hub2, "require_session", return_value=session):
            with mock.patch.object(
                remote_sessions.richmsg.RichReader, "read_all", counting
            ):
                page = hub2.message_page("claude:a")
        self.assertEqual(reads["all"], 0)
        self.assertEqual(page["messages"][0]["text"], "缓存命中")

    def test_watch_without_after_seq_returns_tail(self) -> None:
        """旧手机不传 after_seq，仍拿当前尾部窗口。"""
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["一", "二", "三", "四", "五"])
        session = _session(sid="a")
        session["path"] = str(path)
        session.update(attention_kind="working", live=True)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            page = self.hub.watch_conversation("claude:a", limit=3)
        self.assertEqual(page["resume"], "tail")
        self.assertEqual((page["attention"], page["live"]), ("working", True))
        self.assertEqual([item["seq"] for item in page["messages"]], [3, 4, 5])
        self.assertEqual(page["kind"], "snapshot")
        self.hub.unwatch_conversation("claude:a")

    def test_watch_same_generation_replays_only_the_gap(self) -> None:
        """generation 相同且缺口还在规范化缓存里时，只返回 after_seq 之后的更新。"""
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["一", "二", "三", "四", "五"])
        session = _session(sid="a")
        session["path"] = str(path)
        session.update(attention_kind="working", live=True)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            first = self.hub.watch_conversation("claude:a")
            self.hub.unwatch_conversation("claude:a")
            gap = self.hub.watch_conversation(
                "claude:a",
                after_seq=3,
                generation=first["generation"],
            )
        self.assertEqual(first["resume"], "tail")
        self.assertEqual(gap["resume"], "replay")
        self.assertEqual((gap["attention"], gap["live"]), ("working", True))
        self.assertEqual([item["seq"] for item in gap["messages"]], [4, 5])
        self.assertEqual(gap["generation"], first["generation"])
        self.hub.unwatch_conversation("claude:a")

    def test_watch_generation_mismatch_returns_tail(self) -> None:
        """手机记下的 generation 对不上时，退回当前尾部，不得假装回放。"""
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["一", "二", "三"])
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            first = self.hub.watch_conversation("claude:a")
            self.hub.unwatch_conversation("claude:a")
            page = self.hub.watch_conversation(
                "claude:a",
                after_seq=1,
                generation=first["generation"] + 9,
            )
        self.assertEqual(page["resume"], "tail")
        self.assertEqual(len(page["messages"]), 3)
        self.hub.unwatch_conversation("claude:a")

    def test_empty_replay_is_not_a_clear(self) -> None:
        """已追上时 replay 的 messages 为空，表示没有新缺口，不是让手机清空。"""
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["一", "二"])
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            first = self.hub.watch_conversation("claude:a")
            self.hub.unwatch_conversation("claude:a")
            caught_up = self.hub.watch_conversation(
                "claude:a",
                after_seq=first["newest_seq"],
                generation=first["generation"],
            )
        self.assertEqual(caught_up["resume"], "replay")
        self.assertEqual(caught_up["messages"], [])
        self.assertEqual(first["messages"][0]["text"], "一")
        self.hub.unwatch_conversation("claude:a")

    def test_delta_buffer_overflow_falls_back_to_tail(self) -> None:
        """有界缓冲溢出后，旧序号不可回放，改为当前尾部。"""
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["一", "二", "三"])
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            first = self.hub.watch_conversation("claude:a")
            watch = self.hub._conversations["claude:a"]
            watch.deltas = remote_sessions._DeltaBuffer(maxlen=3)
            watch.deltas.append(
                [
                    remote_sessions.richmsg.RichMessage(index, "assistant", f"增量 {index}")
                    for index in range(1, 6)
                ]
            )
            page = self.hub.watch_conversation(
                "claude:a",
                after_seq=1,
                generation=first["generation"],
            )
        self.assertEqual(page["resume"], "tail")
        self.assertEqual(len(page["messages"]), 3)
        self.hub.unwatch_conversation("claude:a")
        self.hub.unwatch_conversation("claude:a")

    def test_large_history_opens_tail_and_pages_earlier_without_full_parse(self) -> None:
        # P1 新契约：SessKit 冷启动做一次完整解释（不再按字节切块），Corral
        # 只返回尾部窗口并用稳定全局序号翻页；无变更 poll 只 stat 文件。
        path = Path(self._tmp.name) / "claude.jsonl"
        total = 4000
        _write_assistant_jsonl(path, [f"尾部消息-{index}" for index in range(total)])
        session = _session(sid="a")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            page = self.hub.watch_conversation("claude:a")
            reader = self.hub._transcripts["claude:a"].reader
            self.assertTrue(page["has_more"])
            self.assertEqual(page["messages"][-1]["text"], f"尾部消息-{total - 1}")
            self.assertEqual(len(page["messages"]), 80)
            self.assertEqual(page["messages"][0]["text"], f"尾部消息-{total - 80}")

            earlier = self.hub.message_page("claude:a", before_seq=page["oldest_seq"])
            self.assertEqual(len(earlier["messages"]), 80)
            self.assertEqual(earlier["messages"][-1]["text"], f"尾部消息-{total - 81}")
            self.assertLess(earlier["messages"][-1]["seq"], page["oldest_seq"])

            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "uuid": "new",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "追加一条"}],
                            },
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            added = reader.poll()
        self.assertEqual([item.text for item in added], ["追加一条"])
        self.hub.unwatch_conversation("claude:a")

    def test_user_prompts_cover_whole_session_beyond_loaded_window(self) -> None:
        """Your prompts lists every human prompt, not just the paged-in tail."""
        path = Path(self._tmp.name) / "claude-prompts.jsonl"
        lines = []
        for index in range(600):
            lines.append({
                "type": "user",
                "uuid": f"q{index}",
                "message": {"role": "user", "content": f"提问-{index}"},
            })
            lines.append({
                "type": "assistant",
                "uuid": f"a{index}",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "回答"}],
                },
            })
        lines.append({
            "type": "user",
            "uuid": "long",
            "message": {"role": "user", "content": "长" * 2000},
        })
        path.write_text(
            "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
            encoding="utf-8",
        )
        session = _session(sid="p")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            page = self.hub.watch_conversation("claude:p")
            self.assertTrue(page["has_more"])
            result = self.hub.user_prompts("claude:p")
            texts = [row["text"] for row in result["prompts"]]
            self.assertEqual(texts[0], "提问-0")
            self.assertEqual(texts[599], "提问-599")
            self.assertEqual(result["total"], 601)
            self.assertTrue(texts[-1].endswith("…"))
            self.assertLessEqual(len(texts[-1]), remote_sessions.USER_PROMPT_TEXT_LIMIT + 1)
            seqs = [row["seq"] for row in result["prompts"]]
            self.assertEqual(seqs, sorted(seqs))
            # Seqs share the message-page space: paging earlier reaches the first prompt.
            earliest = self.hub.message_page("claude:p", before_seq=seqs[0] + 1, limit=1)
            self.assertEqual(earliest["messages"][0]["seq"], seqs[0])
            self.assertEqual(earliest["messages"][0]["text"], "提问-0")
        self.hub.unwatch_conversation("claude:p")

    def test_export_session_writes_cache_file_and_returns_path(self) -> None:
        path = Path(self._tmp.name) / "claude-export.jsonl"
        _write_assistant_jsonl(path, ["hello export"])
        session = _session(sid="exp1")
        session["path"] = str(path)
        cache_dir = Path(self._tmp.name) / "cache"
        cache_dir.mkdir()
        with (
            mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": str(cache_dir)}),
            mock.patch.object(self.hub, "require_session", return_value=session),
        ):
            exported = self.hub.export_session("claude:exp1")
            compatible = self.hub.export_session("claude:exp1", include_legacy_json=True)
        self.assertEqual(json.loads(compatible["json"])["data"]["events"][0]["text"], "hello export")
        self.assertTrue(os.path.isfile(compatible["path"]))
        self.assertIn("path", exported)
        self.assertNotIn("json", exported)
        exported_path = exported["path"]
        self.assertTrue(os.path.isabs(exported_path))
        self.assertTrue(exported_path.endswith(".jsonl"))
        self.assertIn(f"{os.sep}share{os.sep}", exported_path)
        self.assertEqual(os.path.commonpath([exported_path, str(cache_dir)]), str(cache_dir))
        self.assertTrue(os.path.isfile(exported_path))
        with open(exported_path, encoding="utf-8") as fp:
            rows = [json.loads(line) for line in fp if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["type"], "session_meta")
        self.assertEqual(rows[0]["id"], "exp1")
        self.assertEqual(rows[0]["schema"], "sesskit.transcript/v1")
        self.assertEqual(rows[0]["event_count"], 1)
        self.assertEqual(rows[1]["type"], "assistant_message")
        self.assertEqual(rows[1]["text"], "hello export")

        # Large transcripts (> 3.5 MiB) write to cache cleanly instead of failing a wire transfer cap.
        large_path = Path(self._tmp.name) / "claude-large-export.jsonl"
        _write_assistant_jsonl(large_path, ["x" * 3_800_000])
        large_session = _session(sid="exp-large")
        large_session["path"] = str(large_path)
        with (
            mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": str(cache_dir)}),
            mock.patch.object(self.hub, "require_session", return_value=large_session),
        ):
            large_exported = self.hub.export_session("claude:exp-large", include_legacy_json=True)
        self.assertNotIn("json", large_exported)
        self.assertTrue(os.path.isfile(large_exported["path"]))
        self.assertGreater(os.path.getsize(large_exported["path"]), 3_500_000)

        shell_session = {"source": "shell", "id": "1", "key": "shell:1"}
        with mock.patch.object(self.hub, "require_session", return_value=shell_session):
            with self.assertRaises(ActionError):
                self.hub.export_session("shell:1")

    def test_handoff_prompt_stays_a_human_prompt(self) -> None:
        """接力提示词是真人消息：Your prompts 与对话分页都必须照常返回。"""
        path = Path(self._tmp.name) / "claude-handoff.jsonl"
        handoff = (
            "任务：Subswap 余量不显示\n\n你正在接力一个来自 Cursor 的会话。"
            "请新建自己的会话继续工作；这不是对原会话的原生恢复。"
        )
        lines = [
            {"type": "user", "uuid": "q1", "message": {"role": "user", "content": handoff}},
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "收到"}]},
            },
            {"type": "user", "uuid": "q2", "message": {"role": "user", "content": "继续"}},
        ]
        path.write_text(
            "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
            encoding="utf-8",
        )
        session = _session(sid="handoff")
        session["path"] = str(path)
        with mock.patch.object(self.hub, "require_session", return_value=session):
            prompts = self.hub.user_prompts("claude:handoff")["prompts"]
            page = self.hub.message_page("claude:handoff")
        self.assertEqual([row["text"] for row in prompts], [handoff, "继续"])
        self.assertEqual(
            [item["text"] for item in page["messages"] if item["role"] == "user"],
            [handoff, "继续"],
        )
        self.hub.unwatch_conversation("claude:handoff")

    def test_require_session_follows_placeholder_key_migration(self) -> None:
        """占位卡转正后，手机仍拿着旧键也必须能找到会话，不能报已经不在列表里。"""
        real = _session(sid="real-id", title="正式会话")
        self.hub.store.sessions = {"claude": [real]}
        self.hub.store._session_key_migrations["claude:placeholder"] = "claude:real-id"
        found = self.hub.require_session("claude:placeholder")
        self.assertEqual(found["id"], "real-id")
        with self.assertRaises(remote_sessions.ActionError) as raised:
            self.hub.require_session("claude:missing")
        self.assertEqual(raised.exception.code, "not_found")

    def test_resolve_restart_alias_via_keepalive_name(self) -> None:
        """重启丢迁移表后，旧临时键经精确托管名反查到正式会话。"""
        native = _session(
            source="codex",
            sid="01a0f2c1-eac5-7292-acb8-ce6a5ecd1443",
            short_id="01a0f2c1",
            title="正式会话",
        )
        native["keepalive_name"] = "corral-codex-bbe7b248"
        native["live"] = True
        self.hub.store.sessions = {"codex": [native]}
        self.hub.store._session_key_migrations = {}
        resolved = self.hub.resolve_session_key("codex:bbe7b248")
        self.assertEqual(resolved, "codex:01a0f2c1-eac5-7292-acb8-ce6a5ecd1443")
        found = self.hub.require_session("codex:bbe7b248")
        self.assertEqual(found["id"], "01a0f2c1-eac5-7292-acb8-ce6a5ecd1443")

    def test_resolve_restart_alias_unknown_keeps_not_found(self) -> None:
        """托管名对不上时仍报 not_found，禁止 cwd/标题兜底。"""
        native = _session(source="codex", sid="some-other-id", short_id="some-oth")
        native["keepalive_name"] = "corral-codex-aaaaaaaa"
        native["cwd"] = "/Users/geraltgraham/Codes/Corral"
        self.hub.store.sessions = {"codex": [native]}
        self.hub.store._session_key_migrations = {}
        self.assertEqual(self.hub.resolve_session_key("codex:bbe7b248"), "codex:bbe7b248")
        with self.assertRaises(remote_sessions.ActionError) as raised:
            self.hub.require_session("codex:bbe7b248")
        self.assertEqual(raised.exception.code, "not_found")

    def test_resolve_native_prefix_single_and_ambiguous(self) -> None:
        """原生 id 前缀一对一才认领；多条共享前缀时不串台。"""
        solo = _session(
            source="codex",
            sid="01a0f2c1-eac5-7292-acb8-ce6a5ecd1443",
            short_id="01a0f2c1",
        )
        self.hub.store.sessions = {"codex": [solo]}
        self.hub.store._session_key_migrations = {}
        self.assertEqual(
            self.hub.resolve_session_key("codex:01a0f2c1"),
            "codex:01a0f2c1-eac5-7292-acb8-ce6a5ecd1443",
        )
        first = _session(source="codex", sid="01a0f11d-8af0-1111-1111-111111111111", short_id="01a0f11d")
        second = _session(source="codex", sid="01a0f11d-6feb-2222-2222-222222222222", short_id="01a0f11d")
        self.hub.store.sessions = {"codex": [first, second]}
        self.assertEqual(self.hub.resolve_session_key("codex:01a0f11d"), "codex:01a0f11d")

    def test_key_migration_is_announced_once_to_list_watchers(self) -> None:
        """Retirement reaches list watchers as old_key/new_key, once per pair."""
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        self.hub.store._session_key_migrations["claude:placeholder"] = "claude:real-id"
        self.hub._announce_key_migrations()
        self.assertEqual(events, [])
        self.hub._sessions_watchers = 1
        self.hub._announce_key_migrations()
        self.hub._announce_key_migrations()
        self.assertEqual(
            events, [("sessions", {"old_key": "claude:placeholder", "new_key": "claude:real-id"})]
        )

    def test_conversation_watch_rebinding_keeps_phone_channel(self) -> None:
        """转正后实时订阅仍走手机原来的通道，但读取正式历史。"""
        old_path = Path(self._tmp.name) / "old.jsonl"
        old_path.write_text("", encoding="utf-8")
        new_path = Path(self._tmp.name) / "new.jsonl"
        _write_assistant_jsonl(new_path, ["转正后的回复"])
        placeholder = _session(sid="placeholder")
        placeholder["path"] = str(old_path)
        real = _session(sid="real-id")
        real["path"] = str(new_path)
        self.hub.store.sessions = {"claude": [placeholder]}
        page = self.hub.watch_conversation("claude:placeholder")
        self.assertEqual(page["messages"], [])
        self.hub.store.sessions = {"claude": [real]}
        self.hub.store._session_key_migrations["claude:placeholder"] = "claude:real-id"
        self.hub._follow_key_migrations()
        found = self.hub.require_session("claude:placeholder")
        self.assertEqual(found["id"], "real-id")
        watch = self.hub._conversations["claude:placeholder"]
        self.assertEqual(watch.key, "claude:placeholder")
        self.assertEqual(watch.canonical_key, "claude:real-id")
        cached = self.hub._transcripts["claude:real-id"]
        self.assertEqual([item.text for item in cached.messages], ["转正后的回复"])
        with new_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "later",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "后来追加"}],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        added = watch.reader.poll()
        self.assertEqual([item.text for item in added], ["后来追加"])
        self.hub.unwatch_conversation("claude:placeholder")

    def test_prompts_incremental_poll_publishes_watch_events(self) -> None:
        """watch 之后 prompts/_ensure_transcript 增量读必须推给正在看的通道。"""
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, ["第一句"])
        session = _session(sid="a")
        session["path"] = str(path)
        self.hub.store.sessions = {"claude": [session]}
        page = self.hub.watch_conversation("claude:a")
        self.assertEqual(page["messages"][-1]["text"], "第一句")
        events.clear()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u-new",
                        "message": {"role": "user", "content": "用户新提问"},
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            handle.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a-new",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "助手新回复"}],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        self.hub.prompts("claude:a")
        texts = _delta_role_texts(events)
        self.assertEqual({channel for channel, _payload in events}, {"session:claude:a"})
        self.assertIn(("user", "用户新提问"), texts)
        self.assertIn(("assistant", "助手新回复"), texts)
        self.hub.unwatch_conversation("claude:a")

    def test_rebinding_prompts_publish_to_phone_channel(self) -> None:
        """占位卡转正后，增量仍推到手机原来的通道。"""
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        old_path = Path(self._tmp.name) / "old-live.jsonl"
        old_path.write_text("", encoding="utf-8")
        new_path = Path(self._tmp.name) / "new-live.jsonl"
        _write_assistant_jsonl(new_path, ["转正后的回复"])
        placeholder = _session(sid="placeholder")
        placeholder["path"] = str(old_path)
        real = _session(sid="real-id")
        real["path"] = str(new_path)
        self.hub.store.sessions = {"claude": [placeholder]}
        self.hub.watch_conversation("claude:placeholder")
        self.hub.store.sessions = {"claude": [real]}
        self.hub.store._session_key_migrations["claude:placeholder"] = "claude:real-id"
        self.hub._follow_key_migrations()
        events.clear()
        with new_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "later-live",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "后来追加"}],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        self.hub.prompts("claude:placeholder")
        self.assertEqual({channel for channel, _payload in events}, {"session:claude:placeholder"})
        self.assertIn(("assistant", "后来追加"), _delta_role_texts(events))
        self.hub.unwatch_conversation("claude:placeholder")

    def test_send_text_echoes_user_text_to_phone_channel(self) -> None:
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        session = _session(sid="a")
        session["keepalive_name"] = "pane-a"
        self.hub.store.sessions = {"claude": [session]}
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ) as paste,
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("claude:a", "你好手机")
            paste.assert_called_once_with("pane-a", "你好手机")
            send_key.assert_called_once_with("pane-a", "Enter")
            self.assertEqual(
                events,
                [
                    (
                        "session:claude:a",
                        {
                            "version": 1,
                            "kind": "attention",
                            "session": "claude:a",
                            "attention": "working",
                            "provisional": True,
                            "live": True,
                        },
                    ),
                    (
                        "session:claude:a",
                        {
                            "version": 1,
                            "kind": "echo",
                            "session": "claude:a",
                            "role": "user",
                            "text": "你好手机",
                        },
                    )
                ],
            )
            events.clear()
            self.hub.send_text("claude:a", "")
        self.assertEqual(events, [])

    def test_send_text_restores_native_composer_before_admission_and_paste(self) -> None:
        from corral.ui import terminal_prompt_navigation

        session = _session(source="codex", sid="find")
        session["keepalive_name"] = "pane-find"
        self.hub.store.sessions = {"codex": [session]}
        order = []
        trapped, composer = object(), object()
        captures = iter([trapped, composer])
        with (
            mock.patch.object(remote_sessions.embed, "capture",
                              side_effect=lambda *args: next(captures, composer)),
            mock.patch.object(remote_sessions, "_plain_pane_text", return_value="Find: fixture"),
            mock.patch.object(terminal_prompt_navigation, "restore_composer",
                              side_effect=lambda *args, **kwargs: order.append("restore") or True),
            mock.patch.object(remote_sessions, "_blocked_input_cause",
                              side_effect=lambda snapshot: order.append(("admit", snapshot))),
            mock.patch.object(remote_sessions.embed, "paste_detailed",
                              side_effect=lambda *args: order.append("paste") or InjectionResult(True)),
            mock.patch.object(self.hub, "_submit_enter", return_value=InjectionResult(True)),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("codex:find", "next message")
        self.assertEqual(order, ["restore", ("admit", composer), "paste"])

    def test_send_text_with_quoted_bottom_labels_uses_real_composer_preparation(self) -> None:
        from corral.ui import terminal_prompt_navigation

        for source, marker in [("codex", "›"), ("claude", "❯")]:
            with self.subTest(source=source):
                session = _session(source=source, sid="quoted-labels")
                session["keepalive_name"] = "pane-labels"
                self.hub.store.sessions = {source: [session]}
                screen = f"Assistant explains Back to bottom and Jump to bottom\n{marker} draft\n? for shortcuts"
                with (
                    mock.patch.object(remote_sessions.embed, "capture", return_value=object()),
                    mock.patch.object(remote_sessions, "_plain_pane_text", return_value=screen),
                    mock.patch.object(terminal_prompt_navigation, "_screen",
                                      side_effect=AssertionError("ordinary send entered navigation")),
                    mock.patch.object(remote_sessions.embed, "send_key") as navigation_key,
                    mock.patch.object(remote_sessions.embed, "paste_detailed",
                                      return_value=InjectionResult(True)) as paste,
                    mock.patch.object(self.hub, "_submit_enter", return_value=InjectionResult(True)) as submit,
                    mock.patch.object(remote_sessions.time, "sleep"),
                ):
                    self.hub.send_text(f"{source}:quoted-labels", "next message")
                navigation_key.assert_not_called()
                paste.assert_called_once_with("pane-labels", "next message")
                submit.assert_called_once_with("pane-labels", session)

    def test_send_text_resumes_when_session_not_hosted(self) -> None:
        session = _session(sid="ended")
        self.hub.store.sessions = {"claude": [session]}

        def _fake_resume(key: str) -> dict:
            found = self.hub.store.find_session("claude:ended")
            self.assertIsNotNone(found)
            assert found is not None
            found["keepalive_name"] = "pane-resumed"
            return {"key": key}

        with (
            mock.patch.object(self.hub, "resume_session", side_effect=_fake_resume) as resume,
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ) as paste,
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
            mock.patch.object(self.hub, "_wait_pane_settled") as settle,
        ):
            self.hub.send_text("claude:ended", "快点动手实现")
            resume.assert_called_once_with("claude:ended")
            settle.assert_called_once_with("pane-resumed")
            paste.assert_called_once_with("pane-resumed", "快点动手实现")
            send_key.assert_called_once_with("pane-resumed", "Enter")

    def test_send_text_to_hosted_session_does_not_wait_for_settle(self) -> None:
        session = _session(sid="live")
        session["keepalive_name"] = "pane-live"
        self.hub.store.sessions = {"claude": [session]}
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ),
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ),
            mock.patch.object(remote_sessions.time, "sleep"),
            mock.patch.object(self.hub, "_wait_pane_settled") as settle,
        ):
            self.hub.send_text("claude:live", "继续")
        settle.assert_not_called()

    def test_send_text_never_answers_a_runtime_confirmation_dialog(self) -> None:
        session = _session(sid="untrusted")
        session["keepalive_name"] = "pane-dialog"
        self.hub.store.sessions = {"claude": [session]}
        trust_dialog = (
            " Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ No, exit\n   Yes, I trust this folder\n\n Enter to confirm · Esc to cancel\n"
        )
        with (
            mock.patch.object(remote_sessions.embed, "capture", return_value=trust_dialog),
            mock.patch.object(remote_sessions.embed, "paste_detailed") as paste,
            mock.patch.object(remote_sessions.embed, "send_key_detailed") as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(ActionError) as caught:
                self.hub.send_text("claude:untrusted", "侧边栏能优化一下吗")
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertNotIn("Enter to confirm", caught.exception.message)
        paste.assert_not_called()
        send_key.assert_not_called()

    def test_send_text_never_types_into_an_open_question_picker(self) -> None:
        # Owner report: the picker dropped the pasted message and Enter ticked option 1.
        session = _session(sid="asking")
        session["keepalive_name"] = "pane-question"
        self.hub.store.sessions = {"claude": [session]}
        picker = (
            "│ Which polish do you want (pick any)?\n"
            "❯ 1. [ ] Divider below Quick Start (Recommended)\n"
            "  2. [ ] Keep as it is\n  3. [ ] Type something\n     Submit\n"
            "────────\n  4. Chat about this\n\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel\n"
        )
        with (
            mock.patch.object(remote_sessions.embed, "capture", return_value=picker),
            mock.patch.object(remote_sessions.embed, "paste_detailed") as paste,
            mock.patch.object(remote_sessions.embed, "send_key_detailed") as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(ActionError) as caught:
                self.hub.send_text("claude:asking", "中间加个横线区分一下")
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertEqual(caught.exception.message, t("remote.err.question_open"))
        paste.assert_not_called()
        send_key.assert_not_called()

    def test_ordinary_composer_footer_is_not_a_blocking_dialog(self) -> None:
        composer = "❯ \n  ? for shortcuts · esc to interrupt\n"
        self.assertFalse(remote_sessions._pane_shows_blocking_dialog(composer))
        old_dialog = "Enter to confirm · Esc to cancel\n" + "\n".join(f"line {n}" for n in range(12))
        self.assertFalse(remote_sessions._pane_shows_blocking_dialog(old_dialog))
        self.assertFalse(remote_sessions._pane_shows_question_picker(composer))

    def test_wait_pane_settled_returns_after_quiet_window(self) -> None:
        frames = ["", "Starting ⠋", "Starting ⠙"] + ["› ready"] * 10
        captured: list[str] = []

        def _capture(*_args: object) -> str:
            captured.append(frames[len(captured)])
            return captured[-1]

        # Two clock reads before the loop, then one per poll, 0.3 s apart.
        clock = iter([0.0, 0.0] + [0.3 * n for n in range(1, 20)])
        with (
            mock.patch.object(remote_sessions.embed, "capture", side_effect=_capture),
            mock.patch.object(remote_sessions.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub._wait_pane_settled("pane", quiet=1.0, timeout=20.0)
        # Returned on the first frame after "› ready" stayed unchanged for >= 1 s,
        # never on the empty or spinning frames.
        self.assertEqual(captured[-1], "› ready")
        self.assertLess(len(captured), len(frames))

    def test_wait_pane_settled_gives_up_at_deadline_without_raising(self) -> None:
        counter = iter(range(1000))
        with (
            mock.patch.object(
                remote_sessions.embed, "capture", side_effect=lambda *_: f"spin {next(counter)}"
            ),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub._wait_pane_settled("pane", quiet=1.0, timeout=0.0)

    def test_send_text_recovers_dead_binding_on_same_conversation(self) -> None:
        """Stale binding + failed paste + proven-dead pane → clear, native-resume
        the SAME conversation once, retry the paste on the new pane only."""
        session = _session(sid="stale")
        session["keepalive_name"] = "pane-dead"
        self.hub.store.sessions = {"claude": [session]}

        def _fake_resume(key: str) -> dict:
            self.assertEqual(key, "claude:stale")
            found = self.hub.store.find_session("claude:stale")
            assert found is not None
            self.assertNotIn("keepalive_name", found)
            found["keepalive_name"] = "pane-new"
            return {"key": key}

        pastes: list[tuple[str, str]] = []

        def _fake_paste(name: str, text: str):
            pastes.append((name, text))
            if name == "pane-dead":
                return InjectionResult(False, "pane_gone", False)
            return InjectionResult(True)

        with (
            mock.patch.object(self.hub, "resume_session", side_effect=_fake_resume) as resume,
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="dead"),
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", side_effect=_fake_paste
            ),
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("claude:stale", "继续")
            resume.assert_called_once_with("claude:stale")
            self.assertEqual(
                pastes, [("pane-dead", "继续"), ("pane-new", "继续")]
            )
            send_key.assert_called_once_with("pane-new", "Enter")
            current = self.hub.store.find_session("claude:stale")
            assert current is not None
            self.assertEqual(current.get("keepalive_name"), "pane-new")

    def test_send_text_transient_when_pane_still_alive(self) -> None:
        """Paste fails but the pane is alive → one safe retry on the same live
        binding (certain no-effect failure), then plain transient, no resume,
        nothing restarted, no duplicate process (a busy pane is never resumed)."""
        session = _session(sid="busy")
        session["keepalive_name"] = "pane-busy"
        self.hub.store.sessions = {"claude": [session]}
        with (
            mock.patch.object(self.hub, "resume_session") as resume,
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="alive"),
            mock.patch.object(
                remote_sessions.embed,
                "paste_detailed",
                return_value=InjectionResult(False, "tmux_busy", False),
            ) as paste,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.ActionError) as ctx:
                self.hub.send_text("claude:busy", "继续")
            self.assertEqual(ctx.exception.code, "unavailable")
            message = str(ctx.exception.message)
            self.assertIn("did not respond in time", message)
            self.assertIn("nothing was restarted", message)
            for raw in ("tmux_busy", "pane_gone", "tmux_error", "uncertain"):
                self.assertNotIn(raw, message)
            resume.assert_not_called()
            self.assertEqual(paste.call_count, 2, "one safe retry on the same live pane")
            paste.assert_called_with("pane-busy", "继续")
            current = self.hub.store.find_session("claude:busy")
            assert current is not None
            self.assertEqual(current.get("keepalive_name"), "pane-busy")

    def test_send_text_resume_failure_propagates_own_cause(self) -> None:
        """Dead binding whose same-conversation resume fails → the resume's own
        cause reaches the receipt, never a blind second paste."""
        session = _session(sid="noresume")
        session["keepalive_name"] = "pane-dead"
        self.hub.store.sessions = {"claude": [session]}

        def _boom(_key: str) -> dict:
            raise remote_sessions.ActionError("unavailable", "恢复失败：xxx")

        with (
            mock.patch.object(self.hub, "resume_session", side_effect=_boom),
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="dead"),
            mock.patch.object(
                remote_sessions.embed,
                "paste_detailed",
                return_value=InjectionResult(False, "pane_gone", False),
            ) as paste,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.ActionError) as ctx:
                self.hub.send_text("claude:noresume", "继续")
            self.assertIn("恢复失败", str(ctx.exception.message))
            paste.assert_called_once_with("pane-dead", "继续")

    def test_send_text_uncertain_paste_is_partial_without_resume_or_retry(self) -> None:
        """A paste that may have delivered (timeout) → unknown receipt, never a
        rejection, never a resume, never a second paste."""
        session = _session(sid="unc")
        session["keepalive_name"] = "pane-unc"
        self.hub.store.sessions = {"claude": [session]}
        with (
            mock.patch.object(self.hub, "resume_session") as resume,
            mock.patch.object(
                remote_sessions.embed,
                "paste_detailed",
                return_value=InjectionResult(False, "uncertain", True),
            ) as paste,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.PartialInjectionError):
                self.hub.send_text("claude:unc", "继续")
            resume.assert_not_called()
            paste.assert_called_once_with("pane-unc", "继续")

    def test_send_text_unknown_liveness_never_resumes(self) -> None:
        """Two unknowns (timeout-shaped) are not proof of death: transient, no resume."""
        session = _session(sid="twouk")
        session["keepalive_name"] = "pane-twouk"
        self.hub.store.sessions = {"claude": [session]}
        with (
            mock.patch.object(self.hub, "resume_session") as resume,
            mock.patch.object(
                remote_sessions.embed, "pane_liveness", return_value="unknown"
            ),
            mock.patch.object(
                remote_sessions.embed,
                "paste_detailed",
                return_value=InjectionResult(False, "pane_gone", False),
            ),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.ActionError) as ctx:
                self.hub.send_text("claude:twouk", "继续")
            self.assertEqual(ctx.exception.code, "unavailable")
            resume.assert_not_called()
            current = self.hub.store.find_session("claude:twouk")
            assert current is not None
            self.assertEqual(current.get("keepalive_name"), "pane-twouk")

    def test_send_turn_with_pasted_images_never_resumes_on_text_failure(self) -> None:
        """Image paths already in the pane → text failure is partial, no resume,
        no retry (retrying would replay an image-less turn)."""
        session = _session(source="cursor", sid="imgturn", attention="none")
        session["keepalive_name"] = "pane-img"
        self.hub.store.sessions = {"cursor": [session]}
        with (
            mock.patch.object(self.hub, "resume_session") as resume,
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="alive"),
            mock.patch.object(remote_sessions.embed, "capture", return_value="→ ready"),
            mock.patch.object(
                remote_sessions.embed,
                "save_image_and_paste_path",
                return_value="/tmp/paste-1.png",
            ),
            mock.patch.object(
                remote_sessions.embed,
                "paste_detailed",
                return_value=InjectionResult(False, "pane_gone", False),
            ) as paste,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.PartialInjectionError):
                self.hub.send_turn("cursor:imgturn", "看图说话", images=[b"png-bytes"])
            resume.assert_not_called()
            paste.assert_called_once_with("pane-img", "看图说话")

    def test_concurrent_recoveries_resume_once_and_share_new_binding(self) -> None:
        """Two racing recoveries on one key: a single resume, both retry on it."""
        import threading as _threading

        session = _session(sid="shared")
        session["keepalive_name"] = "pane-dead"
        self.hub.store.sessions = {"claude": [session]}
        resumes: list[str] = []

        def _fake_resume(key: str) -> dict:
            resumes.append(key)
            import time as _time

            _time.sleep(0.05)
            found = self.hub.store.find_session("claude:shared")
            assert found is not None
            found["keepalive_name"] = "pane-new"
            return {"key": key}

        lock = _threading.Lock()
        pastes: list[tuple[str, str]] = []
        first_attempts = _threading.Barrier(2)
        paste_calls = {"n": 0}

        def _fake_paste(name: str, text: str):
            with lock:
                pastes.append((name, text))
                paste_calls["n"] += 1
                first_round = paste_calls["n"] <= 2
            if first_round:
                # Both threads attempt on the stale binding before either may
                # recover, so the stranded-duplicate race is actually exercised.
                first_attempts.wait(timeout=10)
            if name == "pane-dead":
                return InjectionResult(False, "pane_gone", False)
            return InjectionResult(True)

        def _liveness(name: str) -> str:
            return "dead" if name == "pane-dead" else "alive"

        errors: list[BaseException] = []

        def _send() -> None:
            try:
                self.hub.send_text("claude:shared", "继续")
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                errors.append(exc)

        with (
            mock.patch.object(self.hub, "resume_session", side_effect=_fake_resume),
            mock.patch.object(remote_sessions.embed, "pane_liveness", side_effect=_liveness),
            mock.patch.object(remote_sessions.embed, "capture", return_value="→ ready"),
            mock.patch.object(remote_sessions.embed, "paste_detailed", side_effect=_fake_paste),
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            first = _threading.Thread(target=_send)
            second = _threading.Thread(target=_send)
            first.start()
            second.start()
            first.join()
            second.join()
        self.assertEqual(errors, [])
        self.assertEqual(resumes, ["claude:shared"])
        self.assertEqual(
            sorted(pastes),
            [("pane-dead", "继续"), ("pane-dead", "继续"), ("pane-new", "继续"), ("pane-new", "继续")],
        )

    def test_post_resume_failure_says_restarted_not_safe_retry(self) -> None:
        """After a resume, a second failure must not claim nothing restarted."""
        session = _session(sid="again")
        session["keepalive_name"] = "pane-dead"
        self.hub.store.sessions = {"claude": [session]}

        def _fake_resume(key: str) -> dict:
            found = self.hub.store.find_session("claude:again")
            assert found is not None
            found["keepalive_name"] = "pane-new"
            return {"key": key}

        calls = {"n": 0}

        def _fake_paste(name: str, text: str):
            calls["n"] += 1
            return InjectionResult(False, "tmux_error", False)

        with (
            mock.patch.object(self.hub, "resume_session", side_effect=_fake_resume),
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="dead"),
            mock.patch.object(remote_sessions.embed, "paste_detailed", side_effect=_fake_paste),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.ActionError) as ctx:
                self.hub.send_text("claude:again", "继续")
            message = str(ctx.exception.message)
            self.assertIn("was restarted", message)
            self.assertNotIn("nothing was restarted", message)
            for raw in ("pane_gone", "tmux_busy", "tmux_error", "uncertain", "tmux_unavailable"):
                self.assertNotIn(raw, message)
            self.assertEqual(calls["n"], 2)

    def test_resume_locked_reuses_session_id_as_tmux_ident(self) -> None:
        from corral import keepalive
        from corral.store import _restarts_known_session

        session = _session(source="pi", sid="71991543-abcd-4000-8000-000000000001")
        self.hub.store.sessions = {"pi": [session]}
        fake_runtime = mock.Mock()
        fake_runtime.id = "pi"
        fake_runtime.build_resume_plan.return_value = mock.Mock()
        with (
            mock.patch.object(self.hub, "_runtime_of", return_value=fake_runtime),
            mock.patch.object(self.hub, "_adopt_foreign_host", return_value=None),
            mock.patch.object(remote_sessions, "_raise_if_failed_at_start"),
            mock.patch.object(
                keepalive, "new_session_ident", side_effect=AssertionError("must not invent random ident"),
            ),
            mock.patch.object(
                remote_sessions.embed, "host_session", return_value="corral-pi-71991543",
            ) as host_session,
        ):
            self.hub._resume_locked("pi:71991543-abcd-4000-8000-000000000001")
        self.assertEqual(host_session.call_args.args[2], "71991543-abcd-4000-8000-000000000001")
        self.assertTrue(_restarts_known_session("corral-pi-71991543", "pi", [session]))

    def test_send_text_cursor_promotes_with_second_enter(self) -> None:
        """Phone Cursor submits must steer: paste + Enter + empty Enter."""
        session = _session(source="cursor", sid="c1", attention="working")
        session["keepalive_name"] = "pane-cursor"
        self.hub.store.sessions = {"cursor": [session]}
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ) as paste,
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("cursor:c1", "改方向")
            paste.assert_called_once_with("pane-cursor", "改方向")
            self.assertEqual(
                send_key.call_args_list,
                [
                    mock.call("pane-cursor", "Enter"),
                    mock.call("pane-cursor", "Enter"),
                ],
            )

    def test_send_text_cursor_waiting_skips_steer_promote(self) -> None:
        session = _session(source="cursor", sid="c2", attention="waiting")
        session["keepalive_name"] = "pane-cursor"
        self.hub.store.sessions = {"cursor": [session]}
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ),
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("cursor:c2", "选 A")
            send_key.assert_called_once_with("pane-cursor", "Enter")

    def test_opencode_api_steer_applies_only_when_busy(self) -> None:
        cases = [
            ("opencode", "working", True),
            ("opencode", "waiting", False),
            ("opencode", "none", False),
            ("opencode", "unread", False),
            ("claude", "working", False),
            ("cursor", "working", False),
            ("codex", "working", False),
        ]
        for source, attention, expected in cases:
            with self.subTest(source=source, attention=attention):
                self.assertEqual(
                    remote_sessions._opencode_api_steer_applies(
                        _session(source=source, sid="s", attention=attention)
                    ),
                    expected,
                )

    def test_send_text_busy_opencode_steers_via_api(self) -> None:
        """Busy OpenCode must steer through the v2 prompt API, never tmux queue."""
        from corral.ui import terminal_prompt_navigation

        session = _session(source="opencode", sid="ses_busy1", attention="working")
        session["keepalive_name"] = "pane-oc"
        self.hub.store.sessions = {"opencode": [session]}
        events: list = []
        self.hub._on_event = lambda channel, data: events.append(data)
        with (
            mock.patch.object(remote_sessions.embed, "capture", return_value="→ ready"),
            mock.patch.object(
                terminal_prompt_navigation, "restore_composer", return_value=False
            ),
            mock.patch.object(remote_sessions.embed, "paste_detailed") as paste,
            mock.patch.object(remote_sessions.embed, "send_key_detailed") as send_key,
            mock.patch.object(
                remote_sessions, "_opencode_api_prompt", return_value={"id": "msg_1"}
            ) as api,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("opencode:ses_busy1", "换个方向")
        api.assert_called_once_with("ses_busy1", "换个方向")
        paste.assert_not_called()
        send_key.assert_not_called()
        self.assertEqual(
            events,
            [
                {
                    "version": 1,
                    "kind": "attention",
                    "session": "opencode:ses_busy1",
                    "attention": "working",
                    "provisional": True,
                    "live": True,
                },
                {
                    "version": 1,
                    "kind": "echo",
                    "session": "opencode:ses_busy1",
                    "role": "user",
                    "text": "换个方向",
                },
            ],
        )

    def test_send_text_waiting_opencode_keeps_tmux_path(self) -> None:
        """Waiting OpenCode keeps paste+single Enter for the question flow."""
        session = _session(source="opencode", sid="ses_wait1", attention="waiting")
        session["keepalive_name"] = "pane-oc-wait"
        self.hub.store.sessions = {"opencode": [session]}
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ) as paste,
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions, "_opencode_api_prompt") as api,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("opencode:ses_wait1", "选 A")
            api.assert_not_called()
            paste.assert_called_once_with("pane-oc-wait", "选 A")
            send_key.assert_called_once_with("pane-oc-wait", "Enter")

    def test_send_text_idle_opencode_keeps_tmux_path(self) -> None:
        session = _session(source="opencode", sid="ses_idle1", attention="none")
        session["keepalive_name"] = "pane-oc-idle"
        self.hub.store.sessions = {"opencode": [session]}
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ) as paste,
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions, "_opencode_api_prompt") as api,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("opencode:ses_idle1", "在吗")
            api.assert_not_called()
            paste.assert_called_once_with("pane-oc-idle", "在吗")
            send_key.assert_called_once_with("pane-oc-idle", "Enter")

    def test_send_text_busy_opencode_api_failure_is_honest(self) -> None:
        """API steer failure is a plain rejection: no tmux fallback, no echo."""
        from corral.ui import terminal_prompt_navigation

        session = _session(source="opencode", sid="ses_fail1", attention="working")
        session["keepalive_name"] = "pane-oc-fail"
        self.hub.store.sessions = {"opencode": [session]}
        events: list = []
        self.hub._on_event = lambda channel, data: events.append(data)
        with (
            mock.patch.object(remote_sessions.embed, "capture", return_value="→ ready"),
            mock.patch.object(
                terminal_prompt_navigation, "restore_composer", return_value=False
            ),
            mock.patch.object(remote_sessions.embed, "paste_detailed") as paste,
            mock.patch.object(remote_sessions.embed, "send_key_detailed") as send_key,
            mock.patch.object(
                remote_sessions,
                "_opencode_api_prompt",
                side_effect=ActionError("unavailable", "nope"),
            ),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(ActionError):
                self.hub.send_text("opencode:ses_fail1", "换个方向")
        paste.assert_not_called()
        send_key.assert_not_called()
        self.assertEqual(events, [])

    def test_opencode_api_prompt_posts_steer_delivery(self) -> None:
        proc = mock.Mock(returncode=0, stdout=json.dumps({"data": {"id": "msg_1"}}))
        with (
            mock.patch.object(
                remote_sessions.shutil, "which", return_value="/usr/local/bin/opencode"
            ),
            mock.patch.object(remote_sessions.subprocess, "run", return_value=proc) as run,
        ):
            item = remote_sessions._opencode_api_prompt("ses_x", "换个方向")
        self.assertEqual(item, {"id": "msg_1"})
        argv = run.call_args[0][0]
        self.assertEqual(
            argv[:4],
            ["/usr/local/bin/opencode", "api", "POST", "/api/session/ses_x/prompt"],
        )
        body = json.loads(argv[argv.index("-d") + 1])
        self.assertEqual(body, {"text": "换个方向", "delivery": "steer"})

    def test_opencode_api_prompt_rejects_failures(self) -> None:
        import subprocess as _subprocess

        bad_proc = mock.Mock(returncode=1, stdout="")
        bad_json = mock.Mock(returncode=0, stdout="not json")
        no_data = mock.Mock(returncode=0, stdout=json.dumps({"data": None}))
        cases = [
            {"which": None, "run": mock.Mock(return_value=bad_proc)},
            {
                "which": "/usr/local/bin/opencode",
                "run": mock.Mock(return_value=bad_proc),
            },
            {
                "which": "/usr/local/bin/opencode",
                "run": mock.Mock(return_value=bad_json),
            },
            {
                "which": "/usr/local/bin/opencode",
                "run": mock.Mock(return_value=no_data),
            },
            {
                "which": "/usr/local/bin/opencode",
                "run": mock.Mock(side_effect=_subprocess.TimeoutExpired("cmd", 1)),
            },
        ]
        for index, case in enumerate(cases):
            with self.subTest(index=index):
                with (
                    mock.patch.object(remote_sessions.shutil, "which", return_value=case["which"]),
                    mock.patch.object(remote_sessions.subprocess, "run", case["run"]),
                ):
                    with self.assertRaises(ActionError) as caught:
                        remote_sessions._opencode_api_prompt("ses_x", "换个方向")
                self.assertEqual(caught.exception.code, "unavailable")

    def _codex_pane_clearing_after(self, enters_needed: int, *, paste_lag: int = 0):
        """Fake Codex pane: shows the paste after ``paste_lag`` captures and
        clears the composer only once ``enters_needed`` Enters arrived."""
        state = {"enters": 0, "captures": 0, "events": []}
        held = "› fix the bug in @src/app/main.py\n\n  GPT-6.1 · Context 2% used"
        empty = "› Ask Codex to do anything\n\n  GPT-6.1 · Context 2% used"

        def capture(*_args):
            state["captures"] += 1
            if state["enters"] >= enters_needed:
                screen = empty
            elif state["captures"] <= 1 + paste_lag:
                screen = empty
            else:
                screen = held
            state["events"].append(("capture", screen is held))
            return screen

        def send_key(_name, key):
            state["enters"] += 1
            state["events"].append(("key", key))
            return InjectionResult(True)

        return state, capture, send_key

    def _send_to_codex_pane(self, enters_needed: int, *, paste_lag: int = 0):
        session = _session(source="codex", sid="popup")
        session["keepalive_name"] = "pane-popup"
        self.hub.store.sessions = {"codex": [session]}
        state, capture, send_key = self._codex_pane_clearing_after(
            enters_needed, paste_lag=paste_lag
        )
        events: list = []
        self.hub._on_event = lambda channel, data: events.append(data)
        with (
            mock.patch.object(remote_sessions.embed, "capture", side_effect=capture),
            mock.patch.object(remote_sessions.embed, "paste_detailed",
                              return_value=InjectionResult(True)),
            mock.patch.object(remote_sessions.embed, "send_key_detailed", side_effect=send_key),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            try:
                self.hub.send_text("codex:popup", "fix the bug in @src/app/main.py")
            finally:
                state["echoes"] = [e for e in events if e.get("kind") == "echo"]
        return state

    def test_send_text_presses_enter_again_when_popup_swallowed_the_first(self) -> None:
        """Owner report 2026-10-18: `@path` opened a completion popup, Enter
        picked the item and the prompt stayed in the composer as delivered."""
        state = self._send_to_codex_pane(enters_needed=2)
        self.assertEqual(state["enters"], 2)
        self.assertEqual(len(state["echoes"]), 1)

    def test_send_text_single_enter_when_composer_clears(self) -> None:
        state = self._send_to_codex_pane(enters_needed=1)
        self.assertEqual(state["enters"], 1)

    def test_send_text_waits_for_paste_in_composer_before_enter(self) -> None:
        state = self._send_to_codex_pane(enters_needed=1, paste_lag=3)
        first_key = state["events"].index(("key", "Enter"))
        self.assertIn(("capture", True), state["events"][:first_key])

    def test_send_text_still_held_after_retries_is_not_delivered(self) -> None:
        session = _session(source="codex", sid="stuck")
        session["keepalive_name"] = "pane-stuck"
        self.hub.store.sessions = {"codex": [session]}
        state, capture, send_key = self._codex_pane_clearing_after(99)
        events: list = []
        self.hub._on_event = lambda channel, data: events.append(data)
        with (
            mock.patch.object(remote_sessions.embed, "capture", side_effect=capture),
            mock.patch.object(remote_sessions.embed, "paste_detailed",
                              return_value=InjectionResult(True)),
            mock.patch.object(remote_sessions.embed, "send_key_detailed", side_effect=send_key),
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            with self.assertRaises(remote_sessions.PartialInjectionError):
                self.hub.send_text("codex:stuck", "fix the bug in @src/app/main.py")
        self.assertEqual(state["enters"], 1 + remote_sessions._TURN_SUBMIT_RETRIES)
        self.assertNotIn("echo", [e.get("kind") for e in events])

    def test_send_turn_waits_pastes_images_text_and_submits(self) -> None:
        session = _session(source="cursor", sid="turn1", attention="none")
        session["keepalive_name"] = "pane-turn"
        self.hub.store.sessions = {"cursor": [session]}
        captures = iter(["booting", "ready → idle", "working → Add a follow-up"])

        def _capture(_name: str, _scroll: int = 0, _rows: int = 0):
            return next(captures, "working → Add a follow-up")

        with (
            mock.patch.object(remote_sessions.embed, "capture", side_effect=_capture),
            mock.patch.object(
                remote_sessions.embed,
                "save_image_and_paste_path",
                return_value="/tmp/paste-1.png",
            ) as save_img,
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ) as paste,
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="alive"),
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
            mock.patch.object(
                remote_sessions,
                "_composer_holds",
                return_value=False,
            ),
        ):
            paths = self.hub.send_turn(
                "cursor:turn1",
                "改成叫Item888",
                images=[b"png-bytes"],
            )
            self.assertEqual(paths, ["/tmp/paste-1.png"])
            save_img.assert_called_once_with("pane-turn", b"png-bytes")
            paste.assert_called_once_with("pane-turn", "改成叫Item888")
            self.assertEqual(
                send_key.call_args_list,
                [
                    mock.call("pane-turn", "Enter"),
                    mock.call("pane-turn", "Enter"),
                ],
            )

    def test_send_turn_retries_enter_while_prompt_stuck_in_composer(self) -> None:
        session = _session(source="cursor", sid="stuck", attention="none")
        session["keepalive_name"] = "pane-stuck"
        self.hub.store.sessions = {"cursor": [session]}
        # Held through the first confirm window, then cleared after the retry.
        hold_checks = [True] * remote_sessions._SUBMIT_CONFIRM_POLLS + [False]

        with (
            mock.patch.object(
                remote_sessions.embed, "capture", return_value="→ ready"
            ),
            mock.patch.object(
                remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
            ),
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="alive"),
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
            mock.patch.object(
                remote_sessions,
                "_composer_holds",
                side_effect=lambda _runtime, _raw, _text: hold_checks.pop(0),
            ),
        ):
            self.hub.send_turn("cursor:stuck", "改成叫Item888", images=None)
            # initial submit (2 Enters for Cursor) + one retry submit (2 more)
            self.assertEqual(send_key.call_count, 4)

    def test_phone_steer_promote_helper(self) -> None:
        self.assertTrue(
            remote_sessions._phone_steer_promote(
                {"source": "cursor", "attention_kind": "working"}
            )
        )
        self.assertTrue(
            remote_sessions._phone_steer_promote(
                {"source": "cursor", "attention_kind": "none"}
            )
        )
        self.assertFalse(
            remote_sessions._phone_steer_promote(
                {"source": "cursor", "attention_kind": "waiting"}
            )
        )
        self.assertFalse(
            remote_sessions._phone_steer_promote(
                {"source": "claude", "attention_kind": "working"}
            )
        )

    def test_antigravity_submit_key_and_send_text_steer(self) -> None:
        settings_dir = Path(self._tmp.name) / "agy-cfg"
        settings_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(settings_dir)}):
            self.assertEqual(
                remote_sessions._submit_key_for_session(
                    {"source": "antigravity", "attention_kind": "working"}
                ),
                "M-m",
            )
            (settings_dir / "settings.json").write_text(
                json.dumps({"queuedMessages": "queue"}), encoding="utf-8"
            )
            self.assertEqual(
                remote_sessions._submit_key_for_session(
                    {"source": "antigravity", "attention_kind": "working"}
                ),
                "M-m",
            )
            self.assertEqual(
                remote_sessions._submit_key_for_session(
                    {"source": "antigravity", "attention_kind": "waiting"}
                ),
                "Enter",
            )
            self.assertEqual(
                remote_sessions._submit_key_for_session(
                    {"source": "antigravity", "attention_kind": "none"}
                ),
                "Enter",
            )
            (settings_dir / "settings.json").write_text(
                json.dumps({"queuedMessages": "send-immediately"}), encoding="utf-8"
            )
            self.assertEqual(
                remote_sessions._submit_key_for_session(
                    {"source": "antigravity", "attention_kind": "working"}
                ),
                "Enter",
            )
            self.assertEqual(
                remote_sessions._submit_key_for_session(
                    {"source": "claude", "attention_kind": "working"}
                ),
                "Enter",
            )

            (settings_dir / "settings.json").write_text("{}", encoding="utf-8")
            busy = _session(source="antigravity", sid="ag_busy", attention="working")
            busy["keepalive_name"] = "pane-ag-busy"
            waiting = _session(source="antigravity", sid="ag_wait", attention="waiting")
            waiting["keepalive_name"] = "pane-ag-wait"
            self.hub.store.sessions = {"antigravity": [busy, waiting]}

            with (
                mock.patch.object(remote_sessions.embed, "capture", return_value="> "),
                mock.patch.object(
                    remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
                ) as paste,
                mock.patch.object(
                    remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
                ) as send_key,
                mock.patch.object(remote_sessions.time, "sleep"),
            ):
                self.hub.send_text("antigravity:ag_busy", "改用 steering")
                paste.assert_called_once_with("pane-ag-busy", "改用 steering")
                send_key.assert_called_once_with("pane-ag-busy", "M-m")

            with (
                mock.patch.object(remote_sessions.embed, "capture", return_value="> "),
                mock.patch.object(
                    remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
                ) as paste,
                mock.patch.object(
                    remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
                ) as send_key,
                mock.patch.object(remote_sessions.time, "sleep"),
            ):
                self.hub.send_text("antigravity:ag_wait", "选 A")
                paste.assert_called_once_with("pane-ag-wait", "选 A")
                send_key.assert_called_once_with("pane-ag-wait", "Enter")

            with (
                mock.patch.object(
                    remote_sessions.embed, "capture", return_value="Accept-edits mode:\n> "
                ),
                mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="alive"),
                mock.patch.object(
                    remote_sessions.embed, "paste_detailed", return_value=InjectionResult(True)
                ) as paste,
                mock.patch.object(
                    remote_sessions.embed, "send_key_detailed", return_value=InjectionResult(True)
                ) as send_key,
                mock.patch.object(remote_sessions.time, "sleep"),
            ):
                self.hub.send_turn("antigravity:ag_busy", "带图 steering", images=None)
                paste.assert_called_once_with("pane-ag-busy", "带图 steering")
                send_key.assert_called_once_with("pane-ag-busy", "M-m")

    def test_attention_change_publishes_to_conversation_watch(self) -> None:
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        path = Path(self._tmp.name) / "claude.jsonl"
        path.write_text("", encoding="utf-8")
        session = _session(sid="a", attention="working")
        session["path"] = str(path)
        self.hub.store.sessions = {"claude": [session]}
        self.hub.watch_conversation("claude:a")
        self.hub._snapshot_attention()
        events.clear()
        session["attention_kind"] = "waiting"
        self.hub._detect_attention_changes()
        attention = [
            (channel, payload)
            for channel, payload in events
            if payload.get("kind") == "attention"
        ]
        self.assertEqual(len(attention), 1)
        self.assertEqual(attention[0][0], "session:claude:a")
        self.assertEqual(
            attention[0][1],
            {
                "version": 1,
                "kind": "attention",
                "session": "claude:a",
                "attention": "waiting",
                "live": False,
            },
        )
        self.hub.unwatch_conversation("claude:a")

    def test_live_change_publishes_metadata_to_conversation_watch(self) -> None:
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        path = Path(self._tmp.name) / "cursor.jsonl"
        path.write_text("", encoding="utf-8")
        session = _session(source="cursor", sid="fold", attention="working")
        session["path"] = str(path)
        session["live"] = False
        self.hub.store.sessions = {"cursor": [session]}
        self.hub.watch_conversation("cursor:fold")
        self.hub._snapshot_attention()
        self.hub._snapshot_live()
        events.clear()
        session["live"] = True
        self.hub._detect_live_changes()
        metadata = [
            (channel, payload)
            for channel, payload in events
            if payload.get("kind") == "metadata"
        ]
        self.assertEqual(len(metadata), 1)
        self.assertEqual(metadata[0][0], "session:cursor:fold")
        self.assertTrue(metadata[0][1]["summary"]["live"])
        self.assertEqual(metadata[0][1]["summary"]["attention"], "working")
        self.hub.unwatch_conversation("cursor:fold")

    def test_conversation_poll_interval_tightens_when_working(self) -> None:
        path = Path(self._tmp.name) / "claude.jsonl"
        path.write_text("", encoding="utf-8")
        session = _session(sid="a", attention="working")
        session["path"] = str(path)
        self.hub.store.sessions = {"claude": [session]}
        self.hub.watch_conversation("claude:a")
        self.assertEqual(
            self.hub._conversation_poll_interval(),
            remote_sessions._CONVERSATION_ACTIVE_INTERVAL,
        )
        session["attention_kind"] = "none"
        self.assertEqual(
            self.hub._conversation_poll_interval(),
            remote_sessions._CONVERSATION_INTERVAL,
        )
        session["attention_kind"] = "waiting"
        self.assertEqual(
            self.hub._conversation_poll_interval(),
            remote_sessions._CONVERSATION_ACTIVE_INTERVAL,
        )
        self.hub.unwatch_conversation("claude:a")

    def test_paging_earlier_does_not_publish_deltas(self) -> None:
        events: list[tuple[str, dict]] = []
        self.hub._on_event = lambda channel, data: events.append((channel, data))
        path = Path(self._tmp.name) / "claude.jsonl"
        _write_assistant_jsonl(path, [f"消息-{index}" for index in range(90)])
        session = _session(sid="a")
        session["path"] = str(path)
        self.hub.store.sessions = {"claude": [session]}
        page = self.hub.watch_conversation("claude:a")
        events.clear()
        earlier = self.hub.message_page("claude:a", before_seq=page["oldest_seq"])
        self.assertGreater(len(earlier["messages"]), 0)
        self.assertEqual(_delta_role_texts(events), [])
        self.hub.unwatch_conversation("claude:a")

    def test_stop_and_delete_mutate_canonical_key(self) -> None:
        """手机仍拿旧键时，停止/删除必须改正式会话，不能写到已经不存在的占位卡。"""
        real = _session(sid="real-id")
        real["keepalive_name"] = "corral-claude-real"
        self.hub.store.sessions = {"claude": [real]}
        self.hub.store.hosted["claude:real-id"] = "corral-claude-real"
        self.hub.store._session_key_migrations["claude:placeholder"] = "claude:real-id"
        with mock.patch("corral.remote.sessions.keepalive.kill", return_value=True) as mocked:
            self.hub.stop_session("claude:placeholder")
        mocked.assert_called_once_with("corral-claude-real")
        self.assertNotIn("claude:real-id", self.hub.store.hosted)
        stopped = self.hub.store.find_session("claude:real-id")
        self.assertIsNotNone(stopped)
        self.assertFalse(stopped["live"])

        real = _session(sid="real-id")
        self.hub.store.sessions = {"claude": [real]}
        self.hub.store._deleted.clear()
        self.hub.store._session_key_migrations["claude:placeholder"] = "claude:real-id"
        runtime = mock.Mock()
        with mock.patch.object(self.hub, "_runtime_of", return_value=runtime):
            self.hub.delete_session("claude:placeholder")
        runtime.delete_session.assert_called_once()
        self.assertIn("claude:real-id", self.hub.store._deleted)
        self.assertIn("claude:placeholder", self.hub.store._deleted)
        self.assertIsNone(self.hub.store.find_session("claude:real-id"))

    def test_pane_accepts_input_covers_drawn_opencode_composer(self) -> None:
        """Idle OpenCode panes draw ┃/hint and never an arrow (2026-11-04)."""
        self.assertTrue(remote_sessions._pane_accepts_input("› codex"))
        self.assertTrue(remote_sessions._pane_accepts_input("❯ claude"))
        self.assertTrue(remote_sessions._pane_accepts_input("┃  Ask anything… \"fix\""))
        self.assertTrue(
            remote_sessions._pane_accepts_input("┃  pasted draft\n┃  Build · xhigh")
        )
        self.assertFalse(remote_sessions._pane_accepts_input("plain shell output"))
        self.assertFalse(remote_sessions._pane_accepts_input(""))

    def test_prepare_provisional_opencode_accepts_drawn_composer_without_hint(
        self,
    ) -> None:
        """A pasted-but-unsubmitted draft hides the idle hint, yet the drawn
        composer is still interactive (2026-11-04: retries after the image-only
        bug failed here forever with startup_not_ready)."""
        import time

        session = _session(source="opencode", sid="534e2eeb")
        session["provisional"] = True
        session["keepalive_name"] = "pane-oc-draft"
        self.hub.store.sessions = {"opencode": [session]}
        plain = "┃  /tmp/paste-1.png\n┃\n┃  Build · Muse Spark · xhigh"
        with (
            mock.patch.object(self.hub, "_keepalive_name", return_value="pane-oc-draft"),
            mock.patch.object(self.hub, "_pane_proven_dead", return_value=False),
            mock.patch.object(
                remote_sessions.embed, "pane_liveness", return_value="alive"
            ),
            mock.patch.object(remote_sessions.embed, "capture", return_value=object()),
            mock.patch.object(remote_sessions, "_plain_pane_text", return_value=plain),
            mock.patch.object(self.hub, "_ensure_transcript") as ensure,
        ):
            ensure.return_value = mock.Mock(path="hist", generation=3, messages=[])
            result = self.hub.prepare_text_delivery(
                "opencode:534e2eeb", time.monotonic() + 30
            )
        self.assertEqual(result, ("hist", 3, 0, "pane-oc-draft"))

    def test_prepare_provisional_opencode_pre_tui_still_rejected(self) -> None:
        """A pane that has not drawn anything is still not ready."""
        import time

        session = _session(source="opencode", sid="newpane")
        session["provisional"] = True
        session["keepalive_name"] = "pane-oc-new"
        self.hub.store.sessions = {"opencode": [session]}
        with (
            mock.patch.object(self.hub, "_keepalive_name", return_value="pane-oc-new"),
            mock.patch.object(self.hub, "_pane_proven_dead", return_value=False),
            mock.patch.object(
                remote_sessions.embed, "pane_liveness", return_value="alive"
            ),
            mock.patch.object(remote_sessions.embed, "capture", return_value=object()),
            mock.patch.object(remote_sessions, "_plain_pane_text", return_value=""),
        ):
            with self.assertRaises(ActionError):
                self.hub.prepare_text_delivery(
                    "opencode:newpane", time.monotonic() + 2
                )

    def test_send_text_empty_submit_presses_single_guarded_enter(self) -> None:
        """Image-only turns flush via submit-only input.text: one Enter, no
        paste, no echo bubble (2026-11-04)."""
        session = _session(source="opencode", sid="img1")
        session["keepalive_name"] = "pane-oc-img"
        self.hub.store.sessions = {"opencode": [session]}
        events: list = []
        self.hub._on_event = lambda channel, data: events.append(data)
        with (
            mock.patch.object(
                remote_sessions.embed, "paste_detailed"
            ) as paste,
            mock.patch.object(
                remote_sessions.embed, "send_key_detailed",
                return_value=InjectionResult(True),
            ) as send_key,
            mock.patch.object(remote_sessions.time, "sleep"),
        ):
            self.hub.send_text("opencode:img1", "", True)
        paste.assert_not_called()
        send_key.assert_called_once_with("pane-oc-img", "Enter")
        self.assertEqual(events, [])

    def test_antigravity_prompt_chrome_and_blocking_confirm_dialog(self) -> None:
        rule = "─" * 80
        idle_box = f"{rule}\n> Accept-edits mode: file edits auto-approved (shift+tab to cycle)\n{rule}"
        draft_box = f"{rule}\n> draft prompt\n{rule}"
        self.assertTrue(remote_sessions._pane_accepts_input(idle_box))
        self.assertTrue(remote_sessions._pane_accepts_input(draft_box))
        trust = (
            "Do you trust the files in this folder?\n"
            "> 1. Yes, I trust this folder\n"
            "  2. No, exit\n"
            "↑/↓ Navigate · enter Confirm"
        )
        self.assertIsNotNone(remote_sessions._blocked_input_cause(trust))

    def test_prepare_provisional_antigravity_accepts_ruled_composer_box(self) -> None:
        import time

        rule = "─" * 80
        session = _session(source="antigravity", sid="ag123456")
        session["provisional"] = True
        session["keepalive_name"] = "pane-ag-draft"
        self.hub.store.sessions = {"antigravity": [session]}
        plain = f"{rule}\n> hello draft\n{rule}"
        with (
            mock.patch.object(self.hub, "_keepalive_name", return_value="pane-ag-draft"),
            mock.patch.object(self.hub, "_pane_proven_dead", return_value=False),
            mock.patch.object(remote_sessions.embed, "pane_liveness", return_value="alive"),
            mock.patch.object(remote_sessions.embed, "capture", return_value=object()),
            mock.patch.object(remote_sessions, "_plain_pane_text", return_value=plain),
            mock.patch.object(self.hub, "_ensure_transcript") as ensure,
        ):
            ensure.return_value = mock.Mock(path="hist", generation=1, messages=[])
            result = self.hub.prepare_text_delivery("antigravity:ag123456", time.monotonic() + 30)
        self.assertEqual(result, ("hist", 1, 0, "pane-ag-draft"))

    def test_control_worker_accept_startup_trust_handles_antigravity_confirm_footer(self) -> None:
        from corral import control_worker

        dialog = (
            "Do you trust the files in this folder?\n"
            "> 1. Yes, I trust this folder\n"
            "  2. No, exit\n"
            "↑/↓ Navigate · enter Confirm"
        )
        with (
            mock.patch.object(control_worker, "_plain", side_effect=[dialog, "> Accept-edits mode"]),
            mock.patch("corral.embed.send_key") as send_key,
            mock.patch("time.sleep"),
        ):
            accepted = control_worker.accept_startup_trust("antigravity", "pane-ag")
        self.assertTrue(accepted)
        send_key.assert_called_once_with("pane-ag", "Enter")

    def test_runtimes_includes_antigravity_and_excludes_dormant_kimi(self) -> None:
        ag = self.hub.registry.get("antigravity")
        kimi = self.hub.registry.get("kimi")
        with (
            mock.patch.object(ag, "is_available", return_value=True),
            mock.patch.object(kimi, "is_available", return_value=True),
        ):
            payload = self.hub.runtimes()
        by_id = {item["id"]: item for item in payload}
        self.assertIn("antigravity", by_id)
        self.assertEqual(by_id["antigravity"]["available"], True)
        self.assertNotIn("kimi", by_id)


def _delta_role_texts(events: list[tuple[str, dict]]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for _channel, payload in events:
        if payload.get("kind") != "delta":
            continue
        for message in payload.get("messages") or []:
            found.append((str(message.get("role") or ""), str(message.get("text") or "")))
    return found


def _write_assistant_jsonl(path: Path, texts: list[str]) -> None:
    lines = []
    for index, text in enumerate(texts, start=1):
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": f"u{index}",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": text}],
                    },
                },
                ensure_ascii=False,
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class ScanMissBackoffTests(unittest.TestCase):
    """A cache-missing full scan must not repeat at the healthy cadence.

    Measured 2026-11-16: after the shared index went unusable, the daemon ran
    66 scans / 495 s of CPU in 15 minutes (9-23 s each) and the TUI 137 / 207 s
    while every client reconnect waited out the ordinary window.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._env = mock.patch.dict(
            os.environ, {"CORRAL_CACHE_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.hub = SessionHub(scan_limit=10)
        self.addCleanup(self.hub.stop)

    def _scan(self, *, hit: bool, seconds: float) -> None:
        self.hub.store.registry.last_scan_cache_hit_all = hit
        self.hub._note_scan_cost(seconds)

    def test_three_slow_misses_stretch_the_remote_cadence_in_both_triggers(self) -> None:
        self._scan(hit=False, seconds=9.0)
        self._scan(hit=False, seconds=11.0)
        self.assertEqual(self.hub._scan_backoff.stretch(15.0, 15.0), (15.0, 15.0))
        self._scan(hit=False, seconds=19.0)
        reconcile, min_gap = self.hub._scan_backoff.stretch(15.0, 15.0)
        self.assertEqual((reconcile, min_gap), (30.0, 30.0))
        # Memory pressure may already ask for longer; never shorten it.
        self.assertEqual(self.hub._scan_backoff.stretch(60.0, 60.0), (60.0, 60.0))

    def test_backoff_grows_to_a_cap_and_a_cache_hit_clears_it(self) -> None:
        from corral import history_watch

        for _ in range(12):
            self._scan(hit=False, seconds=12.0)
        self.assertLessEqual(
            self.hub._scan_backoff.seconds, history_watch.SCAN_MISS_BACKOFF_MAX_SECONDS
        )
        self.assertGreaterEqual(self.hub._scan_backoff.seconds, 30.0)
        self._scan(hit=True, seconds=0.3)
        self.assertEqual(self.hub._scan_backoff.seconds, 0.0)
        self.assertEqual(self.hub._scan_backoff.stretch(15.0, 15.0), (15.0, 15.0))

    def test_cheap_misses_and_slow_hits_keep_the_healthy_cadence(self) -> None:
        # A quiet host misses nothing worth protecting; a slow cached scan is
        # the index working, not the index being unavailable.
        for _ in range(5):
            self._scan(hit=False, seconds=0.4)
        self.assertEqual(self.hub._scan_backoff.seconds, 0.0)
        for _ in range(5):
            self._scan(hit=True, seconds=8.0)
        self.assertEqual(self.hub._scan_backoff.seconds, 0.0)

    def test_shared_backoff_starts_from_the_caller_cadence(self) -> None:
        from corral.history_watch import ScanMissBackoff

        # The TUI polls at 3-7 s and the hub at 15 s: the first step follows
        # that base instead of a hard-coded floor.
        tui = ScanMissBackoff()
        for _ in range(3):
            tui.note(9.0, False, base=3.0, reason="tui")
        self.assertEqual(tui.stretch(3.0, 3.0), (6.0, 6.0))
        hub = ScanMissBackoff()
        for _ in range(3):
            hub.note(9.0, False, base=15.0, reason="remote")
        self.assertEqual(hub.stretch(15.0, 15.0), (30.0, 30.0))


class StartupHydrationTests(unittest.TestCase):
    """The daemon resolves the first open from the sidebar snapshot.

    A cold first scan costs 15-45 s on the maintainer host (measured
    2026-11-16, 966 sessions), so a readiness window that waited for it made
    every open sit behind the scan even though the previous list was on disk.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._cache = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {"CORRAL_CACHE_DIR": self._tmp.name, "CORRAL_CACHE": "1"},
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        split_layout.reset_default_layout_db()
        self.addCleanup(split_layout.reset_default_layout_db)

    def _write_snapshot(self, key: str = "claude:recent") -> None:
        runtime, ident = key.split(":", 1)
        payload = {
            "version": remote_sessions.SessionStore._SNAPSHOT_VERSION,
            "order": [key],
            "sessions": {runtime: [_session(sid=ident, short_id=ident)]},
        }
        (self._cache / "sidebar-snapshot.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def _hub_with_blocked_load(self, release, entered) -> SessionHub:
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(hub.layout_db.close)
        # The daemon closes the window before the first scan (daemon.run).
        hub.mark_starting()

        def blocked_load(_store) -> None:
            entered.set()
            release.wait(10)

        for patch in (
            mock.patch("corral.history_watch.HistoryWatcher", return_value=mock.Mock()),
            mock.patch.object(SessionHub, "_refresh_loop", lambda self: None),
            mock.patch.object(remote_sessions.SessionStore, "load", blocked_load),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        return hub

    def test_reads_answer_from_the_snapshot_while_the_first_scan_runs(self) -> None:
        import threading

        self._write_snapshot()
        release, entered = threading.Event(), threading.Event()
        hub = self._hub_with_blocked_load(release, entered)
        worker = threading.Thread(target=hub.start, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(5), "start() should still run the first scan")
        try:
            self.assertTrue(hub.wait_ready(0), "reads must not wait for the first scan")
            self.assertEqual(
                [row["key"] for row in hub.list_sessions()], ["claude:recent"]
            )
            # An open resolves the conversation from that row.
            self.assertEqual(
                hub.require_session("claude:recent")["path"], "/tmp/hist.jsonl"
            )
        finally:
            release.set()
            worker.join(5)

    def test_without_a_snapshot_the_readiness_window_still_gates_reads(self) -> None:
        import threading

        release, entered = threading.Event(), threading.Event()
        hub = self._hub_with_blocked_load(release, entered)
        worker = threading.Thread(target=hub.start, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(5))
        try:
            self.assertFalse(hub.wait_ready(0))
        finally:
            release.set()
            worker.join(5)
        self.assertTrue(hub.wait_ready(5))

    def test_start_with_snapshot_starts_single_set_of_background_loops(self) -> None:
        self._write_snapshot()
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(hub.layout_db.close)
        started_targets: list[str] = []

        class _FakeThread:
            def __init__(self, *, target=None, daemon=None, name=None) -> None:
                self.name = name
                started_targets.append(str(name or target))

            def start(self) -> None:
                pass

            def join(self, timeout=None) -> None:
                pass

        with (
            mock.patch("corral.history_watch.HistoryWatcher", return_value=mock.Mock()),
            mock.patch.object(remote_sessions.SessionStore, "load"),
            mock.patch.object(remote_sessions.threading, "Thread", side_effect=_FakeThread),
        ):
            hub.start()
        self.assertEqual(
            started_targets,
            [
                "remote-_refresh_loop",
                "remote-_screen_loop",
                "remote-_conversation_loop",
                "remote-_search_loop",
            ],
        )

    def test_search_loop_stays_idle_until_demanded_then_refreshes(self) -> None:
        import threading

        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(hub.layout_db.close)
        prepare_calls = threading.Event()
        prepare_count = 0
        waits: list[float | None] = []
        first_wait = threading.Event()
        first_release = threading.Event()
        second_wait = threading.Event()
        second_release = threading.Event()

        def fake_prepare():
            nonlocal prepare_count
            prepare_count += 1
            hub.store.search_catalog.ready = True
            prepare_calls.set()

        def fake_wait(timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                first_wait.set()
                first_release.wait(5)
            else:
                second_wait.set()
                second_release.wait(5)
            return hub._search_refresh.is_set()

        index = hub._search_index()
        with (
            mock.patch("corral.schedprio.demote_background"),
            mock.patch.object(hub.store, "prepare_search", side_effect=fake_prepare),
            mock.patch.object(index, "refresh", return_value=0) as idx_refresh,
            mock.patch.object(hub._search_refresh, "wait", side_effect=fake_wait),
        ):
            worker = threading.Thread(target=hub._search_loop, daemon=True)
            worker.start()
            self.assertTrue(first_wait.wait(3))
            self.assertEqual(prepare_count, 0)
            self.assertEqual(idx_refresh.call_count, 0)
            self.assertEqual(waits, [None])
            hub._request_search_refresh(catalog=True)
            first_release.set()
            self.assertTrue(prepare_calls.wait(3))
            self.assertTrue(second_wait.wait(3))
            self.assertEqual(prepare_count, 1)
            self.assertEqual(idx_refresh.call_count, 1)
            self.assertEqual(waits, [None, None])
            hub._stop.set()
            second_release.set()
            worker.join(5)

    def test_refresh_loop_waits_for_loading_done_before_first_refresh(self) -> None:
        import threading

        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(hub.layout_db.close)
        hub._loading_done.clear()
        refresh_entered = threading.Event()
        waited_after_load = False

        def fake_wait(timeout=None):
            nonlocal waited_after_load
            waited_after_load = hub._loading_done.is_set()
            refresh_entered.set()
            return True

        with (
            mock.patch("corral.schedprio.demote_background"),
            mock.patch.object(hub, "_ensure_state_worker", return_value=mock.Mock()),
            mock.patch.object(hub._stop, "wait", side_effect=fake_wait),
            mock.patch.object(hub.store, "refresh", return_value=False) as refresh_mock,
        ):
            worker = threading.Thread(target=hub._refresh_loop, daemon=True)
            worker.start()
            import time

            time.sleep(0.05)
            self.assertFalse(refresh_entered.is_set())
            self.assertEqual(refresh_mock.call_count, 0)
            hub._loading_done.set()
            self.assertTrue(refresh_entered.wait(3))
            self.assertTrue(waited_after_load)
            worker.join(5)

    def test_refresh_loop_wakes_search_only_after_recent_explicit_demand(self) -> None:
        import threading

        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(hub.layout_db.close)
        clock = [1000.0]

        def run_one_refresh_pass(*, demanded_age: float | None) -> bool:
            hub._stop.clear()
            hub._loading_done.set()
            hub._search_refresh.clear()
            hub._search_demanded_at = (
                0.0 if demanded_age is None else clock[0] - demanded_age
            )
            step = [0]

            def fake_stop_wait(_timeout=None):
                step[0] += 1
                if step[0] == 1:
                    clock[0] += remote_sessions._REFRESH_RECONCILE + 1.0
                    return False
                return True

            with (
                mock.patch("corral.schedprio.demote_background"),
                mock.patch("corral.history_watch.memory_pressured", return_value=False),
                mock.patch.object(hub, "_ensure_state_worker", return_value=mock.Mock()),
                mock.patch.object(hub, "_reclaim_inactive_hosts"),
                mock.patch.object(hub, "_reconcile_hosted_lifecycle"),
                mock.patch.object(hub, "_retry_failed_resumes"),
                mock.patch.object(hub.store, "refresh", return_value=True),
                mock.patch.object(hub.store, "poll_title_updates", return_value=set()),
                mock.patch.object(remote_sessions.time, "monotonic", side_effect=lambda: clock[0]),
                mock.patch.object(hub._stop, "wait", side_effect=fake_stop_wait),
            ):
                worker = threading.Thread(target=hub._refresh_loop, daemon=True)
                worker.start()
                worker.join(5)
            return hub._search_refresh.is_set()

        self.assertFalse(run_one_refresh_pass(demanded_age=None))
        self.assertFalse(run_one_refresh_pass(demanded_age=remote_sessions._SEARCH_ACTIVE_WINDOW + 10.0))
        self.assertTrue(run_one_refresh_pass(demanded_age=10.0))

    def test_store_refresh_reuses_live_merge_on_unchanged_shared_scan(self) -> None:
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        store = hub.store
        scanned = {"claude": [_session(sid="steady")]}
        store.registry.scan_all = lambda *a, **kw: scanned
        store.registry.last_scan_shared = True
        store.registry.last_scan_cache_hit_all = True
        store.load()
        store._remembered_scan_ids = lambda: {}
        store._last_full_merge_at = 0.0
        with (
            mock.patch.object(store, "_merge_live_state") as live_merge,
            mock.patch.object(store, "_merge_scanned") as full_merge,
        ):
            store.refresh()
            live_merge.assert_called_once_with()
            full_merge.assert_not_called()

            # Mutating scanned session metadata must trigger a full merge.
            scanned["claude"][0]["mtime"] += 5
            store.refresh()
            full_merge.assert_called_once_with(scanned)

    def test_poll_title_updates_skips_regex_when_cache_unchanged(self) -> None:
        from corral import titles

        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        store = hub.store
        sess = _session(sid="titled")
        store.sessions = {"claude": [sess]}
        store.poll_title_updates()
        self.assertIn("claude:titled", store.display_titles)
        with mock.patch.object(
            titles,
            "resolve_initial_title",
            side_effect=AssertionError("should skip unchanged resolution"),
        ):
            self.assertEqual(store.poll_title_updates(), set())

    def test_antigravity_db_signature_is_per_session_and_falls_back_to_stat(self) -> None:
        from corral import store as store_module
        from corral.scan import antigravity as scan_antigravity

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ag-root"
            db = root / "conversation_summaries.db"
            wal = root / "conversation_summaries.db-wal"
            (root / "brain" / "sess-a" / ".system_generated" / "logs").mkdir(parents=True)
            (root / "brain" / "sess-b" / ".system_generated" / "logs").mkdir(parents=True)
            db.write_bytes(b"db-1")
            wal.write_bytes(b"wal-1")
            sess_a = {
                "source": "antigravity",
                "id": "sess-a",
                "path": str(root / "brain" / "sess-a" / ".system_generated" / "logs" / "transcript_full.jsonl"),
            }
            sess_b = {
                "source": "antigravity",
                "id": "sess-b",
                "path": str(root / "brain" / "sess-b" / ".system_generated" / "logs" / "transcript_full.jsonl"),
            }
            summaries = {
                "sess-a": {
                    "root": str(root),
                    "last_modified_time": "2026-11-19T10:00:00Z",
                    "status": "CASCADE_RUN_STATUS_RUNNING",
                    "step_count": 5,
                    "not_fully_idle": True,
                    "killed": False,
                    "last_user_input_time": "2026-11-19T09:59:50Z",
                },
                "sess-b": {
                    "root": str(root),
                    "last_modified_time": "2026-11-19T08:00:00Z",
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "step_count": 10,
                    "not_fully_idle": False,
                    "killed": False,
                    "last_user_input_time": "2026-11-19T07:59:00Z",
                },
            }
            with mock.patch.object(scan_antigravity, "_read_all_summaries", return_value=summaries):
                sig_a1 = store_module._antigravity_db_signature(sess_a, memo={})
                sig_b1 = store_module._antigravity_db_signature(sess_b, memo={})
                # Shared WAL grows, but only sess-a's summary row changed.
                wal.write_bytes(b"wal-2-bigger")
                summaries["sess-a"]["step_count"] = 6
                sig_a2 = store_module._antigravity_db_signature(sess_a, memo={})
                sig_b2 = store_module._antigravity_db_signature(sess_b, memo={})
                self.assertNotEqual(sig_a1, sig_a2)
                self.assertEqual(sig_b1, sig_b2)

            # Empty summaries fall back to raw DB+WAL stat signatures.
            with mock.patch.object(scan_antigravity, "_read_all_summaries", return_value={}):
                fallback_1 = store_module._antigravity_db_signature(sess_b, memo={})
                wal.write_bytes(b"wal-3-even-bigger")
                fallback_2 = store_module._antigravity_db_signature(sess_b, memo={})
                self.assertNotEqual(fallback_1, fallback_2)

    def test_retained_snapshot_skips_search_refresh_when_all_keys_found(self) -> None:
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        hub.layout_db = split_layout.SidebarLayoutDB()
        self.addCleanup(hub.layout_db.close)
        session = _session(sid="present")
        hub.store.sessions = {"claude": [session]}
        hub.store.search_catalog.ready = False
        hub._search_refresh.clear()
        result = hub.list_snapshot(retained_keys=["claude:present"])
        self.assertEqual(result["missing_keys"], [])
        self.assertEqual(len(result["retained_sessions"]), 1)
        self.assertFalse(hub._search_refresh.is_set())

    def test_session_payload_and_window_version_include_loop_count(self) -> None:
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        session = _session(sid="looped")
        session["loop_count"] = 18
        payload = hub.session_payload(session)
        self.assertEqual(payload["loop_count"], 18)

        v1 = hub._window_version([session], None)
        session["loop_count"] = 19
        v2 = hub._window_version([session], None)
        self.assertNotEqual(v1, v2)

        session["loop_count"] = -5
        self.assertIsNone(hub.session_payload(session)["loop_count"])

    def test_session_payload_and_window_version_include_last_msg_role(self) -> None:
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        session = _session(sid="roleflip", last_user="问", last_agent="答")
        self.assertEqual(hub.session_payload(session)["last_msg_role"], "")

        session["last_msg_role"] = "assistant"
        self.assertEqual(hub.session_payload(session)["last_msg_role"], "assistant")
        v1 = hub._window_version([session], None)

        session["last_msg_role"] = "user"
        self.assertEqual(hub.session_payload(session)["last_msg_role"], "user")
        v2 = hub._window_version([session], None)
        self.assertNotEqual(v1, v2)

        session["last_msg_role"] = "invalid"
        self.assertEqual(hub.session_payload(session)["last_msg_role"], "")

    def test_hosted_handoff_updates_version_aliases_and_reconciles_stale_terminals(self) -> None:
        events: list[tuple[str, dict]] = []
        hub = SessionHub(scan_limit=10, on_event=lambda ch, ev: events.append((ch, ev)))
        self.addCleanup(hub.stop)

        old_session = _session(source="antigravity", sid="da9edb2f")
        old_session["live"] = False
        new_session = _session(source="antigravity", sid="7277bffd")
        new_session["live"] = True

        v_unhosted = hub._window_version([new_session], None)
        new_session["keepalive_name"] = "corral-antigravity-0c28bcdb"
        v_hosted = hub._window_version([new_session], None)
        self.assertNotEqual(v_unhosted, v_hosted)

        hub.store._session_key_migrations["antigravity:0c28bcdb"] = "antigravity:da9edb2f"
        aliases = hub._list_aliases([old_session, new_session])
        self.assertEqual(aliases.get("antigravity:0c28bcdb"), "antigravity:7277bffd")

        stopped: list[str] = []

        class _FakeStream:
            def __init__(self, name: str) -> None:
                self.name = name

            def stop(self) -> None:
                stopped.append(self.name)

        stream = _FakeStream("corral-antigravity-0c28bcdb")
        hub._announced_migrations.add(("antigravity:0c28bcdb", "antigravity:da9edb2f"))
        hub._terminals["antigravity:0c28bcdb"] = (stream, {"viewer-1"})
        hub._terminals["antigravity:da9edb2f"] = (stream, {"viewer-2"})
        hub._reconcile_terminal_owners(sessions=[old_session, new_session])
        self.assertEqual(stopped, ["corral-antigravity-0c28bcdb"])
        self.assertNotIn("antigravity:0c28bcdb", hub._terminals)
        self.assertNotIn("antigravity:da9edb2f", hub._terminals)
        ended_channels = {
            ch for ch, ev in events if ev.get("type") == "ended" and ev.get("reason") == "rebound"
        }
        self.assertEqual(
            ended_channels,
            {"term:antigravity:0c28bcdb", "term:antigravity:da9edb2f"},
        )

        # Normal first-time provisional promotion to the current owner must stay alive.
        events.clear()
        stopped.clear()
        fresh_stream = _FakeStream("corral-antigravity-11223344")
        promoted = _session(source="antigravity", sid="aaaa1111")
        promoted["live"] = True
        promoted["keepalive_name"] = "corral-antigravity-11223344"
        hub._announced_migrations.add(("antigravity:11223344", "antigravity:aaaa1111"))
        hub._terminals["antigravity:11223344"] = (fresh_stream, {"viewer-3"})
        hub._reconcile_terminal_owners(sessions=[promoted])
        self.assertEqual(stopped, [])
        self.assertIn("antigravity:11223344", hub._terminals)
        self.assertEqual(events, [])

    def test_blocked_input_cause_detects_antigravity_question_picker_and_wrapped_footer(self) -> None:
        normal = (
            "Question 1/1: Pick one\n"
            "> 1. A\n  2. Write-in...\n"
            "  ↑/↓ Navigate · enter Select · esc Skip\n"
        )
        wrapped = (
            "Question 1/2: Pick one\n"
            "> 1. [ ] A\n  2. Write-in...\n"
            "  ↑/↓ Navigate · ← Back · space Toggle · enter\n"
            "  Submit All · esc Skip\n"
        )
        write_in = (
            "Question 1/1: Pick one\n"
            "  Your answer:\n"
            "  enter Submit · esc Back\n"
        )
        for screen in (normal, wrapped, write_in):
            self.assertEqual(
                remote_sessions._blocked_input_cause(screen),
                remote_sessions.t("remote.err.question_open"),
            )

    def test_answer_question_wakes_state_loop_on_delivery(self) -> None:
        hub = SessionHub(scan_limit=10)
        self.addCleanup(hub.stop)
        session = _session(source="antigravity", sid="ag-q")
        session["keepalive_name"] = "pane-ag"
        hub.store.sessions = {"antigravity": [session]}
        hub._state_wake.clear()
        with mock.patch.object(hub, "prompts", return_value=[{"request_id": "r1"}]), \
                mock.patch.object(remote_sessions.questions, "answer", return_value={"status": "delivered"}):
            res = hub.answer_question("antigravity:ag-q", "r1", [])
        self.assertEqual(res, {"status": "delivered"})
        self.assertTrue(hub._state_wake.is_set())


if __name__ == "__main__":

    unittest.main()
