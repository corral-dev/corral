"""Tests for per-runtime model & reasoning effort discovery, caching, and switching."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from corral.remote import model_switch
from corral.remote.sessions import ActionError, SessionHub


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
        ):
            info = model_switch.discover_runtime_models("pi", current_model="gpt-6.1-terra")
        self.assertIs(info["can_switch_model"], True)
        self.assertIs(info["can_switch_effort"], True)
        self.assertEqual(info["current_model"], "subswap-codex/gpt-6.1-terra")
        self.assertIsNone(
            model_switch.build_live_slash_commands("pi", model="subswap-codex/gpt-6.1-terra", effort="high")
        )
        self.assertEqual(
            model_switch.build_resume_extra_argv("pi", model="gpt-6.1-terra", effort="high"),
            ("--model", "subswap-codex/gpt-6.1-terra", "--thinking", "high"),
        )

    def test_opencode_is_honestly_read_only(self) -> None:
        info = model_switch.discover_runtime_models("opencode", current_model="opencode-go/deepseek-v4.1-flash")
        self.assertIs(info["can_switch_model"], False)
        self.assertIs(info["can_switch_effort"], False)
        self.assertEqual(info["models"], [])
        self.assertEqual(
            model_switch.build_resume_extra_argv("opencode", model="opencode-go/glm-5.3", effort=None),
            (),
        )

    def test_claude_live_slash_and_resume_argv(self) -> None:
        info = model_switch.discover_runtime_models("claude", current_model="claude-opus-4-6")
        self.assertIs(info["can_switch_model"], True)
        self.assertIs(info["can_switch_effort"], True)
        self.assertEqual(
            model_switch.build_live_slash_commands("claude", model="claude-sonnet-4-6", effort="high"),
            ["/model claude-sonnet-4-6", "/effort high"],
        )
        self.assertEqual(
            model_switch.build_resume_extra_argv("claude", model="claude-sonnet-4-6", effort="high"),
            ("--model", "claude-sonnet-4-6", "--effort", "high"),
        )

    def test_set_session_model_claude_live_uses_slash_commands(self) -> None:
        sess_file = self.tmp_path / "sess.jsonl"
        sess_file.write_text("{}\n", encoding="utf-8")
        session = {
            "source": "claude",
            "id": "s-1",
            "path": str(sess_file),
            "cwd": str(self.tmp_path),
            "keepalive_name": "corral-claude-s-1",
            "attention_kind": "idle",
        }
        hub = SessionHub()
        sent_paste: list[str] = []
        sent_keys: list[str] = []
        with (
            patch.object(hub, "require_session", return_value=session),
            patch("corral.remote.sessions.embed.pane_liveness", return_value="alive"),
            patch("corral.remote.sessions.embed.paste", side_effect=lambda n, t: sent_paste.append(t) or True),
            patch("corral.remote.sessions.embed.send_key", side_effect=lambda n, k: sent_keys.append(k) or True),
        ):
            res = hub.set_session_model("claude:s-1", model="claude-sonnet-4-6", effort="high")
        self.assertEqual(res, {"ok": True, "model": "claude-sonnet-4-6", "reasoning_level": "high"})
        self.assertEqual(sent_paste, ["/model claude-sonnet-4-6", "/effort high"])
        self.assertEqual(sent_keys, ["Enter", "Enter"])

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


if __name__ == "__main__":
    unittest.main()
