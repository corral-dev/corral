"""Isolated tests for plugin external-dependency recovery and official auto-upgrade.

The dependency runtime (``corral.external_dependencies``) performs real local
probes and may download artifacts, so every test here mocks its two helpers:
no test probes the host's ``subswap`` or performs a network call.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from corral import plugins


def _write_plugin(
    root: Path,
    *,
    name: str = "demo",
    version: str = "0.1.0",
    commands: list[str] | None = None,
    dependencies: list[dict[str, str]] | None = None,
    body: str | None = None,
) -> Path:
    pdir = Path(root) / name
    entrypoint = pdir / "bin" / f"corral-{name}"
    entrypoint.parent.mkdir(parents=True, exist_ok=True)
    entrypoint.write_text(body or f"#!{sys.executable}\nprint('{name}')\n", encoding="utf-8")
    os.chmod(entrypoint, 0o755)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "name": name,
        "version": version,
        "description": f"Test plugin {name}",
        "core_api": ">=1.0,<2.0",
        "runtime": "executable",
        "commands": commands or [name],
        "entrypoint": f"bin/corral-{name}",
    }
    if dependencies is not None:
        manifest["external_dependencies"] = dependencies
    (pdir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return pdir


def _dep_ok(
    name: str = "subswap",
    *,
    path: str = "/opt/homebrew/bin/subswap",
    version: str = "1.17.2",
    repaired: bool = False,
) -> dict[str, Any]:
    return {"name": name, "ok": True, "path": path, "version": version, "issue": None, "repaired": repaired}


def _dep_fail(name: str = "subswap", issue: str = "download failed: network unreachable") -> dict[str, Any]:
    return {"name": name, "ok": False, "path": None, "version": None, "issue": issue, "repaired": False}


def _helper_module(check: Any, ensure: Any) -> SimpleNamespace:
    """Build a fake dependency runtime from a result value or a ``name -> result`` callable."""

    def _side_effect(value: Any):
        return value if callable(value) else (lambda _name, **_kwargs: value)

    return SimpleNamespace(
        check_dependency=mock.Mock(side_effect=_side_effect(check)),
        ensure_dependency=mock.Mock(side_effect=_side_effect(ensure)),
    )


class _PluginTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.xdg = self.base / "xdg"
        self.src = self.base / "src"
        self.src.mkdir(parents=True, exist_ok=True)
        self.official_root = self.base / "official"
        self.official_root.mkdir(parents=True, exist_ok=True)
        self.helper = _helper_module(_dep_ok(), _dep_ok())
        plugins._reset_dependency_cache()
        plugins._AUTO_UPGRADE_ATTEMPTED.clear()
        self.addCleanup(plugins._reset_dependency_cache)
        self.addCleanup(plugins._AUTO_UPGRADE_ATTEMPTED.clear)

    @property
    def p_root(self) -> Path:
        """Installed plugin root derived from the test XDG, valid outside the env patch."""
        return self.xdg / "corral" / "plugins"

    @contextmanager
    def _env(self, **extra: str):
        env = {
            "XDG_CONFIG_HOME": str(self.xdg),
            "CORRAL_SKILL_SYNC_BACKEND": "none",
            "CORRAL_PLUGIN_SOURCE_DIR": str(self.official_root),
            "CORRAL_PLUGIN_AUTO_UPGRADE": "1",
        }
        env.update(extra)
        with mock.patch.dict(os.environ, env, clear=False):
            yield

    def _install(self, spec: str | Path, **kwargs: Any) -> dict[str, Any]:
        with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
            return plugins.install_plugin(str(spec), sync_skills=False, **kwargs)

    def _resolve(self, command: str) -> dict[str, Any] | None:
        with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
            return plugins.resolve_command(command)

    def _list(self) -> dict[str, Any]:
        with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
            return plugins.list_plugins()

    def _doctor(self, *, fix: bool = False) -> dict[str, Any]:
        with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
            return plugins.doctor_plugins(fix=fix)

    def _installed_manifest(self, name: str = "subswap") -> dict[str, Any]:
        return json.loads((self.p_root / name / "plugin.json").read_text(encoding="utf-8"))


class ExternalDependencyManifestTests(_PluginTestBase):
    def test_manifest_without_declaration_stays_compatible(self) -> None:
        pdir = _write_plugin(self.src)
        validated = plugins.validate_manifest(json.loads((pdir / "plugin.json").read_text()), pdir)
        self.assertEqual(validated["external_dependencies"], [])

    def test_core_api_range_is_enforced(self) -> None:
        pdir = _write_plugin(self.src)
        manifest = json.loads((pdir / "plugin.json").read_text())
        with mock.patch.object(plugins, "_core_version", return_value="1.0.6"):
            self.assertEqual(plugins.validate_manifest(manifest, pdir)["core_api"], ">=1.0,<2.0")
            with self.assertRaises(plugins.PluginError) as incompatible:
                plugins.validate_manifest(dict(manifest, core_api=">=1.1,<2.0"), pdir)
            self.assertEqual(incompatible.exception.code, "incompatible_core_api")
            with self.assertRaises(plugins.PluginError) as invalid:
                plugins.validate_manifest(dict(manifest, core_api="latest"), pdir)
            self.assertEqual(invalid.exception.code, "invalid_manifest")
        with mock.patch.object(plugins, "_core_version", return_value="1.0.0"):
            plugins.validate_manifest(dict(manifest, core_api="==1.0"), pdir)

    def test_manifest_accepts_trusted_dependency(self) -> None:
        pdir = _write_plugin(self.src, dependencies=[{"name": "subswap", "minimum_version": "1.16.5"}])
        validated = plugins.validate_manifest(json.loads((pdir / "plugin.json").read_text()), pdir)
        self.assertEqual(
            validated["external_dependencies"], [{"name": "subswap", "minimum_version": "1.16.5"}]
        )

    def test_manifest_rejects_untrusted_or_malformed_declarations(self) -> None:
        pdir = _write_plugin(self.src)
        base = json.loads((pdir / "plugin.json").read_text())

        cases: list[tuple[Any, str]] = [
            ("subswap", "invalid_manifest"),
            ([{"name": "rm-rf", "minimum_version": "1.0"}], "untrusted_external_dependency"),
            ([{"name": "subswap", "minimum_version": 1165}], "invalid_manifest"),
            ([{"name": "subswap", "minimum_version": "latest"}], "invalid_manifest"),
            ([{"name": "subswap", "minimum_version": "1.0", "url": "https://example.test/x"}], "invalid_manifest"),
            ([{"name": "Bad_Name", "minimum_version": "1.0"}], "invalid_manifest"),
            (
                [
                    {"name": "subswap", "minimum_version": "1.0"},
                    {"name": "subswap", "minimum_version": "1.1"},
                ],
                "invalid_manifest",
            ),
        ]
        for value, code in cases:
            with self.subTest(value=value):
                manifest = dict(base, external_dependencies=value)
                with self.assertRaises(plugins.PluginError) as ctx:
                    plugins.validate_manifest(manifest, pdir)
                self.assertEqual(ctx.exception.code, code)

    def test_install_rejects_untrusted_dependency_before_any_probe(self) -> None:
        pdir = _write_plugin(self.src, dependencies=[{"name": "something-else", "minimum_version": "1.0"}])
        with self._env(), mock.patch.object(plugins, "_dependency_helper") as helper:
            with self.assertRaises(plugins.PluginError) as ctx:
                plugins.install_plugin(str(pdir), sync_skills=False)
        helper.assert_not_called()
        self.assertEqual(ctx.exception.code, "untrusted_external_dependency")
        self.assertFalse((self.p_root / "demo").exists())

    def test_index_carries_declarations(self) -> None:
        pdir = _write_plugin(self.src, dependencies=[{"name": "subswap", "minimum_version": "1.16.5"}])
        with self._env():
            self._install(pdir)
            entry = plugins.load_index()["plugins"]["demo"]
        self.assertEqual(entry["external_dependencies"], [{"name": "subswap", "minimum_version": "1.16.5"}])

    def test_old_index_without_field_falls_back_to_installed_manifest(self) -> None:
        pdir = _write_plugin(self.src, dependencies=[{"name": "subswap", "minimum_version": "1.16.5"}])
        with self._env():
            self._install(pdir)
            index_path = plugins.plugins_dir() / "index.json"
            raw = json.loads(index_path.read_text(encoding="utf-8"))
            raw["plugins"]["demo"].pop("external_dependencies", None)
            index_path.write_text(json.dumps(raw), encoding="utf-8")
            entry = plugins.load_index()["plugins"]["demo"]
        self.assertNotIn("external_dependencies", entry)
        self.assertEqual(
            plugins._declared_dependencies(entry), [{"name": "subswap", "minimum_version": "1.16.5"}]
        )


class ExternalDependencyExecTests(_PluginTestBase):
    def _install_dependency_plugin(self, *, ensure: Any) -> dict[str, Any]:
        self.helper = _helper_module(_dep_ok(), ensure)
        pdir = _write_plugin(self.src, dependencies=[{"name": "subswap", "minimum_version": "1.16.5"}])
        self._install(pdir)
        entry = plugins.load_index()["plugins"]["demo"]
        self.helper.ensure_dependency.reset_mock()
        return entry

    def _exec_env(self, entry: dict[str, Any], argv: list[str]) -> dict[str, str]:
        with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
            with mock.patch.dict(os.environ, {"CORRAL_PLUGIN_NO_EXEC": "1"}, clear=False):
                with mock.patch("corral.plugins.subprocess.call", return_value=0) as call:
                    self.assertEqual(plugins.exec_plugin(entry, argv), 0)
        return dict(call.call_args.kwargs["env"])

    def test_exec_injects_verified_path(self) -> None:
        with self._env():
            entry = self._install_dependency_plugin(ensure=_dep_ok())
            env = self._exec_env(entry, ["demo"])
        self.assertEqual(env["CORRAL_DEPENDENCY_SUBSWAP"], "/opt/homebrew/bin/subswap")
        self.assertNotIn("CORRAL_DEPENDENCY_SUBSWAP_ERROR", env)
        self.helper.ensure_dependency.assert_called_once_with("subswap", minimum_version="1.16.5")

    def test_exec_injects_short_error_and_clears_stale_path(self) -> None:
        with self._env():
            entry = self._install_dependency_plugin(ensure=_dep_fail(issue="download failed: offline"))
            with mock.patch.dict(
                os.environ, {"CORRAL_DEPENDENCY_SUBSWAP": "/stale/subswap"}, clear=False
            ):
                env = self._exec_env(entry, ["demo"])
        self.assertNotIn("CORRAL_DEPENDENCY_SUBSWAP", env)
        self.assertEqual(env["CORRAL_DEPENDENCY_SUBSWAP_ERROR"], "download failed: offline")

    def test_exec_does_not_raise_when_helper_fails(self) -> None:
        with self._env():
            entry = self._install_dependency_plugin(
                ensure=mock.Mock(side_effect=RuntimeError("helper exploded"))
            )
            env = self._exec_env(entry, ["demo"])
        self.assertIn("helper exploded", env["CORRAL_DEPENDENCY_SUBSWAP_ERROR"])
        self.assertNotIn("CORRAL_DEPENDENCY_SUBSWAP", env)

    def test_exec_help_skips_automatic_repair(self) -> None:
        with self._env():
            entry = self._install_dependency_plugin(ensure=_dep_ok())
            for argv in (["--help"], ["-h"]):
                env = self._exec_env(entry, argv)
                self.assertNotIn("CORRAL_DEPENDENCY_SUBSWAP", env)
                self.assertNotIn("CORRAL_DEPENDENCY_SUBSWAP_ERROR", env)
        self.helper.ensure_dependency.assert_not_called()

    def test_exec_without_declaration_never_imports_helper(self) -> None:
        pdir = _write_plugin(self.src, name="plain")
        with self._env():
            self._install(pdir)
            entry = plugins.load_index()["plugins"]["plain"]
            with mock.patch.object(plugins, "_dependency_helper") as helper:
                env = self._exec_env(entry, ["plain"])
        helper.assert_not_called()
        self.assertFalse(any(key.startswith("CORRAL_DEPENDENCY_") for key in env))

    def test_minimum_version_comparisons(self) -> None:
        self.assertIsNone(plugins._minimum_version_issue("subswap", "1.16.5", "1.16.5"))
        self.assertIsNone(plugins._minimum_version_issue("subswap", "1.17.2", "1.16.5"))
        self.assertIn(
            "older than required 1.16.5", plugins._minimum_version_issue("subswap", "1.16.0", "1.16.5") or ""
        )
        self.assertIn(
            "older than required 1.16.5", plugins._minimum_version_issue("subswap", "1.16.5-rc1", "1.16.5") or ""
        )
        self.assertIn("cannot verify", plugins._minimum_version_issue("subswap", None, "1.16.5") or "")

    def test_helper_claiming_ok_with_old_version_is_downgraded_to_issue(self) -> None:
        with self._env():
            entry = self._install_dependency_plugin(
                ensure=_dep_ok(version="1.16.0", path="/opt/homebrew/bin/subswap")
            )
            with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
                result = plugins.ensure_plugin_dependencies(entry)[0]
        self.assertFalse(result["ok"])
        self.assertIn("older than required 1.16.5", result["issue"])


class ExternalDependencyLifecycleTests(_PluginTestBase):
    def _dependency_source(self) -> Path:
        return _write_plugin(self.src, dependencies=[{"name": "subswap", "minimum_version": "1.16.5"}])

    def test_dry_run_is_read_only_and_never_probes(self) -> None:
        pdir = self._dependency_source()
        with self._env(), mock.patch.object(plugins, "_dependency_helper") as helper:
            result = plugins.install_plugin(str(pdir), dry_run=True, sync_skills=False)
        helper.assert_not_called()
        self.assertTrue(result["dry_run"])
        self.assertFalse((self.p_root / "demo").exists())
        self.assertNotIn("external_dependencies", result)

    def test_install_failure_is_retryable_and_never_reported_ready(self) -> None:
        self.helper = _helper_module(
            _dep_fail(issue="probe_failed: rejects --no-metrics"),
            _dep_fail(issue="probe_failed: rejects --no-metrics"),
        )
        pdir = self._dependency_source()
        with self._env():
            installed = self._install(pdir)
            self.assertIsNotNone(plugins.resolve_command("demo"))
            listed = self._list()["plugins"]
            doctor = self._doctor()
        self.assertEqual(installed["status"], "dependency_issue")
        self.assertEqual(installed["issues"], ["probe_failed: rejects --no-metrics"])
        self.assertTrue(installed["retry_command"].endswith("plugin doctor --fix"))
        self.assertEqual(listed[0]["status"], "dependency_issue")
        self.assertIn("rejects --no-metrics", listed[0]["issue"])
        self.assertFalse(doctor["healthy"])
        self.assertFalse(doctor["checks"][0]["ok"])
        self.assertIn("rejects --no-metrics", doctor["checks"][0]["issue"])

    def test_doctor_default_is_read_only_and_fix_repairs(self) -> None:
        self.helper = _helper_module(_dep_fail(), _dep_fail())
        pdir = self._dependency_source()
        with self._env():
            self._install(pdir)
            self.helper.check_dependency.reset_mock()
            self.helper.ensure_dependency.reset_mock()
            read_only = self._doctor()
            self.helper.ensure_dependency.assert_not_called()
            self.helper.check_dependency.assert_called_once_with("subswap", minimum_version="1.16.5")
            self.assertFalse(read_only["healthy"])

            self.helper.check_dependency.side_effect = lambda _name, **_kwargs: _dep_ok()
            self.helper.ensure_dependency.side_effect = lambda _name, **_kwargs: _dep_ok(repaired=True)
            fixed = self._doctor(fix=True)
            listed = self._list()
        self.assertTrue(fixed["healthy"], fixed["checks"])
        self.assertIn("demo", fixed["repaired"])
        self.assertTrue(fixed["checks"][0]["external_dependencies"][0]["ok"])
        self.assertEqual(listed["plugins"][0]["status"], "ready")

    def test_install_reports_ready_when_dependency_verifies(self) -> None:
        self.helper = _helper_module(_dep_ok(), _dep_ok())
        pdir = self._dependency_source()
        with self._env():
            installed = self._install(pdir)
        self.assertEqual(installed["status"], "ready")
        self.assertEqual(installed["external_dependencies"][0]["path"], "/opt/homebrew/bin/subswap")
        self.assertNotIn("issues", installed)

    def test_missing_dependency_runtime_is_reported_not_ready(self) -> None:
        pdir = self._dependency_source()
        with self._env():
            with mock.patch.object(plugins, "_dependency_helper", return_value=None):
                installed = plugins.install_plugin(str(pdir), sync_skills=False)
                listed = plugins.list_plugins()["plugins"][0]
                doctor = plugins.doctor_plugins()
        self.assertEqual(installed["status"], "dependency_issue")
        self.assertIn("runtime is unavailable", installed["issues"][0])
        self.assertEqual(listed["status"], "dependency_issue")
        self.assertFalse(doctor["healthy"])

    def test_list_probes_are_memoized_briefly(self) -> None:
        self.helper = _helper_module(_dep_ok(), _dep_ok())
        pdir = self._dependency_source()
        with self._env():
            self._install(pdir)
            self.helper.check_dependency.reset_mock()
            self._list()
            self._list()
            cached_calls = self.helper.check_dependency.call_count
            plugins._reset_dependency_cache()
            self._list()
            refreshed_calls = self.helper.check_dependency.call_count
        self.assertEqual(cached_calls, 1)
        self.assertEqual(refreshed_calls, 2)


class OfficialPluginAutoUpgradeTests(_PluginTestBase):
    def _official_source(self, version: str, *, body: str | None = None) -> Path:
        return _write_plugin(
            self.official_root, name="subswap", version=version, commands=["quotas"], body=body
        )

    def test_resolve_command_upgrades_stale_enabled_official_plugin(self) -> None:
        with self._env():
            self._official_source("0.1.0", body=f"#!{sys.executable}\nprint('old')\n")
            self._install("subswap")
            self._official_source("0.1.1", body=f"#!{sys.executable}\nprint('new')\n")
            resolved = self._resolve("quotas")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["version"], "0.1.1")
            self.assertEqual(self._installed_manifest()["version"], "0.1.1")
            self.assertTrue(resolved["enabled"])
            with mock.patch.object(plugins, "install_plugin", wraps=plugins.install_plugin) as upgrade:
                self._resolve("quotas")
            upgrade.assert_not_called()

    def test_resolve_command_never_probes_dependencies(self) -> None:
        with self._env():
            self._official_source("0.1.0")
            self._install("subswap")
            with mock.patch("corral.external_dependencies.subprocess.run") as probe:
                with mock.patch.object(
                    plugins, "_dependency_helper", side_effect=AssertionError("resolve must not probe")
                ):
                    resolved = plugins.resolve_command("quotas")
            probe.assert_not_called()
        self.assertEqual(resolved["version"], "0.1.0")

    def test_automatic_upgrade_respects_disable_while_waiting_for_lock(self) -> None:
        with self._env():
            self._official_source("0.1.0")
            self._install("subswap")
            self._official_source("0.2.0")

            @contextmanager
            def disable_before_lock(_root: Path, _name: str):
                plugins.set_plugin_enabled("subswap", enabled=False, sync_skills=False)
                yield True

            with mock.patch.object(plugins, "_official_upgrade_lock", side_effect=disable_before_lock):
                self.assertIsNone(self._resolve("quotas"))
            self.assertFalse(self._installed_manifest()["enabled"])
            self.assertEqual(self._installed_manifest()["version"], "0.1.0")

    def test_resolve_command_ignores_disabled_install(self) -> None:
        with self._env():
            self._official_source("0.1.0")
            self._install("subswap")
            plugins.set_plugin_enabled("subswap", enabled=False, sync_skills=False)
            self._official_source("0.2.0")
            self.assertIsNone(self._resolve("quotas"))
            self.assertEqual(self._installed_manifest()["version"], "0.1.0")

    def test_resolve_command_ignores_third_party_same_name(self) -> None:
        self.xdg = self.base / "xdg-third-party"
        with self._env():
            local_src = _write_plugin(self.base / "checkout", name="subswap", version="9.9.9", commands=["quotas"])
            self._install(local_src)
            self._official_source("0.3.0")
            resolved = self._resolve("quotas")
            self.assertEqual(resolved["version"], "9.9.9")
            self.assertEqual(self._installed_manifest()["version"], "9.9.9")

    def test_resolve_command_never_downgrades_newer_install(self) -> None:
        with self._env():
            self._official_source("0.5.0")
            self._install("subswap")
            self._official_source("0.4.0")
            resolved = self._resolve("quotas")
            self.assertEqual(resolved["version"], "0.5.0")

    def test_editable_official_install_is_never_replaced(self) -> None:
        with self._env():
            src = _write_plugin(self.base / "checkout", name="subswap", version="0.1.0", commands=["quotas"])
            plugins.install_plugin(str(src), editable=True, sync_skills=False)
            self._official_source("0.9.0")
            resolved = self._resolve("quotas")
            self.assertEqual(resolved["version"], "0.1.0")

    def test_failed_upgrade_keeps_old_install_and_retries_next_process(self) -> None:
        with self._env():
            self._official_source("0.1.0")
            self._install("subswap")
            self._official_source("0.2.0")
            with mock.patch.object(plugins, "install_plugin", side_effect=RuntimeError("staging failed")):
                first = self._resolve("quotas")
                second = self._resolve("quotas")
            self.assertEqual(first["version"], "0.1.0")
            self.assertEqual(second["version"], "0.1.0")
            self.assertEqual(self._installed_manifest()["version"], "0.1.0")
            # A fresh Corral process retries instead of remembering the failure forever.
            plugins._AUTO_UPGRADE_ATTEMPTED.clear()
            retried = self._resolve("quotas")
            self.assertEqual(retried["version"], "0.2.0")
            self.assertEqual(self._installed_manifest()["version"], "0.2.0")

    def _seed_marker(self) -> None:
        self.p_root.mkdir(parents=True, exist_ok=True)
        (self.p_root / ".defaults-seeded.json").write_text(
            json.dumps({"schema_version": 1, "seeded": sorted(plugins.OFFICIAL_PLUGINS), "updated_at": ""}),
            encoding="utf-8",
        )

    def test_ensure_default_upgrades_seeded_enabled_install(self) -> None:
        with self._env():
            self._official_source("0.1.0")
            self._install("subswap")
            self._seed_marker()
            self._official_source("0.1.1")
            with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
                seeded = plugins.ensure_default_official_plugins(sync_skills=False)
            self.assertEqual(seeded["upgraded"], ["subswap"])
            self.assertEqual(seeded["errors"], [])
            self.assertEqual(self._installed_manifest()["version"], "0.1.1")
            self.assertTrue(self._installed_manifest()["enabled"])

    def test_ensure_default_leaves_disabled_install_alone(self) -> None:
        with self._env():
            self._official_source("0.1.0")
            self._install("subswap")
            plugins.set_plugin_enabled("subswap", enabled=False, sync_skills=False)
            self._seed_marker()
            self._official_source("0.2.0")
            with mock.patch.object(plugins, "_dependency_helper", return_value=self.helper):
                seeded = plugins.ensure_default_official_plugins(sync_skills=False)
            self.assertEqual(seeded["upgraded"], [])
            self.assertEqual(self._installed_manifest()["version"], "0.1.0")
            self.assertFalse(self._installed_manifest()["enabled"])


if __name__ == "__main__":
    unittest.main()
