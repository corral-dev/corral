"""Automatic plugin recovery must not delay the remote host's startup."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from corral import plugins
from corral.remote import cli as remote_cli
from corral.remote.plugins_hub import PluginHub


class PluginRecoveryStartupTests(unittest.TestCase):
    def test_remote_plugin_snapshot_reports_actual_dependency_issue(self) -> None:
        issue = "incompatible_version: subswap requires >= 1.16.5"
        listed = {"plugins": [{"name": "subswap", "status": "dependency_issue", "issue": issue}]}
        index = {"plugins": {"subswap": {"enabled": True}}}
        with (
            mock.patch.object(plugins, "list_plugins", return_value=listed),
            mock.patch.object(plugins, "load_index", return_value=index),
            mock.patch("corral.remote.plugins_hub.skill_sync.resolve_backend", return_value=("none", None)),
            mock.patch("corral.remote.plugins_hub.skill_sync.discover_skill_names", return_value=[]),
        ):
            snapshot = PluginHub().snapshot()
        self.assertFalse(snapshot["healthy"])
        self.assertEqual(snapshot["plugins"][0]["issue"], issue)

    def test_dependency_repair_runs_off_startup_thread(self) -> None:
        started = threading.Event()
        release = threading.Event()
        done = threading.Event()
        entries = {
            "plugins": {
                "subswap": {"enabled": True, "external_dependencies": [{"name": "subswap"}]},
                "disabled": {"enabled": False, "external_dependencies": [{"name": "subswap"}]},
            }
        }
        seen: list[dict] = []

        def ensure(entry: dict) -> list:
            seen.append(entry)
            started.set()
            release.wait(timeout=2)
            done.set()
            return []

        with (
            mock.patch.object(plugins, "load_index", return_value=entries),
            mock.patch.object(plugins, "ensure_plugin_dependencies", side_effect=ensure),
        ):
            try:
                before = time.monotonic()
                remote_cli._start_plugin_dependency_recovery()
                self.assertLess(time.monotonic() - before, 0.5)
                self.assertTrue(started.wait(timeout=1))
                self.assertEqual(seen, [entries["plugins"]["subswap"]])
            finally:
                release.set()
                self.assertTrue(done.wait(timeout=2))


if __name__ == "__main__":
    unittest.main()
