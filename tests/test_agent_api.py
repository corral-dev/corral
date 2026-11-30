from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from corral import agent_api, titles
from corral.models import ConversationMessage, Handoff, LaunchPlan
from corral.runtime import RuntimeRegistry
from corral.runtime.base import BaseRuntime, LaunchError
from corral.runtime.claude import ClaudeRuntime
from corral.runtime.codex import CodexRuntime


class FakeRuntime(BaseRuntime):
    id = "fake"
    display_name = "Fake"
    executable = "true"  # 系统自带的 no-op 命令，is_available() 恒真，不需要真的装运行时
    history_reading_hint = "测试格式提示"

    def __init__(self, sessions: list[dict], conversations: dict[str, list[ConversationMessage]]):
        self._sessions = sessions
        self._conversations = conversations

    def scan_sessions(self, limit: int, keep_ids: set[str] | None = None) -> list[dict]:
        return self._sessions[:limit]

    def load_conversation(self, session: dict) -> list[ConversationMessage]:
        return self._conversations.get(session["id"], [])

    def build_resume_plan(self, session: dict) -> LaunchPlan:
        return LaunchPlan((self.executable, "resume", str(session["id"])), None)

    def build_continue_plan(self, session: dict, instruction: str) -> LaunchPlan:
        return LaunchPlan((self.executable, "resume", str(session["id"]), instruction), None)

    def build_new_plan(self, handoff: Handoff) -> LaunchPlan:
        return LaunchPlan((self.executable, handoff.render_prompt()), None)

    def build_new_session_plan(self, cwd: str | None) -> LaunchPlan:
        return LaunchPlan((self.executable,), cwd)


class BrokenRuntime(BaseRuntime):
    """scan_sessions 必抛异常的假运行时，供验证 _scan_runtimes 的异常隔离。"""

    id = "broken"
    display_name = "Broken"
    executable = "true"
    history_reading_hint = "测试格式"

    def scan_sessions(self, limit: int, keep_ids: set[str] | None = None) -> list[dict]:
        raise RuntimeError("模拟某条真实会话记录触发的未预料解析异常")

    def load_conversation(self, session: dict) -> list:
        return []

    def build_resume_plan(self, session: dict) -> LaunchPlan:
        return LaunchPlan((self.executable,), None)

    def build_new_plan(self, handoff: Handoff) -> LaunchPlan:
        return LaunchPlan((self.executable,), None)

    def build_new_session_plan(self, cwd: str | None) -> LaunchPlan:
        return LaunchPlan((self.executable,), cwd)


def _session(history_path: str, **overrides) -> dict:
    base = {
        "source": "fake",
        "id": "aaaa1111-0000-0000-0000-000000000000",
        "short_id": "aaaa1111",
        "cwd": "/tmp/weather-app",
        "cwd_display": "/tmp/weather-app",
        "mtime": 1700000000.0,
        "display_time": "2023-11-14 22:13",
        "size_bytes": 100,
        "size_kb": 0.1,
        "native_title": None,
        # 三个候选与 fallback_title 保持一致，避免临时标题解析结果不稳定。
        "fallback_title": "天气 App 开发",
        "status_tag": titles.STATUS_DONE,
        "first_user_msg": "天气 App 开发",
        "last_user_msg": "天气 App 开发",
        "last_agent_msg": "天气 App 开发",
        "path": history_path,
    }
    base.update(overrides)
    return base


class AgentApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.history_path = str(Path(self._tmpdir.name) / "aaaa1111.jsonl")
        Path(self.history_path).write_text("{}\n", encoding="utf-8")

        self.session = _session(self.history_path)
        self.messages = [
            ConversationMessage("user", "帮我做一个天气 App"),
            ConversationMessage("assistant", "好的，先搭个骨架"),
            ConversationMessage("user", "再加个下雨提醒"),
            ConversationMessage("assistant", "已经加好下雨提醒了"),
        ]
        self.runtime = FakeRuntime([self.session], {self.session["id"]: self.messages})
        self.registry = RuntimeRegistry((self.runtime,))

        cache_patcher = mock.patch.object(titles, "load_cache", return_value={})
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

    # ---- session_payload / status mapping ----

    def test_session_payload_maps_status_to_english_enum(self) -> None:
        payload = agent_api.session_payload(self.session, {})
        self.assertEqual(payload["status"], "done")

    def test_session_payload_fields_filter(self) -> None:
        payload = agent_api.session_payload(self.session, {}, fields=["id", "status"])
        self.assertEqual(set(payload), {"id", "status"})

    def test_session_payload_prefers_cached_generated_title_over_fallback(self) -> None:
        cache = {"fake:aaaa1111-0000-0000-0000-000000000000": {
            "fp": f"v{titles.TITLE_CACHE_VERSION}:100", "title": "天气 App 完整实现",
        }}
        payload = agent_api.session_payload(self.session, cache)
        self.assertEqual(payload["title"], "天气 App 完整实现")

    # ---- list ----

    def test_cmd_list_filters_by_status_and_cwd(self) -> None:
        args = argparse_namespace(runtime=None, limit=50, status="done", cwd="weather", fields=None)
        result = agent_api.cmd_list(args, self.registry)
        self.assertEqual(result["data"]["count"], 1)

        args = argparse_namespace(runtime=None, limit=50, status="pending", cwd=None, fields=None)
        result = agent_api.cmd_list(args, self.registry)
        self.assertEqual(result["data"]["count"], 0)

    def test_cmd_list_isolates_exception_from_one_runtime(self) -> None:
        # 单个运行时的扫描异常（如某条真实会话记录触发未预料的解析 bug）不能
        # 拖垮其余运行时的结果，也不能让 list 命令直接报错退出。
        registry = RuntimeRegistry((self.runtime, BrokenRuntime()))
        args = argparse_namespace(runtime=None, limit=50, status=None, cwd=None, fields=None)

        result = agent_api.cmd_list(args, registry)

        self.assertEqual(result["data"]["count"], 1)

    # ---- list: shared scan index (2026-10-25, LidStay poll cost) ----

    def _list_args(self, **extra):
        return argparse_namespace(runtime=None, limit=50, status=None, cwd=None, fields=None, **extra)

    def test_cmd_list_fixture_registry_never_touches_shared_index(self) -> None:
        with mock.patch("corral.scan_index.try_consume") as consume, \
                mock.patch("corral.scan_index.publish") as publish:
            result = agent_api.cmd_list(self._list_args(), self.registry)
        consume.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(result["data"]["scan_source"], "local")
        self.assertEqual(result["data"]["count"], 1)

    def test_cmd_list_reuses_fresh_shared_index_without_scanning(self) -> None:
        shared = {"fake": [dict(self.session)]}
        with mock.patch.object(agent_api, "default_registry", return_value=self.registry), \
                mock.patch("corral.scan_index.try_consume", return_value=shared) as consume, \
                mock.patch("corral.scan_index.published_meta", return_value=(time.time() - 4, 200)), \
                mock.patch.object(agent_api, "_scan_runtimes") as scan:
            result = agent_api.cmd_list(self._list_args(), self.registry)
        consume.assert_called_once_with(50)
        scan.assert_not_called()
        data = result["data"]
        self.assertEqual((data["scan_source"], data["count"], data["failed_runtimes"]), ("shared_index", 1, {}))
        self.assertGreaterEqual(data["index_age_s"], 3)

    def test_cmd_list_fresh_scans_locally_and_publishes(self) -> None:
        with mock.patch.object(agent_api, "default_registry", return_value=self.registry), \
                mock.patch("corral.scan_index.try_consume") as consume, \
                mock.patch("corral.scan_index.publish") as publish:
            result = agent_api.cmd_list(self._list_args(fresh=True), self.registry)
        consume.assert_not_called()
        publish.assert_called_once()
        self.assertEqual(result["data"]["scan_source"], "local")
        self.assertIsNone(result["data"]["index_age_s"])

    def test_cmd_list_does_not_publish_a_scan_with_failures(self) -> None:
        registry = RuntimeRegistry((self.runtime, BrokenRuntime()))
        with mock.patch.object(agent_api, "default_registry", return_value=registry), \
                mock.patch("corral.scan_index.try_consume", return_value=None), \
                mock.patch("corral.scan_index.publish") as publish:
            result = agent_api.cmd_list(self._list_args(), registry)
        publish.assert_not_called()
        self.assertTrue(result["data"]["failed_runtimes"])

    # ---- search ----

    def test_cmd_search_quick_match_on_title(self) -> None:
        args = argparse_namespace(keywords=["天气"], deep=False, runtime=None, limit=50)
        result = agent_api.cmd_search(args, self.registry)
        self.assertEqual(result["data"]["count"], 1)
        self.assertEqual(result["data"]["sessions"][0]["matched_via"], "quick")

    def test_cmd_search_deep_match_falls_back_to_conversation(self) -> None:
        args = argparse_namespace(keywords=["骨架"], deep=False, runtime=None, limit=50)
        result = agent_api.cmd_search(args, self.registry)
        self.assertEqual(result["data"]["count"], 0)

        args = argparse_namespace(keywords=["骨架"], deep=True, runtime=None, limit=50)
        result = agent_api.cmd_search(args, self.registry)
        self.assertEqual(result["data"]["count"], 1)
        session = result["data"]["sessions"][0]
        self.assertEqual(session["matched_via"], "deep")
        self.assertIn("骨架", session["snippet"])

    def test_cmd_search_multiple_keywords_are_and(self) -> None:
        args = argparse_namespace(keywords=["天气", "不存在的词"], deep=False, runtime=None, limit=50)
        result = agent_api.cmd_search(args, self.registry)
        self.assertEqual(result["data"]["count"], 0)

    # ---- show ----

    def test_cmd_show_default_tail_and_full(self) -> None:
        args = argparse_namespace(session="aaaa1111", messages=None, full=False, limit=200)
        result = agent_api.cmd_show(args, self.registry)
        self.assertEqual(result["data"]["message_count_shown"], 4)  # 只有 4 条消息，未超过默认 20

        args = argparse_namespace(session="aaaa1111", messages=2, full=False, limit=200)
        result = agent_api.cmd_show(args, self.registry)
        self.assertEqual(result["data"]["message_count_shown"], 2)
        self.assertEqual(result["data"]["messages"][-1]["text"], "已经加好下雨提醒了")

        args = argparse_namespace(session="aaaa1111", messages=1, full=True, limit=200)
        result = agent_api.cmd_show(args, self.registry)
        self.assertEqual(result["data"]["message_count_shown"], 4)  # --full 忽略 --messages

    def test_cmd_show_messages_expose_readonly_time_fields(self) -> None:
        session = _session(self.history_path, id="bbbb2222-0000-0000-0000-000000000000", short_id="bbbb2222")
        messages = [
            ConversationMessage("user", "有时间戳的消息", 1_700_000_000.0),
            ConversationMessage("assistant", "老格式没有时间戳的消息"),
        ]
        runtime = FakeRuntime([session], {session["id"]: messages})
        registry = RuntimeRegistry((runtime,))

        args = argparse_namespace(session="bbbb2222", messages=None, full=False, limit=200)
        result = agent_api.cmd_show(args, registry)

        first, second = result["data"]["messages"]
        self.assertEqual(first["time"], agent_api.format_message_time(1_700_000_000.0))
        self.assertEqual(first["mtime"], 1_700_000_000.0)
        self.assertIsNone(second["time"])
        self.assertIsNone(second["mtime"])

    def test_cmd_show_fields_overrides_compact_default(self) -> None:
        # oc agents（OpenConductor 控制面）依赖 --fields 显式取回 cwd/pid：
        # --compact 单独使用时默认字段集（DEFAULT_SHOW_FIELDS）不含这两个字段，
        # 曾导致停止/续接判断拿到空 cwd 和空 pid。
        args = argparse_namespace(session="aaaa1111", messages=None, full=False, limit=200,
                                   out=None, compact=True, fields="id,cwd,pid,live")
        result = agent_api.cmd_show(args, self.registry)
        self.assertEqual(set(result["data"]), {"id", "cwd", "pid", "live"})
        self.assertEqual(result["data"]["cwd"], "/tmp/weather-app")

    # ---- export ----

    def _export_registry(self):
        """三条不同时间的会话：便于验证 export 的时间范围过滤与正序排列。"""
        older = _session(self.history_path, id="1111", short_id="1111", mtime=1700001000.0)
        mid = _session(self.history_path, id="2222", short_id="2222", mtime=1700002000.0)
        newer = _session(self.history_path, id="3333", short_id="3333", mtime=1700003000.0)
        runtime = FakeRuntime(
            [newer, older, mid],  # 乱序传入，验证 export 自己按 mtime 正序输出
            {sid: self.messages for sid in ("1111", "2222", "3333")},
        )
        return RuntimeRegistry((runtime,))

    def _export_args(self, **overrides):
        base = dict(since=None, until=None, runtime=None, status=None, cwd=None,
                    limit=200, out=None, compact=False)
        base.update(overrides)
        return argparse_namespace(**base)

    def test_cmd_export_filters_by_time_range_and_sorts_ascending(self) -> None:
        registry = self._export_registry()
        result = agent_api.cmd_export(self._export_args(since="1700001500", until="1700003500"), registry)
        data = result["data"]
        self.assertEqual(data["count"], 2)
        self.assertEqual([s["id"] for s in data["sessions"]], ["2222", "3333"])  # mtime 正序
        self.assertEqual(data["range"]["since"], 1700001500.0)
        self.assertEqual(data["range"]["until"], 1700003500.0)

    def test_cmd_export_includes_full_conversation(self) -> None:
        registry = self._export_registry()
        result = agent_api.cmd_export(self._export_args(), registry)
        self.assertEqual(result["data"]["count"], 3)
        first = result["data"]["sessions"][0]
        self.assertEqual(first["message_count_total"], 4)
        self.assertEqual(first["messages"][0]["text"], "帮我做一个天气 App")

    def test_cmd_export_rejects_inverted_range(self) -> None:
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.cmd_export(self._export_args(since="1700003000", until="1700001000"), self._export_registry())
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_USAGE)

    def test_cmd_export_out_defaults_to_jsonl_and_supports_json_format(self) -> None:
        registry = self._export_registry()
        out_path = str(Path(self._tmpdir.name) / "export.jsonl")
        result = agent_api.cmd_export(self._export_args(out=out_path), registry)
        self.assertEqual(result["data"]["format"], "jsonl")
        self.assertEqual(result["data"]["session_count"], 3)
        self.assertTrue(result["data"]["sessions_omitted"])
        self.assertNotIn("sessions", result["data"])
        with open(out_path, encoding="utf-8") as fp:
            rows = [json.loads(line) for line in fp if line.strip()]
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["id"] for row in rows], ["1111", "2222", "3333"])
        self.assertEqual(rows[0]["messages"][0]["text"], "帮我做一个天气 App")

        json_path = str(Path(self._tmpdir.name) / "export.json")
        json_result = agent_api.cmd_export(
            self._export_args(out=json_path, format="json"),
            registry,
        )
        self.assertEqual(json_result["data"]["format"], "json")
        with open(json_path, encoding="utf-8") as fp:
            envelope = json.load(fp)
        self.assertEqual(envelope["data"]["count"], 3)
        self.assertEqual(len(envelope["data"]["sessions"]), 3)

    def test_parse_time_bound_supports_relative_absolute_and_epoch(self) -> None:
        self.assertEqual(agent_api._parse_time_bound("1700000000", is_until=False), 1700000000.0)
        # 只给日期时 --until 补足到当天 23:59:59，--since 落在当天 0 点
        since = agent_api._parse_time_bound("2026-07-20", is_until=False)
        until = agent_api._parse_time_bound("2026-07-20", is_until=True)
        self.assertAlmostEqual(until - since, 86399, delta=1)
        # 相对时间距今约 24h
        with mock.patch.object(agent_api.time, "time", return_value=1_000_000.0):
            self.assertEqual(agent_api._parse_time_bound("24h", is_until=False), 1_000_000.0 - 86400)

    def test_parse_time_bound_rejects_garbage(self) -> None:
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api._parse_time_bound("not-a-time", is_until=False)
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_USAGE)

    # ---- share ----

    def test_cmd_share_emits_events_and_keeps_show_text_only(self) -> None:
        history = Path(self._tmpdir.name) / "claude.jsonl"
        history.write_text(
            json.dumps({
                "type": "user", "origin": {"kind": "human"},
                "message": {"role": "user", "content": [{"type": "text", "text": "改文件"}]},
            }, ensure_ascii=False)
            + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "thinking", "thinking": "用 Write"},
                    {"type": "text", "text": "开始改"},
                    {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "/tmp/a.py"}},
                ]},
            }, ensure_ascii=False)
            + "\n"
            + json.dumps({
                "type": "user",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "w1", "content": "ok"},
                ]},
            }, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        session = _session(str(history), source="claude", id="share-1", short_id="share-1")
        runtime = FakeRuntime([session], {session["id"]: [
            ConversationMessage("user", "改文件"),
            ConversationMessage("assistant", "开始改"),
        ]})
        runtime.id = "claude"
        runtime.display_name = "Claude Code"
        registry = RuntimeRegistry((runtime,))

        share = agent_api.cmd_share(
            argparse_namespace(session="share-1", limit=200, out=None, compact=False),
            registry,
        )
        data = share["data"]
        self.assertEqual(data["schema"], "sesskit.transcript/v1")
        self.assertEqual([e["type"] for e in data["events"]], [
            "user_message", "thinking", "assistant_message", "tool_call", "tool_result",
        ])
        self.assertEqual(data["counts"]["tool_call"], 1)
        self.assertEqual(data["event_count"], 5)

        shown = agent_api.cmd_show(
            argparse_namespace(session="share-1", messages=None, full=True, limit=200),
            registry,
        )
        roles = [m["role"] for m in shown["data"]["messages"]]
        self.assertEqual(roles, ["user", "assistant"])
        self.assertNotIn("tool_call", json.dumps(shown["data"]["messages"]))

    def test_cmd_share_out_omits_events_from_stdout(self) -> None:
        session = _session(self.history_path, source="fake")
        runtime = FakeRuntime([session], {session["id"]: self.messages})
        registry = RuntimeRegistry((runtime,))
        with mock.patch.object(
            agent_api,
            "load_events",
            return_value=[{"type": "user_message", "seq": 1, "ts": None, "text": "hello"}],
        ):
            out_path = str(Path(self._tmpdir.name) / "share.jsonl")
            result = agent_api.cmd_share(
                argparse_namespace(session=session["short_id"], limit=200, out=out_path, compact=False),
                registry,
            )
            self.assertEqual(result["data"]["format"], "jsonl")
            self.assertTrue(result["data"]["events_omitted"])
            self.assertNotIn("events", result["data"])
            with open(out_path, encoding="utf-8") as fp:
                rows = [json.loads(line) for line in fp if line.strip()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["type"], "session_meta")
            self.assertEqual(rows[0]["schema"], "sesskit.transcript/v1")
            self.assertEqual(rows[1]["type"], "user_message")

            json_path = str(Path(self._tmpdir.name) / "share.json")
            json_result = agent_api.cmd_share(
                argparse_namespace(
                    session=session["short_id"], limit=200, out=json_path, format="json", compact=False,
                ),
                registry,
            )
            self.assertEqual(json_result["data"]["format"], "json")
            with open(json_path, encoding="utf-8") as fp:
                envelope = json.load(fp)
            self.assertEqual(envelope["data"]["schema"], "sesskit.transcript/v1")
            self.assertIn("events", envelope["data"])

    def test_export_share_to_cache_writes_jsonl_by_default_and_supports_json(self) -> None:
        cache = Path(self._tmpdir.name) / "corral-cache"
        cache.mkdir()
        with (
            mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": str(cache)}),
            mock.patch.object(
                agent_api,
                "load_events",
                return_value=[{"type": "user_message", "seq": 1, "ts": None, "text": "hi"}],
            ),
        ):
            path = agent_api.export_share_to_cache(self.session, self.registry)
            json_path = agent_api.export_share_to_cache(self.session, self.registry, format="json")
        self.assertTrue(os.path.commonpath([path, str(cache)]) == str(cache))
        self.assertTrue(path.endswith(".jsonl"))
        with open(path, encoding="utf-8") as fp:
            rows = [json.loads(line) for line in fp if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["type"], "session_meta")
        self.assertEqual(rows[0]["schema"], "sesskit.transcript/v1")
        self.assertEqual(rows[1]["text"], "hi")

        self.assertTrue(json_path.endswith(".json"))
        with open(json_path, encoding="utf-8") as fp:
            envelope = json.load(fp)
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["schema"], "sesskit.transcript/v1")
        self.assertIn("events", envelope["data"])

    def test_export_share_to_cache_same_second_collisions_stay_distinct(self) -> None:
        cache = Path(self._tmpdir.name) / "corral-cache"
        cache.mkdir()
        with (
            mock.patch.dict(os.environ, {"CORRAL_CACHE_DIR": str(cache)}),
            mock.patch("corral.agent_api.time.strftime", return_value="20261125-120000"),
        ):
            p1 = agent_api.export_share_to_cache(self.session, self.registry)
            p2 = agent_api.export_share_to_cache(self.session, self.registry)
            p3 = agent_api.export_share_to_cache(self.session, self.registry)
        self.assertEqual(len({p1, p2, p3}), 3)
        for p in (p1, p2, p3):
            self.assertTrue(os.path.isfile(p))

    def test_describe_includes_share(self) -> None:
        result = agent_api.cmd_describe(argparse_namespace(target="share"), self.registry)
        self.assertEqual(result["data"]["name"], "share")
        self.assertIn("events", result["data"]["fields"])

    # ---- context ----

    def test_cmd_context_returns_handoff_and_resume_command(self) -> None:
        args = argparse_namespace(session="aaaa1111", limit=200)
        result = agent_api.cmd_context(args, self.registry)
        data = result["data"]
        self.assertEqual(data["runtime"], "fake")
        self.assertEqual(data["history_path"], self.history_path)
        self.assertIn("天气 App 开发", data["suggested_prompt"])
        self.assertEqual(data["resume_command"], 'true resume aaaa1111-0000-0000-0000-000000000000')
        self.assertFalse(data["cwd_exists"])  # /tmp/weather-app 在测试机上并不存在

    def test_cmd_context_missing_history_file_raises_api_error(self) -> None:
        missing = _session("/no/such/file.jsonl")
        runtime = FakeRuntime([missing], {})
        registry = RuntimeRegistry((runtime,))
        args = argparse_namespace(session="aaaa1111", limit=200)
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.cmd_context(args, registry)
        self.assertEqual(cm.exception.code, "history_unavailable")

    # ---- plan continue ----

    def test_cmd_plan_continue_returns_structured_safe_argv(self) -> None:
        instruction = '继续完成任务；不要解释 $HOME 或 "引号"'
        args = argparse_namespace(session="fake:aaaa1111", instruction=instruction, limit=200)
        result = agent_api.cmd_plan_continue(args, self.registry)
        data = result["data"]

        self.assertEqual(data["session_ref"], f"fake:{self.session['id']}")
        self.assertEqual(data["runtime"], "fake")
        self.assertEqual(data["cwd"], "/tmp/weather-app")
        self.assertEqual(data["capabilities"]["execution"], "external_only")
        self.assertIsInstance(data["launch"]["argv"], list)
        self.assertEqual(data["launch"]["argv"][-1], instruction)
        self.assertNotIsInstance(data["launch"]["argv"], str)

    def test_cmd_plan_continue_has_no_execution_side_effect(self) -> None:
        args = argparse_namespace(session="aaaa1111", instruction="继续处理", limit=200)
        with mock.patch("os.execvp") as execvp, mock.patch("os.chdir") as chdir:
            result = agent_api.cmd_plan_continue(args, self.registry)
        self.assertTrue(result["ok"])
        execvp.assert_not_called()
        chdir.assert_not_called()

    def test_cmd_plan_continue_rejects_unresumable_session(self) -> None:
        with mock.patch.object(self.runtime, "build_continue_plan", side_effect=LaunchError("运行时不支持")):
            args = argparse_namespace(session="aaaa1111", instruction="继续处理", limit=200)
            with self.assertRaises(agent_api.ApiError) as cm:
                agent_api.cmd_plan_continue(args, self.registry)
        self.assertEqual(cm.exception.code, "not_resumable")
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_ERROR)

    def test_cmd_plan_continue_rejects_blank_instruction(self) -> None:
        args = argparse_namespace(session="aaaa1111", instruction="  ", limit=200)
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.cmd_plan_continue(args, self.registry)
        self.assertEqual(cm.exception.code, "usage_error")

    # ---- resolve_ref ----

    def test_resolve_ref_by_prefix(self) -> None:
        session = agent_api.resolve_ref(self.registry, "aaaa1111", 50)
        self.assertEqual(session["id"], self.session["id"])

    def test_resolve_ref_by_runtime_qualified_id(self) -> None:
        session = agent_api.resolve_ref(self.registry, "fake:aaaa1111", 50)
        self.assertEqual(session["id"], self.session["id"])

    def test_resolve_ref_not_found(self) -> None:
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.resolve_ref(self.registry, "zzzz-not-there", 50)
        self.assertEqual(cm.exception.code, "not_found")
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_NOT_FOUND)

    def test_resolve_ref_ambiguous_prefix(self) -> None:
        twin = _session(self.history_path, id="aaaa2222-0000-0000-0000-000000000000", short_id="aaaa2222")
        runtime = FakeRuntime([self.session, twin], {})
        registry = RuntimeRegistry((runtime,))

        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.resolve_ref(registry, "aaaa", 50)
        self.assertEqual(cm.exception.code, "ambiguous")
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_AMBIGUOUS)
        self.assertTrue(cm.exception.next_commands)

    # ---- describe ----

    def test_describe_lists_all_commands_without_target(self) -> None:
        args = argparse_namespace(target=None)
        with mock.patch("corral.plugins.load_index", return_value={}):
            result = agent_api.cmd_describe(args, self.registry)
        names = {c["name"] for c in result["data"]["commands"]}
        self.assertEqual(names, set(agent_api.COMMAND_NAMES))

    def test_describe_unknown_command_raises_not_found(self) -> None:
        args = argparse_namespace(target="bogus")
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.cmd_describe(args, self.registry)
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_NOT_FOUND)

    def test_describe_plan_continue_uses_commands_spec(self) -> None:
        args = argparse_namespace(target=["plan", "continue"])
        result = agent_api.cmd_describe(args, self.registry)
        self.assertEqual(result["data"]["name"], "plan continue")
        self.assertEqual(
            result["data"]["help"],
            next(spec["help"] for spec in agent_api.COMMANDS if spec["name"] == "plan continue"),
        )
        flags = [arg["flags"] for arg in result["data"]["args"]]
        self.assertIn(["--instruction"], flags)

    def test_commands_spec_and_handlers_are_in_sync(self) -> None:
        self.assertEqual(set(agent_api.COMMAND_NAMES), set(agent_api.HANDLERS))

    def test_diagnose_is_readonly_and_reports_paths(self) -> None:
        args = argparse_namespace()
        result = agent_api.cmd_diagnose(args, self.registry)
        self.assertTrue(result["ok"])
        data = result["data"]
        self.assertIn("cache_dir", data)
        self.assertIn("events_log", data)
        self.assertEqual(data["events_log_previous"], data["events_log"] + ".1")
        self.assertIn("embed_error_log", data)
        self.assertIn("stacks_log", data)
        self.assertIn("last_error", data)
        self.assertEqual(data["runtime_label_style_claude"], "bold #D97757")
        self.assertIsInstance(data["hints"], list)
        self.assertIn("package_file", data)
        self.assertIn("install_channel", data)
        self.assertIn("stale_source_warning", data)
        self.assertIn("version", data)

    def test_diagnose_includes_last_error_from_embed_log(self) -> None:
        from corral import observe

        with tempfile.TemporaryDirectory() as cache:
            events = os.path.join(cache, "events.log")
            embed_err = os.path.join(cache, "embed-error.log")
            with mock.patch.object(observe, "CACHE_DIR", cache), mock.patch.object(
                observe, "EVENTS_LOG", events
            ), mock.patch.object(observe, "EMBED_ERROR_LOG", embed_err):
                observe.reset_for_tests()
                observe.init(debug=False)
                try:
                    raise NameError("name '_project_groups' is not defined")
                except NameError as exc:
                    observe.log_exception("TUI 未捕获异常", exc)
                result = agent_api.cmd_diagnose(argparse_namespace(), self.registry)
        self.assertTrue(result["ok"])
        last = result["data"]["last_error"]
        self.assertIsNotNone(last)
        self.assertEqual(last["where"], "TUI 未捕获异常")
        self.assertEqual(last["exc_type"], "NameError")
        self.assertIn("_project_groups", last["traceback"])

    # ---- dispatch: envelope + exit codes end-to-end ----

    def test_dispatch_ok_envelope_and_exit_code(self) -> None:
        with mock.patch.object(agent_api, "default_registry", return_value=self.registry):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = agent_api.dispatch(["list"])
        self.assertEqual(exit_code, agent_api.EXIT_OK)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])

    def test_dispatch_missing_subcommand_is_usage_error(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as cm:
                agent_api.dispatch([])
        self.assertEqual(cm.exception.code, agent_api.EXIT_USAGE)
        payload = json.loads(stdout.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage_error")

    def test_dispatch_not_found_session_exit_code(self) -> None:
        with mock.patch.object(agent_api, "default_registry", return_value=self.registry):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = agent_api.dispatch(["show", "zzzz-not-there"])
        self.assertEqual(exit_code, agent_api.EXIT_NOT_FOUND)
        payload = json.loads(stdout.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "not_found")

    def test_dispatch_invalid_choice_is_usage_error(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as cm:
                agent_api.dispatch(["list", "--status", "bogus"])
        self.assertEqual(cm.exception.code, agent_api.EXIT_USAGE)

    def test_dispatch_plan_continue_returns_envelope(self) -> None:
        with mock.patch.object(agent_api, "default_registry", return_value=self.registry):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = agent_api.dispatch([
                    "plan", "continue", "fake:aaaa1111", "--instruction", "继续完成天气 App",
                ])
        self.assertEqual(exit_code, agent_api.EXIT_OK)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIsInstance(payload["data"]["launch"]["argv"], list)

    def test_dispatch_unknown_plan_session_returns_not_found(self) -> None:
        with mock.patch.object(agent_api, "default_registry", return_value=self.registry):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = agent_api.dispatch([
                    "plan", "continue", "fake:missing", "--instruction", "继续",
                ])
        self.assertEqual(exit_code, agent_api.EXIT_NOT_FOUND)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["code"], "not_found")


class RuntimeContinuationPlanTests(unittest.TestCase):
    """验证内置运行时都能构造带指令的非交互续接计划。"""

    def test_claude_plan_is_non_interactive_and_keeps_instruction_as_one_arg(self) -> None:
        instruction = '继续处理 $HOME；保留 "原样"'
        plan = ClaudeRuntime().build_continue_plan({"id": "claude-id", "cwd": "/no/such/cwd"}, instruction)
        self.assertEqual(plan.argv[0], "claude")
        self.assertIn("--resume", plan.argv)
        self.assertIn("--print", plan.argv)
        self.assertEqual(plan.argv[-1], instruction)
        self.assertIsNone(plan.cwd)

    def test_codex_plan_is_non_interactive_and_keeps_instruction_as_one_arg(self) -> None:
        instruction = '继续处理 $HOME；保留 "原样"'
        plan = CodexRuntime().build_continue_plan({"id": "codex-id", "cwd": "/no/such/cwd"}, instruction)
        self.assertEqual(plan.argv[:3], ("codex", "exec", "resume"))
        self.assertEqual(plan.argv[-1], instruction)
        self.assertIsNone(plan.cwd)


class SubprocessIntegrationTests(unittest.TestCase):
    """通过真实子进程验证 `python -m corral` 的旧接口回归和非 TTY 自动降级；较慢，单独分组。"""

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as home:
            environment = dict(os.environ, HOME=home, CORRAL_CACHE="0", CORRAL_ISOLATE_MANAGED_HOSTS="1")
            for name, relative in {
                "CLAUDE_CONFIG_DIR": ".claude", "CODEX_HOME": ".codex",
                "PI_CODING_AGENT_DIR": ".pi/agent", "XDG_DATA_HOME": ".local/share",
                "XDG_CONFIG_HOME": ".config", "XDG_CACHE_HOME": ".cache",
            }.items():
                environment[name] = str(Path(home) / relative)
            return subprocess.run(
                [sys.executable, "-m", "corral", *args],
                cwd=str(Path(__file__).resolve().parent.parent),
                env=environment, capture_output=True, text=True, timeout=30,
            )

    def test_legacy_json_flag_still_produces_flat_array(self) -> None:
        proc = self._run(["--json", "--limit", "1"])
        self.assertEqual(proc.returncode, 0)
        data = json.loads(proc.stdout)
        self.assertIsInstance(data, list)

    def test_no_subcommand_without_tty_falls_back_to_json(self) -> None:
        # capture_output=True 使子进程的 stdin/stdout 都不是真实终端，应自动退化为 JSON 而不是崩溃。
        proc = self._run(["--limit", "1"])
        self.assertEqual(proc.returncode, 0)
        data = json.loads(proc.stdout)
        self.assertIsInstance(data, list)

    def test_agent_subcommand_reports_usage_error_exit_code(self) -> None:
        proc = self._run(["show"])
        self.assertEqual(proc.returncode, agent_api.EXIT_USAGE)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage_error")


class AgentFriendlyContractTests(unittest.TestCase):
    """agent-friendly-cli 契约回归：只加不断言旧字段消失，覆盖面/错误自愈/写守卫。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.history_path = str(Path(self._tmpdir.name) / "aaaa1111.jsonl")
        Path(self.history_path).write_text("{}\n", encoding="utf-8")
        self.session = _session(self.history_path)
        self.runtime = FakeRuntime([self.session], {})
        self.registry = RuntimeRegistry((self.runtime,))
        cache_patcher = mock.patch.object(titles, "load_cache", return_value={})
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

    def _list_args(self, **overrides):
        base = dict(runtime=None, limit=50, top=None, status=None, cwd=None,
                    fields=None, compact=False)
        base.update(overrides)
        return argparse_namespace(**base)

    def test_list_reports_coverage_counts(self) -> None:
        result = agent_api.cmd_list(self._list_args(), self.registry)
        data = result["data"]
        self.assertEqual(data["scanned"], 1)
        self.assertEqual(data["matched"], 1)
        self.assertEqual(data["returned"], 1)
        self.assertEqual(data["count"], 1)  # 旧字段保留
        self.assertFalse(data["potentially_limited"])
        self.assertEqual(data["failed_runtimes"], {})

    def test_list_matched_vs_returned_under_top(self) -> None:
        twin = _session(self.history_path, id="bbbb2222-0000-0000-0000-000000000000",
                        short_id="bbbb2222")
        registry = RuntimeRegistry((FakeRuntime([self.session, twin], {}),))
        result = agent_api.cmd_list(self._list_args(top=1), registry)
        data = result["data"]
        self.assertEqual(data["matched"], 2)
        self.assertEqual(data["returned"], 1)

    def test_list_surfaces_failed_runtime_instead_of_zero_hit(self) -> None:
        registry = RuntimeRegistry((self.runtime, BrokenRuntime()))
        result = agent_api.cmd_list(self._list_args(), registry)
        data = result["data"]
        self.assertEqual(data["count"], 1)
        self.assertIn("broken", data["failed_runtimes"])
        self.assertTrue(data["potentially_limited"])

    def test_list_flags_truncation_at_scan_limit(self) -> None:
        result = agent_api.cmd_list(self._list_args(limit=1), self.registry)
        self.assertIn("fake", result["data"]["truncated_runtimes"])
        self.assertTrue(result["data"]["potentially_limited"])

    def test_search_zero_hits_stays_readable(self) -> None:
        args = argparse_namespace(keywords=["__no_such_topic__"], deep=False,
                                  runtime=None, limit=50, top=None, fields=None,
                                  compact=False)
        result = agent_api.cmd_search(args, self.registry)
        data = result["data"]
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["matched"], 0)
        self.assertGreater(data["scanned"], 0)  # 读过、可断言“范围内干净”
        self.assertFalse(data["potentially_limited"])

    def test_unknown_fields_are_usage_error_with_valid_values(self) -> None:
        args = self._list_args(fields="id,no_such_field")
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.cmd_list(args, self.registry)
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_USAGE)
        self.assertIn("no_such_field", cm.exception.message)
        self.assertIn("id", cm.exception.message)  # 错误里直接给可用值
        self.assertTrue(cm.exception.next_commands)

    def test_out_rejects_nul_and_directory(self) -> None:
        args = argparse_namespace(session="aaaa1111", messages=None, full=True,
                                  limit=200, out="a\x00b", compact=False, fields=None)
        with self.assertRaises(agent_api.ApiError) as cm:
            agent_api.cmd_show(args, self.registry)
        self.assertEqual(cm.exception.exit_code, agent_api.EXIT_USAGE)
        args = argparse_namespace(session="aaaa1111", messages=None, full=True,
                                  limit=200, out=self._tmpdir.name, compact=False,
                                  fields=None)
        with self.assertRaises(agent_api.ApiError) as cm2:
            agent_api.cmd_show(args, self.registry)
        self.assertEqual(cm2.exception.exit_code, agent_api.EXIT_USAGE)

    def test_dispatch_scan_crash_is_envelope_not_traceback(self) -> None:
        registry = RuntimeRegistry((BrokenRuntime(),))
        with mock.patch.object(agent_api, "default_registry", return_value=registry):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = agent_api.dispatch(["show", "broken:xxx"])
        self.assertEqual(exit_code, agent_api.EXIT_ERROR)
        payload = json.loads(stdout.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "internal_error")

    def test_describe_carries_risk_and_arg_types(self) -> None:
        result = agent_api.cmd_describe(argparse_namespace(target=None), self.registry)
        by_name = {c["name"]: c for c in result["data"]["commands"]}
        self.assertEqual(by_name["list"]["risk"], "read")
        full = agent_api.cmd_describe(argparse_namespace(target="list"), self.registry)
        limit_arg = next(a for a in full["data"]["args"] if "--limit" in a["flags"])
        self.assertEqual(limit_arg["type"], "int")

    def test_bin_returns_usable_identity(self) -> None:
        self.assertTrue(agent_api._bin())

    def test_list_since_until_and_out(self) -> None:
        now = time.time()
        s_old = {
            "source": "fake", "id": "old00001", "short_id": "old00001",
            "title": "Old session", "cwd": "/tmp/a", "cwd_display": "/tmp/a",
            "mtime": now - 10 * 86400, "time": "old", "status_tag": "✅ 完成",
        }
        s_new = {
            "source": "fake", "id": "new00002", "short_id": "new00002",
            "title": "Recent session", "cwd": "/tmp/b", "cwd_display": "/tmp/b",
            "mtime": now - 3600, "time": "1h ago", "status_tag": "✅ 完成",
        }
        reg = RuntimeRegistry((FakeRuntime([s_new, s_old], {}),))
        out_path = os.path.join(self._tmpdir.name, "list.json")
        res = agent_api.cmd_list(
            self._list_args(since="2d", until=None, out=out_path),
            reg,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["data"]["sessions_omitted"])
        self.assertEqual(res["data"]["count"], 1)
        written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertEqual([s["id"] for s in written["data"]["sessions"]], ["new00002"])

    def test_list_and_search_tsv_format(self) -> None:
        now = time.time()
        s1 = {
            "source": "fake", "id": "aaaa1111-full", "short_id": "aaaa1111",
            "fallback_title": "Alpha task", "cwd": "/tmp/proj", "cwd_display": "~/proj",
            "mtime": now - 120, "status_tag": "✅已完成",
        }
        s2 = {
            "source": "fake", "id": "bbbb2222-full", "short_id": "bbbb2222",
            "fallback_title": "Beta task", "cwd": "/tmp/proj", "cwd_display": "~/proj",
            "mtime": now - 7200, "status_tag": "✅已完成",
        }
        reg = RuntimeRegistry((FakeRuntime([s1, s2], {}),))
        with (
            mock.patch.object(agent_api, "default_registry", return_value=reg),
            mock.patch("corral.scan_index.try_consume", return_value=None),
            mock.patch("corral.scan_index.publish"),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = agent_api.dispatch(["list", "--since", "1h", "--format", "tsv"])
            self.assertEqual(rc, agent_api.EXIT_OK)
            lines = buf.getvalue().strip().splitlines()
            self.assertEqual(lines[0], "ref\ttime\tstatus\tattention\tcwd\ttitle")
            self.assertTrue(lines[1].startswith("fake:aaaa1111-full\t"))
            self.assertIn("\tdone\t", lines[1])
            self.assertTrue(lines[1].endswith("\t~/proj\tAlpha task"))
            self.assertTrue(lines[-1].startswith("# returned=1 matched=1 "))

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = agent_api.dispatch(["search", "alpha", "beta", "--any", "--format", "tsv"])
            self.assertEqual(rc2, agent_api.EXIT_OK)
            lines2 = buf2.getvalue().strip().splitlines()
            self.assertEqual(lines2[0], "ref\ttime\tstatus\tattention\tcwd\ttitle\tscore\tmatched_via")
            self.assertEqual(len(lines2), 4)  # header + 2 rows + footer

    def test_search_any_and_since_filters_before_deep(self) -> None:
        now = time.time()
        s_old = {
            "source": "fake", "id": "old1", "short_id": "old1",
            "title": "Unrelated", "cwd": "/tmp", "mtime": now - 10 * 86400, "status_tag": "✅ 完成",
        }
        s_new = {
            "source": "fake", "id": "new1", "short_id": "new1",
            "title": "Unrelated", "cwd": "/tmp", "mtime": now - 600, "status_tag": "✅ 完成",
        }
        conv = {
            "old1": [ConversationMessage("user", "needle_one")],
            "new1": [ConversationMessage("user", "needle_two")],
        }
        reg = RuntimeRegistry((FakeRuntime([s_new, s_old], conv),))
        args = argparse_namespace(
            keywords=["needle_one", "needle_two"], any=True, since="1d", until=None,
            deep=True, runtime=None, limit=50, top=None, fields=None, compact=False,
        )
        res = agent_api.cmd_search(args, reg)
        self.assertEqual(res["data"]["match_mode"], "any")
        self.assertEqual([s["id"] for s in res["data"]["sessions"]], ["new1"])

    def test_show_last_alias(self) -> None:
        parser = agent_api.build_parser()
        parsed = parser.parse_args(["show", "aaaa1111", "--last", "5"])
        self.assertEqual(parsed.messages, 5)

    def test_share_events_grep_tail_filters(self) -> None:
        sample_events = [
            {"type": "user_message", "text": "hello"},
            {"type": "tool_call", "name": "run_command", "input": {"cmd": "corral list"}},
            {"type": "tool_result", "status": "ok", "output": "corral ok"},
            {"type": "tool_call", "name": "read_file", "input": {"path": "README.md"}},
            {"type": "tool_call", "name": "run_command", "input": {"cmd": "corral search foo"}},
        ]
        with mock.patch.object(agent_api, "load_events", return_value=sample_events):
            args = argparse_namespace(
                session="aaaa1111", out=None, compact=False, limit=200,
                events="tool_call,tool_result", grep="corral", tail=2,
            )
            res = agent_api.cmd_share(args, self.registry)
            data = res["data"]
            self.assertEqual(data["event_count_total"], 5)
            self.assertEqual(data["event_count"], 2)
            self.assertEqual([e["type"] for e in data["events"]], ["tool_result", "tool_call"])

            bad_args = argparse_namespace(
                session="aaaa1111", out=None, compact=False, limit=200,
                events="bogus_type", grep=None, tail=None,
            )
            with self.assertRaises(agent_api.ApiError) as cm:
                agent_api.cmd_share(bad_args, self.registry)
            self.assertEqual(cm.exception.exit_code, agent_api.EXIT_USAGE)

    def test_export_and_share_dispatch_cli_format_flags(self) -> None:
        older = _session(self.history_path, id="1111", short_id="1111", mtime=1700001000.0)
        mid = _session(self.history_path, id="2222", short_id="2222", mtime=1700002000.0)
        newer = _session(self.history_path, id="3333", short_id="3333", mtime=1700003000.0)
        msgs = [ConversationMessage("user", "hi"), ConversationMessage("assistant", "ok")]
        registry = RuntimeRegistry((
            FakeRuntime([newer, older, mid], {sid: msgs for sid in ("1111", "2222", "3333")}),
        ))
        sample_events = [
            {"type": "user_message", "seq": 1, "ts": None, "text": "hello"},
            {"type": "assistant_message", "seq": 2, "ts": None, "text": "world"},
        ]
        with (
            mock.patch.object(agent_api, "default_registry", return_value=registry),
            mock.patch.object(agent_api, "load_events", return_value=sample_events),
        ):
            # export --format jsonl streams one session JSON object per line to stdout
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = agent_api.dispatch(["export", "--format", "jsonl"])
            self.assertEqual(rc, agent_api.EXIT_OK)
            export_rows = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
            self.assertEqual([r["id"] for r in export_rows], ["1111", "2222", "3333"])

            # share --format jsonl streams session_meta + event lines to stdout
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = agent_api.dispatch(["share", "2222", "--format", "jsonl"])
            self.assertEqual(rc2, agent_api.EXIT_OK)
            share_rows = [json.loads(line) for line in buf2.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(share_rows), 3)
            self.assertEqual(share_rows[0]["type"], "session_meta")
            self.assertEqual(share_rows[0]["id"], "2222")
            self.assertEqual([r["type"] for r in share_rows[1:]], ["user_message", "assistant_message"])

            # export --out without --format writes JSONL by default and prints summary envelope
            out_jsonl = str(Path(self._tmpdir.name) / "cli-export.jsonl")
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = agent_api.dispatch(["export", "--out", out_jsonl])
            self.assertEqual(rc3, agent_api.EXIT_OK)
            summary = json.loads(buf3.getvalue())
            self.assertEqual(summary["data"]["format"], "jsonl")
            with open(out_jsonl, encoding="utf-8") as fp:
                file_rows = [json.loads(line) for line in fp if line.strip()]
            self.assertEqual(len(file_rows), 3)

            # share --out --format json keeps JSON envelope output
            out_json = str(Path(self._tmpdir.name) / "cli-share.json")
            buf4 = io.StringIO()
            with contextlib.redirect_stdout(buf4):
                rc4 = agent_api.dispatch(["share", "2222", "--out", out_json, "--format", "json"])
            self.assertEqual(rc4, agent_api.EXIT_OK)
            summary4 = json.loads(buf4.getvalue())
            self.assertEqual(summary4["data"]["format"], "json")
            with open(out_json, encoding="utf-8") as fp:
                env = json.load(fp)
            self.assertTrue(env["ok"])
            self.assertEqual(len(env["data"]["events"]), 2)

    def test_low_friction_flags_ref_share_truncation_and_error_hints(self) -> None:
        sample_events = [
            {"type": "user_message", "seq": 1, "text": "hello " * 50},
            {"type": "tool_call", "seq": 2, "name": "run_command", "input": {"cmd": "x" * 200}},
            {"type": "tool_result", "seq": 3, "name": "run_command", "status": "ok", "output": "y" * 200},
        ]
        with (
            mock.patch.object(agent_api, "default_registry", return_value=self.registry),
            mock.patch.object(agent_api, "load_events", return_value=sample_events),
            mock.patch("corral.scan_index.try_consume", return_value=None),
            mock.patch("corral.scan_index.publish"),
        ):
            # --json and -n on list, plus ref field in JSON
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = agent_api.dispatch(["list", "-n", "1", "--json", "--compact"])
            self.assertEqual(rc, agent_api.EXIT_OK)
            list_data = json.loads(buf.getvalue())["data"]
            self.assertEqual(list_data["sessions"][0]["ref"], "fake:aaaa1111-0000-0000-0000-000000000000")

            # share --max-chars and --format tsv
            buf_s = io.StringIO()
            with contextlib.redirect_stdout(buf_s):
                rc_s = agent_api.dispatch(["share", "aaaa1111", "-n", "2", "--max-chars", "20", "--format", "tsv"])
            self.assertEqual(rc_s, agent_api.EXIT_OK)
            tsv_lines = buf_s.getvalue().strip().splitlines()
            self.assertEqual(tsv_lines[0], "seq\ttype\tname\tstatus\tsummary")
            self.assertTrue(tsv_lines[-1].startswith("# returned=2 total=3 ref=fake:aaaa1111"))

            # share --max-chars JSON keeps events truncated cleanly
            buf_j = io.StringIO()
            with contextlib.redirect_stdout(buf_j):
                rc_j = agent_api.dispatch(["share", "aaaa1111", "--max-chars", "25", "--json"])
            self.assertEqual(rc_j, agent_api.EXIT_OK)
            ev_out = json.loads(buf_j.getvalue())["data"]["events"]
            self.assertLessEqual(len(ev_out[0]["text"]), 26)
            self.assertTrue(ev_out[2]["output"].endswith("…"))

            # search zero hits provides next_commands
            buf_z = io.StringIO()
            with contextlib.redirect_stdout(buf_z):
                rc_z = agent_api.dispatch(["search", "missing_kw1", "missing_kw2", "--json"])
            self.assertEqual(rc_z, agent_api.EXIT_OK)
            z_data = json.loads(buf_z.getvalue())["data"]
            self.assertTrue(any("--any" in c for c in z_data.get("next_commands", [])))
            self.assertTrue(any("--deep" in c for c in z_data.get("next_commands", [])))

            # search -prefixed keyword error gives concrete `--` hint
            buf_err = io.StringIO()
            with contextlib.redirect_stdout(buf_err):
                with self.assertRaises(SystemExit) as cm:
                    agent_api.dispatch(["search", "--ak-id"])
            self.assertEqual(cm.exception.code, agent_api.EXIT_USAGE)
            err_payload = json.loads(buf_err.getvalue())["error"]
            self.assertIn("--", err_payload["hint"])
            self.assertTrue(any("search --deep -- --ak-id" in c for c in err_payload["next_commands"]))


def argparse_namespace(**kwargs):
    return _Namespace(**kwargs)


class _Namespace:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


if __name__ == "__main__":
    unittest.main()
