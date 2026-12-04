"""Tests for per-runtime model & reasoning effort discovery, caching, and switching."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from corral.models import LaunchPlan
from corral.remote import model_switch
from corral.remote.sessions import ActionError, SessionHub
from corral.runtime.pi import PiRuntime


class ModelSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._env_patch = patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.tmp_path / "cache")})
        self._env_patch.start()
        model_switch.clear_catalog_cache()
        with model_switch._override_lock:
            model_switch._switch_overrides.clear()

    def tearDown(self) -> None:
        model_switch.clear_catalog_cache()
        with model_switch._override_lock:
            model_switch._switch_overrides.clear()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_validate_switch_value_accepts_safe_and_rejects_flags(self) -> None:
        self.assertEqual(
            model_switch.validate_switch_value("claude-opus-4-6", field="model"),
            "claude-opus-4-6",
        )
        self.assertEqual(
            model_switch.validate_switch_value("subswap-codex/gpt-6.1-terra", field="model"),
            "subswap-codex/gpt-6.1-terra",
        )
        self.assertIsNone(model_switch.validate_switch_value("", field="model"))
        self.assertIsNone(model_switch.validate_switch_value(None, field="effort"))
        with self.assertRaises(ValueError):
            model_switch.validate_switch_value("--malicious", field="model")
        with self.assertRaises(ValueError):
            model_switch.validate_switch_value("foo; rm -rf /", field="model")

    def test_antigravity_groups_variants_normalizes_selection_and_resolves_slug(self) -> None:
        sample = "\n".join([
            "gemini-4-neon-high\tGemini 4 Neon (High)",
            "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)",
            "gemini-4-neon-medium\tGemini 4 Neon (Medium)",
            "gemini-4-neon-low\tGemini 4 Neon (Low)",
            "claude-opus-5-5-low\tClaude Opus 5.5 (Low)",
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
        ])
        fake_proc = subprocess.CompletedProcess(["agy", "models"], 0, stdout=sample, stderr="")
        with (
            patch("shutil.which", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", return_value=fake_proc),
        ):
            info = model_switch.discover_runtime_models(
                "antigravity",
                current_model="Gemini 4 Neon (Medium)",
            )

        self.assertIs(info["can_switch_model"], True)
        self.assertIs(info["can_switch_effort"], True)
        self.assertEqual(info["current_model"], "gemini-4-neon")
        self.assertEqual(info["current_effort"], "medium")
        self.assertEqual(
            [m["id"] for m in info["models"]],
            [
                "gemini-4-neon",
                "claude-opus-5-5",
                "gemini-pro-orchestrator-neon",
            ],
        )
        self.assertEqual(info["efforts"], ["low", "medium", "high", "xhigh"])
        # Wire payload never leaks internal variant_ids.
        self.assertTrue(all("variant_ids" not in m for m in info["models"]))

        # Switching effort on current base model resolves exact variant slug.
        self.assertEqual(
            model_switch.build_resume_extra_argv(
                "antigravity",
                model="gemini-4-neon",
                effort="xhigh",
            ),
            ("--model", "gemini-4-neon-xhigh"),
        )

        # Switching to a model that does not support `xhigh` clamps to its available variant.
        self.assertEqual(
            model_switch.build_resume_extra_argv(
                "antigravity",
                model="claude-opus-5-5",
                effort="xhigh",
            ),
            ("--model", "claude-opus-5-5-high"),
        )

        # Standalone orchestrator has no effort options.
        orch_info = model_switch.discover_runtime_models(
            "antigravity",
            current_model="Orchestrator (Neon)",
        )
        self.assertEqual(orch_info["current_model"], "gemini-pro-orchestrator-neon")
        self.assertIs(orch_info["can_switch_effort"], False)
        self.assertEqual(orch_info["efforts"], [])

    def test_empty_probe_is_never_cached_and_never_exposes_one_item_menu(self) -> None:
        failed = subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr="timeout")
        with (
            patch("shutil.which", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", return_value=failed),
        ):
            info = model_switch.discover_runtime_models(
                "antigravity",
                current_model="Gemini 4 Neon (Medium)",
            )
        self.assertIs(info["can_switch_model"], False)
        self.assertEqual(info["models"], [])
        self.assertNotIn("antigravity", model_switch._catalog_cache)

    def test_disk_cache_persists_and_serves_warm_catalog(self) -> None:
        sample = "gemini-4-neon-medium\tGemini 4 Neon (Medium)\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
        ok = subprocess.CompletedProcess(["agy", "models"], 0, stdout=sample, stderr="")
        with (
            patch("shutil.which", return_value="/usr/local/bin/agy"),
            patch("subprocess.run", return_value=ok) as run_mock,
        ):
            first = model_switch.discover_runtime_models("antigravity")
            self.assertEqual(len(first["models"]), 2)
            self.assertEqual(run_mock.call_count, 1)

        # Simulate cold daemon restart: clear in-memory cache and ensure disk cache serves immediately.
        model_switch.clear_catalog_cache()
        with patch("subprocess.run") as run_mock2:
            second = model_switch.discover_runtime_models("antigravity")
            self.assertEqual(len(second["models"]), 2)
            self.assertEqual(run_mock2.call_count, 0)

    def test_codex_discovery_and_resume_flag_ordering(self) -> None:
        codex_dir = self.tmp_path / ".codex"
        codex_dir.mkdir()
        (codex_dir / "models_cache.json").write_text(
            json.dumps({
                "models": [
                    {
                        "slug": "gpt-6.2-sol",
                        "display_name": "GPT-6.2 Sol",
                        "visibility": "list",
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}],
                    },
                    {
                        "slug": "gpt-6.1-terra",
                        "display_name": "GPT-6.1 Terra",
                        "visibility": "list",
                        "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                    },
                    {
                        "slug": "hidden-internal",
                        "display_name": "Hidden",
                        "visibility": "hide",
                    },
                ]
            }),
            encoding="utf-8",
        )
        with patch.object(Path, "home", return_value=self.tmp_path):
            info = model_switch.discover_runtime_models("codex", current_model="gpt-6.2-sol")

        self.assertIs(info["can_switch_model"], True)
        self.assertIs(info["can_switch_effort"], True)
        self.assertEqual([m["id"] for m in info["models"]], ["gpt-6.2-sol", "gpt-6.1-terra"])
        self.assertEqual(info["efforts"], ["low", "high", "xhigh"])

        extra = model_switch.build_resume_extra_argv("codex", model="gpt-6.2-sol", effort="xhigh")
        self.assertEqual(extra, ("-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="xhigh"'))

        plan_argv = ("codex", "resume", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox", "sess-123")
        applied = model_switch.apply_switch_argv("codex", plan_argv, extra)
        self.assertEqual(
            applied,
            (
                "codex",
                "resume",
                "--no-daemon",
                "--dangerously-bypass-approvals-and-sandbox",
                "-m",
                "gpt-6.2-sol",
                "-c",
                'model_reasoning_effort="xhigh"',
                "sess-123",
            ),
        )

    def test_pi_discovery_normalization_and_restart_flags(self) -> None:
        sample = "\n".join([
            "provider       model          context  max-out  thinking  images",
            "subswap-codex  gpt-6.1-terra  500K     128K     yes       yes",
            "llm-gateway    fast-no-think  128K     16K      no        no",
        ])
        ok = subprocess.CompletedProcess(["pi", "--list-models"], 0, stdout=sample, stderr="")
        with (
            patch("shutil.which", return_value="/usr/local/bin/pi"),
            patch("subprocess.run", return_value=ok),
            patch("corral.remote.model_switch._pi_native_efforts", return_value={
                "subswap-codex/gpt-6.1-terra": ["low", "medium", "high"],
                "llm-gateway/fast-no-think": ["off"],
            }),
        ):
            info = model_switch.discover_runtime_models("pi", current_model="gpt-6.1-terra")
        self.assertIs(info["can_switch_model"], True)
        self.assertIs(info["can_switch_effort"], True)
        self.assertEqual(info["efforts"], ["low", "medium", "high"])
        self.assertEqual(info["current_model"], "subswap-codex/gpt-6.1-terra")
        self.assertEqual(
            model_switch.build_live_slash_commands("pi", model="subswap-codex/gpt-6.1-terra", effort="high"),
            ["/model subswap-codex/gpt-6.1-terra", "/thinking high"],
        )
        self.assertEqual(
            model_switch.build_resume_extra_argv("pi", model="gpt-6.1-terra", effort="high"),
            ("--model", "subswap-codex/gpt-6.1-terra", "--thinking", "high"),
        )

    def test_pi_rpc_reads_per_model_levels_without_host_identity(self) -> None:
        fake_pi = self.tmp_path / "fake-pi"
        fake_pi.write_text(f"#!{sys.executable}\n" + '''
import json, os, sys
current = ""
for line in sys.stdin:
    cmd = json.loads(line)
    kind = cmd["type"]
    result = {"id": cmd["id"], "type": "response", "command": kind, "success": True}
    if os.environ.get("CORRAL_SESSION_ID"):
        result["success"] = False
    elif kind == "get_available_models":
        result["data"] = {"models": [
            {"provider": "one", "id": "same", "reasoning": True},
            {"provider": "two", "id": "same", "reasoning": True},
        ]}
    elif kind == "set_model":
        current = cmd["provider"]
    elif kind == "get_available_thinking_levels":
        result["data"] = {"levels": ["low", "high"] if current == "one" else ["off", "medium"]}
    print(json.dumps(result), flush=True)
''', encoding="utf-8")
        fake_pi.chmod(0o755)
        with patch.dict(os.environ, {"CORRAL_SESSION_ID": "fixture-hosted-id"}):
            levels = model_switch._pi_native_efforts(str(fake_pi))
        self.assertEqual(levels, {"one/same": ["low", "high"], "two/same": ["off", "medium"]})

    def test_pi_legacy_disk_catalog_with_invented_levels_is_not_reused(self) -> None:
        cache = self.tmp_path / "cache" / "corral" / "model_catalog.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"pi": {"updated_at": 99999999999, "models": [
            {"id": "a/old", "label": "old", "efforts": ["off", "max"]},
            {"id": "a/other", "label": "other", "efforts": ["off", "max"]},
        ]}}), encoding="utf-8")
        with patch.object(model_switch._PiModelAdapter, "discover", return_value=[]) as discover:
            info = model_switch.discover_runtime_models("pi", current_model="a/old")
        self.assertFalse(info["can_switch_effort"])
        discover.assert_called_once()

    def test_pi_failed_level_probe_does_not_fabricate_efforts(self) -> None:
        sample = (
            "provider model context max-out thinking images\n"
            "openai model-a 128K 16K yes yes\n"
            "openai model-b 128K 16K yes yes\n"
        )
        ok = subprocess.CompletedProcess(["pi", "--list-models"], 0, stdout=sample, stderr="")
        with (
            patch("shutil.which", return_value="/usr/local/bin/pi"),
            patch("subprocess.run", return_value=ok),
            patch("corral.remote.model_switch._pi_native_efforts", return_value=None),
        ):
            info = model_switch.discover_runtime_models("pi", current_model="openai/model-a")
        self.assertTrue(info["can_switch_model"])
        self.assertFalse(info["can_switch_effort"])
        self.assertTrue(all(not item["efforts"] for item in info["models"]))
        self.assertNotIn("pi", model_switch._catalog_cache)

    def test_opencode_is_honestly_read_only(self) -> None:
        info = model_switch.discover_runtime_models("opencode", current_model="opencode-go/deepseek-v4.1-flash")
        self.assertIs(info["can_switch_model"], False)
        self.assertIs(info["can_switch_effort"], False)
        self.assertEqual(info["models"], [])
        self.assertEqual(
            model_switch.build_resume_extra_argv("opencode", model="opencode-go/glm-5.3", effort=None),
            (),
        )

    def test_claude_catalog_uses_session_only_picker_without_direct_setters(self) -> None:
        info = model_switch.discover_runtime_models("claude", current_model="claude-opus-5-5")
        self.assertTrue(info["can_switch_model"])
        self.assertTrue(info["can_switch_effort"])
        self.assertIsNone(
            model_switch.build_live_slash_commands("claude", model="claude-sonnet-5-5", effort="high"),
        )

    def test_set_session_model_rejects_while_working(self) -> None:
        session = {
            "source": "codex",
            "id": "s-2",
            "path": str(self.tmp_path / "s2.jsonl"),
            "cwd": str(self.tmp_path),
            "keepalive_name": "corral-codex-s-2",
            "attention_kind": "working",
        }
        hub = SessionHub()
        with patch.object(hub, "require_session", return_value=session):
            with self.assertRaises(ActionError) as exc_info:
                hub.set_session_model("codex:s-2", model="gpt-6.2-sol")
        self.assertEqual(exc_info.exception.code, "unavailable")


class PiLiveSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "session.jsonl"
        self.path.write_text(
            json.dumps({"type": "model_change", "id": "m0", "parentId": None,
                        "provider": "one", "modelId": "shared"}) + "\n"
            + json.dumps({"type": "thinking_level_change", "id": "e0", "parentId": "m0",
                          "thinkingLevel": "medium"}) + "\n",
            encoding="utf-8",
        )
        self.session = {
            "source": "pi", "id": "session", "path": str(self.path), "cwd": self.tmp.name,
            "keepalive_name": "pane", "attention_kind": "idle",
        }
        self.runtime = PiRuntime()
        self.hub = SessionHub.__new__(SessionHub)
        self.hub._lock = threading.RLock()
        self.hub._restart_locks = {}
        self.hub.require_session = mock.Mock(return_value=self.session)
        self.hub._runtime_of = mock.Mock(return_value=self.runtime)
        self.hub.store = mock.Mock()
        self.hub.store.find_session.return_value = self.session
        self.catalog = [
            {"id": "one/shared", "label": "shared", "efforts": ["medium", "high"]},
            {"id": "two/shared", "label": "shared", "efforts": ["medium", "high"]},
        ]
        self.editor = ""
        self.sent: list[str] = []
        self.apply = True
        self.status = "alive"

    def _capture(self, *_args) -> str:
        rule = "─" * 80
        return f"{rule}\n{self.editor}\n{rule}\n"

    def _paste(self, _pane: str, text: str):
        self.editor = text
        self.sent.append(text)
        return mock.Mock(ok=True, uncertain=False)

    def _enter(self, _pane: str, *_keys: str):
        command = self.editor
        self.editor = ""
        if self.apply:
            if command.startswith("/model "):
                provider, model = command.removeprefix("/model ").split("/", 1)
                row = {"type": "model_change", "provider": provider, "modelId": model}
            else:
                row = {"type": "thinking_level_change", "thinkingLevel": command.removeprefix("/thinking ")}
            previous = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
            row["id"] = f"new{len(self.sent)}"
            row["parentId"] = previous.get("id")
            with self.path.open("a", encoding="utf-8") as out:
                out.write(json.dumps(row) + "\n")
        return mock.Mock(ok=True, uncertain=False)

    def _patches(self, stack: contextlib.ExitStack):
        stack.enter_context(patch("corral.remote.model_switch._get_catalog", return_value=self.catalog))
        stack.enter_context(patch("corral.remote.sessions.embed.pane_liveness", side_effect=lambda _n: self.status))
        stack.enter_context(patch("corral.remote.sessions.embed.capture", side_effect=self._capture))
        stack.enter_context(patch(
            "corral.remote.sessions.embed.input_transaction", return_value=contextlib.nullcontext(),
        ))
        stack.enter_context(patch("corral.remote.sessions.embed.paste_detailed", side_effect=self._paste))
        stack.enter_context(patch("corral.remote.sessions.embed.send_key_detailed", side_effect=self._enter))
        stack.enter_context(patch("corral.remote.sessions._PI_SWITCH_TIMEOUT", 0.12, create=True))
        return stack.enter_context(patch.object(self.hub, "_restart_locked"))

    def test_live_switch_distinguishes_provider_and_never_restarts(self) -> None:
        with contextlib.ExitStack() as stack:
            restart = self._patches(stack)
            result = self.hub.set_session_model("pi:session", model="two/shared")
        self.assertEqual(self.sent, ["/model two/shared"])
        self.assertEqual(result["model"], "two/shared")
        restart.assert_not_called()

    def test_ambiguous_model_is_rejected_without_input(self) -> None:
        with contextlib.ExitStack() as stack:
            self._patches(stack)
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="shared")
        self.assertEqual(self.sent, [])

    def test_disappearing_session_binding_is_rejected_without_input(self) -> None:
        self.hub.store.find_session.return_value = None
        with contextlib.ExitStack() as stack:
            self._patches(stack)
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="two/shared")
        self.assertEqual(self.sent, [])

    def test_draft_even_punctuation_only_is_never_submitted_or_discarded(self) -> None:
        self.editor = "---"
        with contextlib.ExitStack() as stack:
            restart = self._patches(stack)
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="two/shared")
        self.assertEqual(self.editor, "---")
        self.assertEqual(self.sent, [])
        restart.assert_not_called()

    def test_override_never_counts_as_native_confirmation(self) -> None:
        model_switch.record_switch_override(self.session, model="two/shared", effort="medium")
        self.apply = False
        try:
            with contextlib.ExitStack() as stack:
                self._patches(stack)
                with self.assertRaises(ActionError):
                    self.hub.set_session_model("pi:session", model="two/shared")
            self.assertEqual(self.sent, ["/model two/shared"])
        finally:
            with model_switch._override_lock:
                model_switch._switch_overrides.clear()

    def test_scoped_selector_requires_exact_query_model_and_provider(self) -> None:
        selector = "\n".join([
            "Scope: all | scoped", "tab scope (all/scoped)", "> two/shared",
            "→   shared (Shared Model) [two]", "    shared [one]",
        ])
        with patch("corral.remote.sessions.embed.capture", return_value=selector):
            self.assertTrue(self.hub._pi_scoped_selector("pane", "two/shared", selected=False))
            self.assertTrue(self.hub._pi_scoped_selector("pane", "two/shared", selected=True))
            self.assertFalse(self.hub._pi_scoped_selector("pane", "one/shared", selected=True))
        wrong = selector.replace("→   shared (Shared Model) [two]", "→   shared [one]")
        with patch("corral.remote.sessions.embed.capture", return_value=wrong):
            self.assertFalse(self.hub._pi_scoped_selector("pane", "two/shared", selected=True))

    def test_historical_effort_alone_does_not_count_as_live_state(self) -> None:
        with contextlib.ExitStack() as stack:
            self._patches(stack)
            result = self.hub.set_session_model("pi:session", effort="medium")
        self.assertEqual(self.sent, ["/thinking medium"])
        self.assertEqual(result["reasoning_level"], "medium")

    def test_same_model_is_confirmed_by_a_new_native_selection(self) -> None:
        with contextlib.ExitStack() as stack:
            self._patches(stack)
            self.hub.set_session_model("pi:session", model="one/shared")
        self.assertEqual(self.sent, ["/model one/shared"])

    def test_unrelated_history_append_does_not_confirm_same_model(self) -> None:
        def append_unrelated(_pane: str, *_keys: str):
            self.editor = ""
            with self.path.open("a", encoding="utf-8") as out:
                out.write(json.dumps({"type": "custom", "id": "other", "parentId": "e0"}) + "\n")
            return mock.Mock(ok=True, uncertain=False)

        with contextlib.ExitStack() as stack:
            self._patches(stack)
            stack.enter_context(patch("corral.remote.sessions.embed.send_key_detailed", side_effect=append_unrelated))
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="one/shared")
        self.assertEqual(self.sent, ["/model one/shared"])

    def test_unknown_pane_never_restarts_or_sends(self) -> None:
        self.status = "unknown"
        with contextlib.ExitStack() as stack:
            restart = self._patches(stack)
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="two/shared")
        self.assertEqual(self.sent, [])
        restart.assert_not_called()

    def test_unreadable_composer_never_sends_or_restarts(self) -> None:
        with contextlib.ExitStack() as stack:
            restart = self._patches(stack)
            stack.enter_context(patch("corral.remote.sessions.embed.capture", return_value="startup"))
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="two/shared")
        self.assertEqual(self.sent, [])
        restart.assert_not_called()

    def test_both_parameters_are_confirmed_sequentially(self) -> None:
        with contextlib.ExitStack() as stack:
            self._patches(stack)
            result = self.hub.set_session_model("pi:session", model="two/shared", effort="high")
        self.assertEqual(self.sent, ["/model two/shared", "/thinking high"])
        self.assertEqual(result, {"ok": True, "model": "two/shared", "reasoning_level": "high"})

    def test_unconfirmed_native_command_is_not_reported_as_success(self) -> None:
        self.apply = False
        with contextlib.ExitStack() as stack:
            self._patches(stack)
            with self.assertRaises(ActionError):
                self.hub.set_session_model("pi:session", model="two/shared")
        self.assertEqual(self.sent, ["/model two/shared"])
        self.assertIsNone(model_switch.get_switch_override(self.session))


class _CodexRuntime:
    id = "codex"
    display_name = "Codex"

    @staticmethod
    def build_resume_plan(session: dict) -> LaunchPlan:
        return LaunchPlan(("codex", "resume", str(session.get("id") or "")), str(session.get("cwd") or ""))


class SetSessionModelTruthfulnessTests(unittest.TestCase):
    """Success and the recorded override mean the switch really was applied."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        env = patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.tmp_path / "cache")})
        env.start()
        self.addCleanup(env.stop)
        model_switch.clear_catalog_cache()
        with model_switch._override_lock:
            model_switch._switch_overrides.clear()
        self.addCleanup(model_switch.clear_catalog_cache)
        self.addCleanup(self._clear_overrides)

    @staticmethod
    def _clear_overrides() -> None:
        with model_switch._override_lock:
            model_switch._switch_overrides.clear()

    def _session(self, *, name: str = "") -> dict:
        sid = "s-switch"
        path = self.tmp_path / f"{sid}.jsonl"
        path.write_text("{}\n", encoding="utf-8")
        return {
            "source": "codex",
            "id": sid,
            "path": str(path),
            "cwd": str(self.tmp_path),
            "keepalive_name": name,
            "attention_kind": "idle",
        }

    @staticmethod
    def _hub(session: dict, *, stored: dict | None = None) -> SessionHub:
        hub = SessionHub.__new__(SessionHub)
        hub._lock = threading.RLock()
        hub._restart_locks = {}
        hub._default_osc_report = None
        hub.store = mock.Mock()
        hub.store.find_session.side_effect = lambda _key: stored if stored is not None else session
        hub.store.get_title.return_value = ""
        hub.require_session = mock.Mock(return_value=session)
        hub._runtime_of = mock.Mock(return_value=_CodexRuntime())
        hub._layout = mock.Mock(return_value=None)
        hub.session_payload = mock.Mock(return_value={"key": "codex:s-switch"})
        hub._adopt_foreign_host = mock.Mock(return_value=None)
        hub.registry = mock.Mock()
        hub.registry.build_launch_plan.return_value = LaunchPlan(
            ("codex", "resume", "s-switch"), str(session.get("cwd") or "")
        )
        return hub

    @staticmethod
    def _isolation(
        stack: contextlib.ExitStack,
        *,
        liveness=None,
        host=None,
    ) -> tuple[mock.Mock, mock.Mock, mock.Mock]:
        """Real switch flow, isolated from catalog probes, tmux and the clock."""
        stack.enter_context(
            patch("corral.remote.composer_completions.resolve_session_model", return_value=(None, None))
        )
        stack.enter_context(patch("corral.remote.model_switch._get_catalog", return_value=[]))
        host_session = stack.enter_context(patch("corral.remote.sessions.embed.host_session"))
        if host is not None:
            host_session.side_effect = host
        pane_liveness = stack.enter_context(patch("corral.remote.sessions.embed.pane_liveness"))
        pane_liveness.side_effect = liveness or (lambda _name: "dead")
        stack.enter_context(patch("corral.remote.sessions.embed.pane_size", return_value=None))
        stack.enter_context(patch("corral.remote.sessions.embed.close_channel"))
        stack.enter_context(patch("corral.remote.sessions.embed.forget_alive"))
        stack.enter_context(patch("corral.remote.sessions.embed.is_alive", return_value=False))
        kill = stack.enter_context(patch("corral.remote.sessions.keepalive.kill"))
        stack.enter_context(patch("corral.remote.sessions._raise_if_failed_at_start"))
        stack.enter_context(patch(
            "corral.remote.sessions.embed.input_transaction", return_value=contextlib.nullcontext(),
        ))
        stack.enter_context(patch("corral.control_worker._composer_region_text", return_value=""))
        stack.enter_context(patch("corral.remote.sessions.time.sleep"))
        return host_session, pane_liveness, kill

    def test_adopted_foreign_pane_is_not_reported_as_an_applied_switch(self) -> None:
        session = self._session()
        hub = self._hub(session)
        hub._adopt_foreign_host.return_value = "corral-codex-s-switch"
        with contextlib.ExitStack() as stack:
            host_session, _liveness, kill = self._isolation(stack)
            with self.assertRaises(ActionError) as raised:
                hub.set_session_model("codex:s-switch", model="gpt-6.2-sol")

        self.assertEqual(raised.exception.code, "unavailable")
        self.assertIn("not applied", raised.exception.message)
        self.assertIsNone(model_switch.get_switch_override(session))
        host_session.assert_not_called()
        kill.assert_not_called()

    def test_pane_that_became_live_during_resume_is_a_retryable_failure(self) -> None:
        session = self._session()
        live = dict(session, keepalive_name="corral-codex-s-switch")
        hub = self._hub(session)
        hub.require_session = mock.Mock(side_effect=[session, live])
        with contextlib.ExitStack() as stack:
            host_session, _liveness, kill = self._isolation(stack, liveness=lambda _name: "alive")
            with self.assertRaises(ActionError) as raised:
                hub.set_session_model("codex:s-switch", model="gpt-6.2-sol")

        self.assertEqual(raised.exception.code, "unavailable")
        self.assertIn("not applied", raised.exception.message)
        self.assertIsNone(model_switch.get_switch_override(session))
        host_session.assert_not_called()
        kill.assert_not_called()

    def test_restart_with_vanished_binding_preserves_the_live_pane(self) -> None:
        session = self._session(name="old-pane")
        stored = dict(session, keepalive_name="")
        hub = self._hub(session, stored=stored)
        hub.require_session = mock.Mock(side_effect=[session, stored])

        def liveness(name: str) -> str:
            return "alive" if name == "old-pane" else "dead"

        with contextlib.ExitStack() as stack:
            host, _liveness, kill = self._isolation(stack, liveness=liveness)
            with self.assertRaises(ActionError):
                hub.set_session_model("codex:s-switch", model="gpt-6.2-sol")

        host.assert_not_called()
        kill.assert_not_called()
        self.assertIsNone(model_switch.get_switch_override(session))

    def test_restart_switch_preserves_native_draft(self) -> None:
        session = self._session(name="old-pane")
        hub = self._hub(session, stored=session)
        runtime = _CodexRuntime()
        runtime.composer_region = lambda screen: screen
        hub._runtime_of.return_value = runtime
        with contextlib.ExitStack() as stack:
            host, _liveness, kill = self._isolation(
                stack, liveness=lambda name: "alive" if name == "old-pane" else "dead",
            )
            stack.enter_context(patch("corral.control_worker._composer_region_text", return_value="› !!!"))
            with self.assertRaises(ActionError):
                hub.set_session_model("codex:s-switch", model="gpt-6.2-sol")
        host.assert_not_called()
        kill.assert_not_called()

    def test_restart_never_reuses_a_live_ident_pane_for_a_switch(self) -> None:
        session = self._session(name="old-pane")
        hub = self._hub(session, stored=session)
        with contextlib.ExitStack() as stack:
            host_session, _liveness, _kill = self._isolation(stack, liveness=lambda _name: "alive")
            with self.assertRaises(ActionError) as raised:
                hub.set_session_model("codex:s-switch", model="gpt-6.2-sol")

        self.assertEqual(raised.exception.code, "unavailable")
        self.assertIn("not applied", raised.exception.message)
        host_session.assert_not_called()
        self.assertIsNone(model_switch.get_switch_override(session))


if __name__ == "__main__":
    unittest.main()
