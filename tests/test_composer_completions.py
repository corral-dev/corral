"""Tests for host composer completions (session.skills, session.files, session model)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from corral.remote import composer_completions as cc


class ComposerCompletionsTests(unittest.TestCase):
    def setUp(self) -> None:
        cc._file_cache.clear()
        cc._skill_cache.clear()
        cc._model_cache.clear()

    def test_list_session_skills_discovers_project_skills_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1 = root / ".claude" / "skills" / "compare"
            s1.mkdir(parents=True)
            (s1 / "SKILL.md").write_text(
                "---\nname: compare\ndescription: Compare competitor approaches.\n---\n# Compare\n",
                encoding="utf-8",
            )
            s2 = root / ".agents" / "skills" / "copy-audit"
            s2.mkdir(parents=True)
            (s2 / "SKILL.md").write_text(
                "---\nname: copy-audit\ndescription: >\n  Audit user-facing UI copy\n  for clarity.\n---\n",
                encoding="utf-8",
            )
            items = cc.list_session_skills("claude", str(root), query="comp")
            names = [i["name"] for i in items]
            self.assertIn("compare", names)
            self.assertEqual(items[0]["name"], "compare")
            self.assertIn("Compare competitor", items[0]["description"])

            items2 = cc.list_session_skills("claude", str(root), query="/skill:copy")
            self.assertTrue(any(i["name"] == "copy-audit" for i in items2))

    def test_list_workspace_files_ranks_filename_prefix_first(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "cli" / "src").mkdir(parents=True)
            (root / "cli" / "src" / "skill_invocation.py").write_text("", encoding="utf-8")
            (root / "cli" / "tests").mkdir(parents=True)
            (root / "cli" / "tests" / "test_skill_invocation.py").write_text("", encoding="utf-8")
            (root / "node_modules").mkdir(parents=True)
            (root / "node_modules" / "skill_ignored.js").write_text("", encoding="utf-8")

            matches = cc.list_workspace_files(str(root), query="skill", limit=10)
            paths = [m["path"] for m in matches]
            self.assertEqual(paths[0], "cli/src/skill_invocation.py")
            self.assertIn("cli/tests/test_skill_invocation.py", paths)
            self.assertFalse(any("node_modules" in p for p in paths))

    def test_empty_git_listing_never_falls_back_to_ignored_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ignored-output.txt").write_text("fixture", encoding="utf-8")
            empty_listing = subprocess.CompletedProcess(["git", "ls-files"], 0, stdout=b"")
            with patch.object(cc.subprocess, "run", return_value=empty_listing) as git:
                self.assertEqual(cc.list_workspace_files(str(root), query="ignored"), [])
            self.assertIn("--exclude-standard", git.call_args.args[0])

    def test_resolve_session_model_uses_sesskit_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "codex.jsonl"
            p.write_text(
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "xhigh"}}) + "\n",
                encoding="utf-8",
            )
            raw = {"source": "codex", "id": "abc", "path": str(p)}
            model, effort = cc.resolve_session_model(raw)
            self.assertEqual((model, effort), ("gpt-6.2-sol", "xhigh"))


if __name__ == "__main__":
    unittest.main()
