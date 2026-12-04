"""Real isolated Pi/tmux coverage for remote session model switching.

No inference requests or developer histories are used. The local fake API key
only lets Pi list and select built-in models.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from corral import embed_terminal
from corral.remote.sessions import ActionError, SessionHub
from corral.runtime.pi import PiRuntime


def _pi_supports_live_model_switch() -> bool:
    if not (shutil.which("pi") and shutil.which("tmux")):
        return False
    try:
        help_out = subprocess.run(["pi", "--help"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    # Pi 1.x added --no-mcp alongside the /thinking slash command used by live switching;
    # older Pi 0.x installs treat /thinking as a chat message.
    return "--no-mcp" in help_out


@unittest.skipUnless(_pi_supports_live_model_switch(), "requires Pi >= 1.0 (with --no-mcp and /thinking) and tmux")
class PiModelSwitchTerminalTests(unittest.TestCase):
    def test_scoped_switch_preserves_draft_and_survives_resume(self) -> None:
        from agent_session_control import terminal

        with tempfile.TemporaryDirectory(prefix="corral-pi-model-test-") as tmp:
            root = Path(tmp)
            agent_bin = root / "agent" / "bin"
            agent_bin.mkdir(parents=True)
            # Avoid network downloads of helper binaries (fd/rg) when testing in an
            # isolated PI_CODING_AGENT_DIR on hosts without global fd/rg installed.
            for tool in ("fd", "rg"):
                stub = agent_bin / tool
                stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                stub.chmod(0o755)
            sid = str(uuid.uuid4())
            history = root / "session.jsonl"
            rows = [
                {"type": "session", "version": 3, "id": sid, "timestamp": "2026-01-01T00:00:00Z", "cwd": tmp},
                {"type": "model_change", "id": "aaaaaaaa", "parentId": None, "provider": "openai",
                 "modelId": "gpt-5-mini", "timestamp": "2026-01-01T00:00:00Z"},
                {"type": "thinking_level_change", "id": "bbbbbbbb", "parentId": "aaaaaaaa",
                 "thinkingLevel": "medium", "timestamp": "2026-01-01T00:00:00Z"},
                {"type": "message", "id": "cccccccc", "parentId": "bbbbbbbb", "timestamp": "2026-01-01T00:00:00Z",
                 "message": {"role": "user", "content": [{"type": "text", "text": "synthetic"}], "timestamp": 1}},
                {"type": "message", "id": "dddddddd", "parentId": "cccccccc", "timestamp": "2026-01-01T00:00:00Z",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": "synthetic reply"}],
                             "api": "openai-responses", "provider": "openai", "model": "gpt-5-mini",
                             "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
                                       "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
                             "stopReason": "stop", "timestamp": 2}},
            ]
            history.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            socket = f"corral-pi-model-test-{uuid.uuid4().hex}"
            tmux = ["tmux", "-L", socket, "-f", "/dev/null"]
            name = "fixture"
            env = {"HOME": tmp, "PI_CODING_AGENT_DIR": str(root / "agent"),
                   "OPENAI_API_KEY": "isolated-test-placeholder", "TERM": "xterm-256color"}
            pi_help = subprocess.run(["pi", "--help"], capture_output=True, text=True).stdout
            flags = ["--no-extensions", "--no-skills", "--no-context-files",
                     "--no-prompt-templates", "--no-themes", "--models", "openai/gpt-5-mini"]
            if "--no-mcp" in pi_help:
                flags.insert(1, "--no-mcp")
            runtime = PiRuntime()
            session = {"source": "pi", "id": sid, "path": str(history), "cwd": tmp,
                       "keepalive_name": name, "attention_kind": "idle"}
            hub = SessionHub.__new__(SessionHub)
            hub._lock = threading.RLock()
            hub._restart_locks = {}
            hub.require_session = mock.Mock(return_value=session)
            hub._runtime_of = mock.Mock(return_value=runtime)
            hub.store = mock.Mock()
            hub.store.find_session.return_value = session
            backend = terminal.TmuxBackend(
                "test", root=tmp,
                binding=terminal.ServerBinding(socket=socket, call_timeout=3,
                                               lock_path=lambda _name: str(root / "input.lock")),
            )
            catalog = [
                {"id": "openai/gpt-5-mini", "label": "gpt-5-mini", "efforts": ["medium", "high"]},
                {"id": "openai/gpt-5.4-mini", "label": "gpt-5.4-mini", "efforts": ["medium", "high"]},
            ]

            def run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
                return subprocess.run([*tmux, *args], check=check, capture_output=True, text=True)

            def screen() -> str:
                return run("capture-pane", "-p", "-t", name).stdout

            def wait_for(predicate, timeout: float = 15.0) -> None:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if predicate():
                        return
                    time.sleep(0.08)
                self.fail("isolated Pi fixture did not reach the expected state")

            def start() -> None:
                run("new-session", "-d", "-s", name, "-x", "120", "-y", "40", "-c", tmp,
                    "pi", "--approve", "--session", str(history), *flags)

            def pid() -> str:
                return run("display-message", "-p", "-t", name, "#{pane_pid}").stdout.strip()

            try:
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.dict(os.environ, env))
                    stack.enter_context(mock.patch.object(embed_terminal, "backend_for", return_value=backend))
                    stack.enter_context(mock.patch("corral.keepalive.tmux_argv", return_value=tmux))
                    stack.enter_context(mock.patch("corral.remote.model_switch._get_catalog", return_value=catalog))
                    start()
                    wait_for(lambda: "gpt-5-mini" in screen() and runtime.composer_region(screen()) is not None)
                    original_pid = pid()
                    run("set-buffer", "--", "IMPORTANT DRAFT FIXTURE")
                    run("paste-buffer", "-p", "-d", "-t", name)
                    wait_for(lambda: "IMPORTANT DRAFT FIXTURE" in (runtime.composer_region(screen()) or ""))
                    with self.assertRaises(ActionError):
                        hub.set_session_model("pi:fixture", model="openai/gpt-5.4-mini")
                    self.assertIn("IMPORTANT DRAFT FIXTURE", runtime.composer_region(screen()) or "")
                    self.assertEqual(pid(), original_pid)
                    run("send-keys", "-t", name, "C-u")
                    wait_for(lambda: not (runtime.composer_region(screen()) or "").strip())
                    result = hub.set_session_model("pi:fixture", model="openai/gpt-5.4-mini", effort="high")
                    self.assertEqual(result, {"ok": True, "model": "openai/gpt-5.4-mini", "reasoning_level": "high"})
                    self.assertEqual(pid(), original_pid)
                    entries = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
                    self.assertTrue(any(row.get("type") == "model_change" and row.get("provider") == "openai"
                                        and row.get("modelId") == "gpt-5.4-mini" for row in entries))
                    self.assertTrue(any(
                        row.get("type") == "thinking_level_change" and row.get("thinkingLevel") == "high"
                        for row in entries
                    ))
                    run("kill-server")
                    start()
                    wait_for(lambda: "gpt-5.4-mini" in screen() and "• high" in screen())
            finally:
                run("kill-server", check=False)


if __name__ == "__main__":
    unittest.main()
