"""Tests for the external executable plugin runtime, Core contracts, and Wave 1 workflow plugin."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from corral import agent_api, plugins, reclaim, state_contracts
from corral.cli_contract import EXIT_CONFLICT, EXIT_NOT_FOUND, EXIT_OK, EXIT_USAGE
from corral.remote.service import RemoteService
from corral.store import SessionStore


def _write_dummy_plugin(
    root: Path,
    *,
    name: str = "demo",
    commands: list[str] | None = None,
    entrypoint_rel: str = "bin/corral-demo",
    script_body: str | None = None,
    describe_commands: list[dict] | None = None,
    hide_prefixes: list[str] | None = None,
    remote_namespaces: list[str] | None = None,
    dir_name: str | None = None,
) -> Path:
    pdir = root / (dir_name or name)
    pdir.mkdir(parents=True, exist_ok=True)
    ep = pdir / entrypoint_rel
    ep.parent.mkdir(parents=True, exist_ok=True)
    body = script_body or (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'env': {\n"
        "    'CORRAL_PLUGIN_NAME': os.environ.get('CORRAL_PLUGIN_NAME'),\n"
        "    'CORRAL_STATE_DIR': os.environ.get('CORRAL_STATE_DIR'),\n"
        "    'CORRAL_ACTIVE_RUNTIMES': os.environ.get('CORRAL_ACTIVE_RUNTIMES'),\n"
        "}}))\n"
    )
    ep.write_text(body, encoding="utf-8")
    os.chmod(ep, 0o755)
    manifest: dict = {
        "schema_version": 1,
        "name": name,
        "version": "0.1.0",
        "description": f"Demo plugin {name}",
        "core_api": ">=1.0,<2.0",
        "runtime": "executable",
        "commands": commands or [name],
        "entrypoint": entrypoint_rel,
        "session_hide_prefixes": hide_prefixes or [],
        "remote_namespaces": remote_namespaces or [],
    }
    if describe_commands is not None:
        (pdir / "describe.json").write_text(json.dumps({"commands": describe_commands}), encoding="utf-8")
        manifest["describe_file"] = "describe.json"
    (pdir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return pdir


class PluginManifestAndIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.xdg = Path(self.tmp.name) / "xdg"
        self.src = Path(self.tmp.name) / "src"
        self.src.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_console_script_discovery_uses_tomli_when_tomllib_is_unavailable(self) -> None:
        pyproject = self.src / "pyproject.toml"
        pyproject.write_text('[project.scripts]\nworkflow = "corral_workflow.cli:main"\n', encoding="utf-8")
        parser = SimpleNamespace(
            loads=mock.Mock(return_value={"project": {"scripts": {"workflow": "corral_workflow.cli:main"}}})
        )
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": parser}):
            self.assertEqual(plugins._discover_console_script(self.src), "corral_workflow.cli:main")
        parser.loads.assert_called_once_with(pyproject.read_text(encoding="utf-8"))

    def test_manifest_validation_rejects_bad_schema_traversal_and_reserved_commands(self) -> None:
        pdir = self.src / "bad"
        pdir.mkdir()
        (pdir / "ep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(pdir / "ep", 0o755)

        with self.assertRaises(plugins.PluginError):
            plugins.validate_manifest({"schema_version": 99}, pdir)

        with self.assertRaises(plugins.PluginError):
            plugins.validate_manifest(
                {
                    "schema_version": 1,
                    "name": "Bad_Name",
                    "version": "1.0",
                    "commands": ["bad"],
                    "entrypoint": "ep",
                },
                pdir,
            )

        with self.assertRaises(plugins.PluginError):
            plugins.validate_manifest(
                {
                    "schema_version": 1,
                    "name": "good",
                    "version": "1.0",
                    "commands": ["good"],
                    "entrypoint": "../../etc/passwd",
                },
                pdir,
            )

        with self.assertRaises(plugins.PluginError) as ctx:
            plugins.validate_manifest(
                {
                    "schema_version": 1,
                    "name": "shadow",
                    "version": "1.0",
                    "commands": ["list"],
                    "entrypoint": "ep",
                },
                pdir,
            )
        self.assertEqual(ctx.exception.exit_code, EXIT_CONFLICT)

    def test_command_collision_and_corrupt_index_fallback(self) -> None:
        p1 = _write_dummy_plugin(self.src, name="alpha", commands=["sharedcmd"])
        p2 = _write_dummy_plugin(self.src, name="beta", commands=["sharedcmd"])
        with mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(self.xdg), "CORRAL_SKILL_SYNC_BACKEND": "none"},
            clear=False,
        ):
            plugins.install_plugin(str(p1))
            with self.assertRaises(plugins.PluginError) as ctx:
                plugins.install_plugin(str(p2))
            self.assertEqual(ctx.exception.exit_code, EXIT_CONFLICT)

            # Corrupt index.json -> load_index falls back to scanning plugin.json
            idx_path = plugins.plugins_dir() / "index.json"
            idx_path.write_text("{corrupt json", encoding="utf-8")
            resolved = plugins.resolve_command("sharedcmd")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["name"], "alpha")

    def test_python_environment_keeps_its_absolute_path_through_activation(self) -> None:
        source = _write_dummy_plugin(self.src, name="demo")
        manifest_path = source / "plugin.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["runtime"] = "python-venv"
        manifest["skills_dir"] = "skills"
        skill = source / "skills" / "demo"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# Demo")
        skill.chmod(0o555)
        manifest_path.write_text(json.dumps(manifest))
        (source / "pyproject.toml").write_text('[project.scripts]\ncorral-demo = "demo:main"\n')
        root = Path(self.tmp.name) / "installed"

        def provision(directory, build_source, **_kwargs) -> None:
            self.assertNotEqual(build_source, source)
            (build_source / "build-marker").touch()
            bin_dir = directory / "bin"
            bin_dir.mkdir()
            python = bin_dir / "python"
            python.symlink_to(sys.executable)
            console = bin_dir / "corral-demo"
            console.write_text(f"#!{python}\nprint('plugin-ready')\n")
            console.chmod(0o755)

        with mock.patch.object(plugins, "_provision_isolated_venv", side_effect=provision):
            plugins.install_plugin(str(source), sync_skills=False, root=root)
            entrypoint = root / "demo" / "bin" / "corral-demo"
            first_env = (root / "demo" / ".venv").resolve()
            self.assertEqual(subprocess.check_output([entrypoint], text=True).strip(), "plugin-ready")
            self.assertTrue((root / "demo" / "skills" / "demo").stat().st_mode & 0o200)
            self.assertFalse(skill.stat().st_mode & 0o200)
            plugins.upgrade_plugin("demo", sync_skills=False, root=root)
            next_env = (root / "demo" / ".venv").resolve()
            self.assertNotEqual(first_env, next_env)
            self.assertFalse(first_env.exists())
            self.assertEqual(subprocess.check_output([entrypoint], text=True).strip(), "plugin-ready")
            with mock.patch.object(plugins, "rebuild_index", side_effect=RuntimeError("cannot publish index")):
                with self.assertRaisesRegex(RuntimeError, "cannot publish index"):
                    plugins.upgrade_plugin("demo", sync_skills=False, root=root)
            self.assertEqual((root / "demo" / ".venv").resolve(), next_env)
            self.assertEqual(list((root / ".venvs").resolve().iterdir()), [next_env])
            plugins.remove_plugin("demo", sync_skills=False, root=root)
            self.assertFalse(next_env.exists())
            self.assertFalse((source / "build-marker").exists())

    def test_lifecycle_enable_disable_remove_doctor_and_purge_state(self) -> None:
        p1 = _write_dummy_plugin(
            self.src,
            name="demo",
            commands=["demo", "dm"],
            describe_commands=[{"name": "demo run", "help": "Run demo", "risk": "read", "args": []}],
            remote_namespaces=["demo."],
        )
        with mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(self.xdg), "CORRAL_SKILL_SYNC_BACKEND": "none"},
            clear=False,
        ):
            dry = plugins.install_plugin(str(p1), dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertFalse((plugins.plugins_dir() / "demo").exists())

            res = plugins.install_plugin(str(p1))
            self.assertEqual(res["name"], "demo")
            self.assertEqual(plugins.remote_capabilities()["demo"]["namespaces"], ["demo."])

            plugins.set_plugin_enabled("demo", enabled=False)
            self.assertIsNone(plugins.resolve_command("demo"))
            self.assertEqual(plugins.remote_capabilities(), {})

            plugins.set_plugin_enabled("demo", enabled=True)
            self.assertIsNotNone(plugins.resolve_command("dm"))

            doc = plugins.doctor_plugins(fix=True)
            self.assertTrue(doc["healthy"])
            self.assertTrue(doc["index_exists"])

            state_contracts.register_hidden_session(session_key="codex:h1", owner="demo")
            plugins.remove_plugin("demo", purge_state=True)
            self.assertIsNone(plugins.resolve_command("demo"))
            self.assertEqual(state_contracts.list_hidden_sessions(owner="demo"), [])


class CoreContractsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.xdg = Path(self.tmp.name) / "xdg"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hidden_sessions_contract_filters_store_and_agent_api(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(self.xdg), "CORRAL_SKILL_SYNC_BACKEND": "none"},
            clear=False,
        ):
            state_contracts.register_hidden_session(
                session_key="codex:hidden-db",
                owner="workflow",
                keepalive_name="corral-wf-hidden",
                group_id="wf_1",
            )
            normal = {"source": "codex", "id": "human-1", "title": "Normal", "first_user_msg": "Hello", "mtime": 200.0}
            by_db = {"source": "codex", "id": "hidden-db", "title": "Child", "first_user_msg": "Work", "mtime": 199.0}
            by_prefix = {
                "source": "claude",
                "id": "hidden-prefix",
                "title": "Child 2",
                "first_user_msg": "[corral-wf:wf_1:s2]\nRun step",
                "mtime": 198.0,
            }

            store = SessionStore(50)
            filtered = store._drop_tombstoned_sessions({"codex": [normal, by_db], "claude": [by_prefix]})
            self.assertEqual([s["id"] for s in filtered["codex"]], ["human-1"])
            self.assertEqual(filtered["claude"], [])

            fake_codex = SimpleNamespace(id="codex", display_name="Codex", scan=lambda limit: [normal, by_db])
            fake_claude = SimpleNamespace(id="claude", display_name="Claude", scan=lambda limit: [by_prefix])

            class _FakeReg:
                def __iter__(self):
                    return iter([fake_codex, fake_claude])

                def get(self, rid):
                    return fake_codex if rid == "codex" else fake_claude

            args_def = SimpleNamespace(
                since=None,
                until=None,
                compact=False,
                format="json",
                top=None,
                fields=None,
                runtime=None,
                limit=50,
                fresh=True,
                status=None,
                cwd=None,
                live=False,
                keepalive=False,
                out=None,
                include_hidden=False,
                include_workflow=False,
            )
            with (
                mock.patch.object(
                    agent_api,
                    "_list_scan",
                    return_value=(
                        {"codex": [normal, by_db], "claude": [by_prefix]},
                        {},
                        {"scan_source": "local", "index_age_s": None},
                    ),
                ),
                mock.patch.object(agent_api.liveness, "annotate"),
                mock.patch.object(agent_api, "_attach_attention"),
                mock.patch.object(agent_api.titles, "load_cache", return_value={}),
                mock.patch.object(
                    agent_api,
                    "session_payload",
                    side_effect=lambda s, c, r, f=None: {"id": s["id"], "runtime": r.id},
                ),
            ):
                res = agent_api.cmd_list(args_def, _FakeReg())
                self.assertEqual([s["id"] for s in res["data"]["sessions"]], ["human-1"])
                self.assertEqual(res["data"]["hidden_sessions"], 2)
                self.assertEqual(res["data"]["hidden_workflow_sessions"], 2)

                args_inc = SimpleNamespace(**{**args_def.__dict__, "include_hidden": True})
                res_all = agent_api.cmd_list(args_inc, _FakeReg())
                self.assertEqual(len(res_all["data"]["sessions"]), 3)
                self.assertEqual(res_all["data"]["hidden_sessions"], 0)

    def test_host_leases_protect_reclaim_and_fail_closed_when_corrupt(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(self.xdg), "CORRAL_SKILL_SYNC_BACKEND": "none"},
            clear=False,
        ):
            now = time.time()
            self.assertEqual(state_contracts.active_leased_hosts(now=now), set())

            state_contracts.acquire_host_lease(
                owner="workflow",
                lease_id="wf1:s1",
                keepalive_name="corral-leased-pane",
                pid=os.getpid(),
                ttl_seconds=120.0,
            )
            self.assertEqual(state_contracts.active_leased_hosts(now=now), {"corral-leased-pane"})

            with (
                mock.patch("corral.attention.AttentionStore.busy_pairs", return_value=set()),
                mock.patch("corral.attention.AttentionStore.waiting_pairs", return_value=set()),
                mock.patch("corral.embed.live_host_viewer_names", return_value=set()),
                mock.patch("corral.split_layout.pinned_keys_effective", return_value=set()),
                mock.patch("corral.control_store.RunStore.active_hosts", return_value=set()),
                mock.patch("corral.reclaim._background_state", return_value=reclaim.BackgroundState(frozenset(), {})),
                mock.patch("corral.reclaim.memory_pressure", return_value=False),
            ):
                ctx = reclaim._build_context(now, [], {})
                self.assertIsNotNone(ctx)
                self.assertIn("corral-leased-pane", ctx.viewed)

            state_contracts.release_host_lease(owner="workflow", lease_id="wf1:s1")
            self.assertEqual(state_contracts.active_leased_hosts(now=now), set())

            # Corrupt DB -> fail closed (returns None, blocking reclaim pass)
            db_path = state_contracts.host_leases_db_path()
            db_path.write_bytes(b"not a sqlite db")
            self.assertIsNone(state_contracts.active_leased_hosts(now=now))
            self.assertEqual(
                reclaim._unreadable_context_source(set(), set(), set(), set(), set(), None),
                "host_leases",
            )


class EndToEndWorkflowPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.xdg = Path(self.tmp.name) / "xdg"
        self.cli_root = Path(__file__).resolve().parent.parent
        self.wf_plugin_src = self.cli_root / "plugins" / "workflow"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_corral(
        self,
        *args: str,
        extra_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(self.xdg)
        env["CORRAL_PLUGIN_NO_EXEC"] = "1"
        env["CORRAL_SKILL_SYNC_BACKEND"] = "none"
        env["CORRAL_WORKFLOW_ROOT"] = str(self.xdg / "corral" / "workflows")
        src_dir = str(self.cli_root / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        if extra_path is not None:
            env["PATH"] = str(extra_path) + os.pathsep + env.get("PATH", "")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-m", "corral", *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_uninstalled_official_hint_install_dispatch_describe_and_path_fallback(self) -> None:
        # 1. Calling workflow before install yields clear structured install hint
        miss = self._run_corral("workflow", "catalog", "--json")
        self.assertEqual(miss.returncode, EXIT_NOT_FOUND)
        miss_env = json.loads(miss.stdout)
        self.assertFalse(miss_env["ok"])
        self.assertEqual(miss_env["error"]["code"], "plugin_not_installed")
        self.assertTrue(any("plugin install workflow" in cmd for cmd in miss_env["error"]["next_commands"]))

        # 2. Install editable workflow plugin via CLI
        inst = self._run_corral("plugin", "install", "--editable", str(self.wf_plugin_src), "--json")
        self.assertEqual(inst.returncode, EXIT_OK, inst.stderr or inst.stdout)
        inst_env = json.loads(inst.stdout)
        self.assertTrue(inst_env["ok"])
        self.assertEqual(inst_env["data"]["name"], "workflow")

        # 3. `corral describe` & `corral describe workflow` & `corral describe workflow run` read describe.json
        desc_all = self._run_corral("describe", "--json")
        self.assertEqual(desc_all.returncode, EXIT_OK, desc_all.stderr)
        desc_all_data = json.loads(desc_all.stdout)["data"]
        self.assertTrue(any(p["name"] == "workflow" for p in desc_all_data["plugins"]))

        desc_wf = self._run_corral("describe", "workflow", "--json")
        self.assertEqual(desc_wf.returncode, EXIT_OK, desc_wf.stderr)
        wf_cmds = json.loads(desc_wf.stdout)["data"]["commands"]
        self.assertTrue(any(c["name"] == "workflow run" for c in wf_cmds))

        desc_leaf = self._run_corral("describe", "wf", "run", "--json")
        self.assertEqual(desc_leaf.returncode, EXIT_OK, desc_leaf.stderr)
        self.assertEqual(json.loads(desc_leaf.stdout)["data"]["name"], "workflow run")

        # 4. Dispatch `corral workflow catalog --compact` & `corral wf list --json`
        cat = self._run_corral("workflow", "catalog", "--compact")
        self.assertEqual(cat.returncode, EXIT_OK, cat.stderr or cat.stdout)
        cat_env = json.loads(cat.stdout)
        self.assertTrue(cat_env["ok"])
        self.assertIn("profiles", cat_env["data"])
        self.assertIn("targets", cat_env["data"])

        wfls = self._run_corral("wf", "list", "--json")
        self.assertEqual(wfls.returncode, EXIT_OK, wfls.stderr or wfls.stdout)
        self.assertTrue(json.loads(wfls.stdout)["ok"])

        # 5. Remote hello capabilities expose installed plugin namespace
        with mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": str(self.xdg), "CORRAL_SKILL_SYNC_BACKEND": "none"},
            clear=False,
        ):
            caps = RemoteService._remote_plugin_capabilities(SimpleNamespace())
            self.assertEqual(caps["workflow"]["namespaces"], ["workflow."])

        # 6. PATH fallback for `corral-<cmd>` executables
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        ext_bin = bin_dir / "corral-echoext"
        ext_bin.write_text(
            f"#!{sys.executable}\nimport json, sys\nprint(json.dumps({{'ext': sys.argv[1:]}}))\n",
            encoding="utf-8",
        )
        os.chmod(ext_bin, 0o755)
        ext = self._run_corral("echoext", "--hello", "world", extra_path=bin_dir)
        self.assertEqual(ext.returncode, EXIT_OK, ext.stderr)
        self.assertEqual(json.loads(ext.stdout)["ext"], ["--hello", "world"])

        # 7. Internal CLI lease + hidden session contract
        lacq = self._run_corral(
            "internal", "lease", "acquire",
            "--owner", "ext", "--lease-id", "l1", "--keepalive", "tmux-p1",
        )
        self.assertEqual(lacq.returncode, EXIT_OK, lacq.stderr)
        lrel = self._run_corral("internal", "lease", "release", "--owner", "ext", "--lease-id", "l1")
        self.assertEqual(lrel.returncode, EXIT_OK, lrel.stderr)

        # 8. Core upgrade simulation: even if a fresh Core venv runs with same XDG_CONFIG_HOME,
        # plugin persists cleanly without reinstall.
        ls = self._run_corral("plugin", "list", "--format", "tsv")
        self.assertEqual(ls.returncode, EXIT_OK)
        self.assertIn("workflow\t0.1.0\ttrue\tworkflow,wf", ls.stdout)
        _ = sqlite3  # keep sqlite3 imported check cleanly used if needed
        _ = EXIT_USAGE


class DelegatedSkillSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.xdg = self.home / ".config"
        self.home.mkdir(parents=True, exist_ok=True)
        self.xdg.mkdir(parents=True, exist_ok=True)
        self.cli_root = Path(__file__).resolve().parent.parent
        self.wf_plugin_src = self.cli_root / "plugins" / "workflow"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(
        self,
        *args: str,
        path_override: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        env["XDG_CONFIG_HOME"] = str(self.xdg)
        env["AGENTSYNC_CONFIG_HOME"] = str(self.xdg / "agentsync")
        env["CORRAL_PLUGIN_NO_EXEC"] = "1"
        env["CORRAL_WORKFLOW_ROOT"] = str(self.xdg / "corral" / "workflows")
        src_dir = str(self.cli_root / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        if path_override is not None:
            env["PATH"] = path_override
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-m", "corral", *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_agentsync_backend_syncs_canonical_and_filtered_roots_and_reports_disabled(self) -> None:
        import shutil

        agentsync_bin = shutil.which("agentsync")
        if not agentsync_bin:
            self.skipTest("agentsync binary not installed on PATH")

        # Set up isolated canonical agentsync root: claude linked, codex filtered.
        canon_skills = self.xdg / "agentsync" / "skills"
        base_skill = canon_skills / "base"
        base_skill.mkdir(parents=True, exist_ok=True)
        (base_skill / "SKILL.md").write_text("---\nname: base\ndescription: base\n---\n", encoding="utf-8")
        (self.home / ".claude").mkdir(parents=True, exist_ok=True)
        (self.home / ".claude" / "skills").symlink_to(canon_skills)
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True, exist_ok=True)
        (codex_skills / "base").symlink_to(base_skill)
        (self.xdg / "agentsync" / "sync-policy.json").write_text(
            json.dumps({"version": 1, "skills": {"default": "allow", "targets": {"codex": {"deny": ["other"]}}}}),
            encoding="utf-8",
        )

        # Install plugin -> agentsync propagates corral-workflow into canonical + codex symlink.
        inst = self._run(
            "plugin",
            "install",
            "--editable",
            str(self.wf_plugin_src),
            "--json",
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "agentsync"},
        )
        self.assertEqual(inst.returncode, EXIT_OK, inst.stderr or inst.stdout)
        inst_data = json.loads(inst.stdout)["data"]
        self.assertEqual(inst_data["skill_sync"]["backend"], "agentsync")
        self.assertEqual(inst_data["skill_sync"]["status"], "applied")
        self.assertEqual(inst_data["skill_sync"]["mode"], "canonical")
        self.assertTrue((canon_skills / "corral-workflow" / "SKILL.md").is_file())
        self.assertTrue((codex_skills / "corral-workflow").is_symlink())

        # Disable plugin -> skill vanishes across runtimes and command returns plugin_disabled.
        dis = self._run(
            "plugin",
            "disable",
            "workflow",
            "--json",
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "agentsync"},
        )
        self.assertEqual(dis.returncode, EXIT_OK, dis.stderr or dis.stdout)
        dis_data = json.loads(dis.stdout)["data"]
        self.assertEqual(dis_data["skill_sync"]["status"], "applied")
        self.assertFalse((canon_skills / "corral-workflow").exists())
        self.assertFalse((codex_skills / "corral-workflow").exists())

        disabled_call = self._run("workflow", "catalog", "--json")
        self.assertEqual(disabled_call.returncode, EXIT_CONFLICT)
        disabled_env = json.loads(disabled_call.stdout)
        self.assertEqual(disabled_env["error"]["code"], "plugin_disabled")
        self.assertTrue(any("plugin enable workflow" in cmd for cmd in disabled_env["error"]["next_commands"]))

        # Enable restores skill; user-modified SKILL.md is protected on disable/remove.
        en = self._run(
            "plugin",
            "enable",
            "workflow",
            "--json",
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "agentsync"},
        )
        self.assertEqual(en.returncode, EXIT_OK, en.stderr or en.stdout)
        self.assertTrue((canon_skills / "corral-workflow" / "SKILL.md").is_file())
        self.assertTrue((codex_skills / "corral-workflow").is_symlink())

        (canon_skills / "corral-workflow" / "SKILL.md").write_text("user customized\n", encoding="utf-8")
        rm = self._run(
            "plugin",
            "remove",
            "workflow",
            "--json",
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "agentsync"},
        )
        self.assertEqual(rm.returncode, EXIT_OK, rm.stderr or rm.stdout)
        rm_sync = json.loads(rm.stdout)["data"]["skill_sync"]
        self.assertEqual(rm_sync["status"], "conflict")
        edited = (canon_skills / "corral-workflow" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(edited, "user customized\n")

    def test_skills_cli_fallback_and_none_backend(self) -> None:
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        log_file = Path(self.tmp.name) / "skills_calls.log"
        skills_shim = bin_dir / "skills"
        skills_shim.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        os.chmod(skills_shim, 0o755)

        src = Path(self.tmp.name) / "plugsrc"
        p = _write_dummy_plugin(src, name="demo", commands=["demo"])
        skills_folder = p / "skills" / "corral-demo"
        skills_folder.mkdir(parents=True)
        (skills_folder / "SKILL.md").write_text("---\nname: corral-demo\ndescription: d\n---\n", encoding="utf-8")
        mf = json.loads((p / "plugin.json").read_text(encoding="utf-8"))
        mf["skills_dir"] = "skills"
        (p / "plugin.json").write_text(json.dumps(mf), encoding="utf-8")

        # Only our shim dir + system minimal PATH (without agentsync) -> falls back to `skills`.
        inst = self._run(
            "plugin",
            "install",
            str(p),
            "--json",
            path_override=str(bin_dir),
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "skills"},
        )
        self.assertEqual(inst.returncode, EXIT_OK, inst.stderr or inst.stdout)
        sync_info = json.loads(inst.stdout)["data"]["skill_sync"]
        self.assertEqual(sync_info["backend"], "skills")
        self.assertEqual(sync_info["status"], "applied")

        dis = self._run(
            "plugin",
            "disable",
            "demo",
            "--json",
            path_override=str(bin_dir),
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "skills"},
        )
        self.assertEqual(dis.returncode, EXIT_OK)
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0][0], "add")
        self.assertIn("--global", calls[0])
        self.assertEqual(calls[1], ["remove", "corral-demo", "--global", "--yes"])

        # Missing backend -> graceful skip with hint.
        en_none = self._run(
            "plugin",
            "enable",
            "demo",
            "--json",
            path_override=str(Path(self.tmp.name) / "emptybin"),
            extra_env={"CORRAL_SKILL_SYNC_BACKEND": "auto"},
        )
        self.assertEqual(en_none.returncode, EXIT_OK)
        none_sync = json.loads(en_none.stdout)["data"]["skill_sync"]
        self.assertEqual(none_sync["backend"], "none")
        self.assertEqual(none_sync["status"], "skipped")
        self.assertIn("agentsync", none_sync["hint"])

    def test_list_plugins_filters_reserved_and_invalid_path_binaries(self) -> None:
        bin_dir = Path(self.tmp.name) / "path-ext"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in ("corral-tcc", "corral-flex", "corral-BadName", "corral-hello"):
            exe = bin_dir / name
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(exe, 0o755)

        listed = self._run("plugin", "list", "--json", path_override=str(bin_dir))
        self.assertEqual(listed.returncode, EXIT_OK, listed.stderr or listed.stdout)
        path_cmds = [item["command"] for item in json.loads(listed.stdout)["data"]["path_plugins"]]
        self.assertEqual(path_cmds, ["hello"])

    def test_official_a2a_default_install_dispatch_and_disable(self) -> None:
        a2a_src = Path(__file__).resolve().parents[1] / "plugins" / "a2a"
        self.assertTrue((a2a_src / "plugin.json").is_file())

        # Fresh or upgraded hosts retain the existing commands without a toggle.
        default = self._run("a2a", "status", "--json")
        self.assertEqual(default.returncode, EXIT_OK, default.stderr or default.stdout)
        self.assertIn("paused", json.loads(default.stdout)["data"])
        desc_default = self._run("describe", "send")
        self.assertEqual(desc_default.returncode, EXIT_OK, desc_default.stdout)
        self.assertEqual(json.loads(desc_default.stdout)["data"]["name"], "send")

        # Install editable a2a plugin and verify dispatch + describe.
        inst = self._run("plugin", "install", "--editable", str(a2a_src), "--no-skill-sync", "--json")
        self.assertEqual(inst.returncode, EXIT_OK, inst.stderr or inst.stdout)

        status = self._run("a2a", "status", "--compact")
        self.assertEqual(status.returncode, EXIT_OK, status.stderr or status.stdout)
        status_payload = json.loads(status.stdout)
        self.assertTrue(status_payload["ok"])
        self.assertIn("paused", status_payload["data"])

        desc = self._run("describe", "a2a")
        self.assertEqual(desc.returncode, EXIT_OK, desc.stderr or desc.stdout)
        desc_names = [c["name"] for c in json.loads(desc.stdout)["data"]["commands"]]
        self.assertIn("a2a status", desc_names)
        self.assertIn("send", desc_names)

        # Disable blocks dispatch cleanly.
        dis = self._run("plugin", "disable", "a2a", "--no-skill-sync", "--json")
        self.assertEqual(dis.returncode, EXIT_OK, dis.stderr or dis.stdout)
        blocked = self._run("a2a", "status")
        self.assertEqual(blocked.returncode, EXIT_CONFLICT)
        self.assertEqual(json.loads(blocked.stdout)["error"]["code"], "plugin_disabled")

        rm = self._run("plugin", "remove", "a2a", "--no-skill-sync", "--json")
        self.assertEqual(rm.returncode, EXIT_OK, rm.stderr or rm.stdout)

    def test_plugin_init_scaffold_install_dispatch_and_python_venv(self) -> None:
        exec_dir = Path(self.tmp.name) / "my-exec-plugin"
        inited = self._run(
            "plugin",
            "init",
            "mytool",
            "--dir",
            str(exec_dir),
            "--with-skill",
            "--with-rpc",
            "--json",
        )
        self.assertEqual(inited.returncode, EXIT_OK, inited.stderr or inited.stdout)
        init_data = json.loads(inited.stdout)["data"]
        self.assertEqual(init_data["name"], "mytool")
        self.assertTrue((exec_dir / "plugin.json").is_file())
        self.assertTrue((exec_dir / "skills" / "corral-mytool" / "SKILL.md").is_file())

        inst = self._run("plugin", "install", "--editable", str(exec_dir), "--no-skill-sync", "--json")
        self.assertEqual(inst.returncode, EXIT_OK, inst.stderr or inst.stdout)

        ran = self._run("mytool", "hello", "--flag")
        self.assertEqual(ran.returncode, EXIT_OK, ran.stderr or ran.stdout)
        ran_data = json.loads(ran.stdout)["data"]
        self.assertEqual(ran_data["plugin"], "mytool")
        self.assertEqual(ran_data["argv"], ["mytool", "hello", "--flag"])

        desc = self._run("describe", "mytool")
        self.assertEqual(desc.returncode, EXIT_OK, desc.stderr or desc.stdout)
        desc_data = json.loads(desc.stdout)["data"]
        desc_names = (
            [c["name"] for c in desc_data.get("commands", [])]
            if "commands" in desc_data
            else [desc_data.get("name")]
        )
        self.assertIn("mytool", desc_names)

        doc = self._run("plugin", "doctor", "--json")
        self.assertEqual(doc.returncode, EXIT_OK, doc.stderr or doc.stdout)
        self.assertTrue(json.loads(doc.stdout)["data"]["healthy"])

        # Also verify python-venv scaffolding layout and reserved-command rejection.
        venv_dir = Path(self.tmp.name) / "my-venv-plugin"
        venv_init = self._run(
            "plugin",
            "init",
            "pytool",
            "--dir",
            str(venv_dir),
            "--runtime",
            "python-venv",
            "--json",
        )
        self.assertEqual(venv_init.returncode, EXIT_OK, venv_init.stderr or venv_init.stdout)
        self.assertTrue((venv_dir / "pyproject.toml").is_file())
        self.assertTrue((venv_dir / "src" / "corral_pytool" / "cli.py").is_file())

        bad_cmd = self._run("plugin", "init", "badtool", "--command", "list", "--json")
        self.assertEqual(bad_cmd.returncode, EXIT_USAGE)

    def test_bootstrap_seeds_official_plugins_once_and_respects_disable_or_remove(self) -> None:
        # First bootstrap in empty XDG installs and enables all official plugins.
        boot1 = self._run("plugin", "bootstrap", "--no-skill-sync", "--json")
        self.assertEqual(boot1.returncode, EXIT_OK, boot1.stderr or boot1.stdout)
        boot1_data = json.loads(boot1.stdout)["data"]
        self.assertEqual(sorted(boot1_data["installed"]), sorted(plugins.OFFICIAL_PLUGINS))
        self.assertEqual(boot1_data["errors"], [])

        listed = json.loads(self._run("plugin", "list", "--json").stdout)["data"]["plugins"]
        by_name = {item["name"]: item for item in listed}
        for name in plugins.OFFICIAL_PLUGINS:
            self.assertIn(name, by_name)
            self.assertTrue(by_name[name]["enabled"])

        # User disables subswap and removes a2a; subsequent bootstrap must NOT resurrect them.
        self.assertEqual(
            self._run("plugin", "disable", "subswap", "--no-skill-sync", "--json").returncode,
            EXIT_OK,
        )
        self.assertEqual(
            self._run("plugin", "remove", "a2a", "--no-skill-sync", "--json").returncode,
            EXIT_OK,
        )

        boot2 = self._run("plugin", "bootstrap", "--no-skill-sync", "--json")
        self.assertEqual(boot2.returncode, EXIT_OK, boot2.stderr or boot2.stdout)
        boot2_data = json.loads(boot2.stdout)["data"]
        self.assertEqual(boot2_data["installed"], [])
        self.assertEqual(sorted(boot2_data["skipped_previously_seeded"]), sorted(plugins.OFFICIAL_PLUGINS))

        listed2 = json.loads(self._run("plugin", "list", "--json").stdout)["data"]["plugins"]
        by_name2 = {item["name"]: item for item in listed2}
        self.assertNotIn("a2a", by_name2)
        self.assertFalse(by_name2["subswap"]["enabled"])
        self.assertTrue(by_name2["workflow"]["enabled"])


class PluginLifecycleSafetyTests(unittest.TestCase):
    """Name containment and index coherence for lifecycle operations."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.xdg = self.base / "xdg"
        self.root = self.xdg / "corral" / "plugins"
        self.src = self.base / "src"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.xdg),
                "XDG_CACHE_HOME": str(self.base / "cache"),
                "XDG_STATE_HOME": str(self.base / "state"),
                "CORRAL_SKILL_SYNC_BACKEND": "none",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _install(self, name: str, commands: list[str]) -> None:
        source = _write_dummy_plugin(self.src, name=name, commands=commands)
        plugins.install_plugin(str(source), sync_skills=False, root=self.root)

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.update(
            {
                "XDG_CONFIG_HOME": str(self.xdg),
                "XDG_CACHE_HOME": str(self.base / "cache"),
                "XDG_STATE_HOME": str(self.base / "state"),
                "CORRAL_SKILL_SYNC_BACKEND": "none",
                "CORRAL_PLUGIN_NO_EXEC": "1",
            }
        )
        src_dir = str(Path(__file__).resolve().parent.parent / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return subprocess.run(
            [sys.executable, "-m", "corral", *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_lifecycle_rejects_traversal_absolute_and_dot_names(self) -> None:
        self._install("alpha", ["alphacmd"])
        traversal_victim = self.xdg / "corral" / "victim"
        traversal_victim.mkdir(parents=True)
        (traversal_victim / "keep.txt").write_text("keep", encoding="utf-8")
        absolute_victim = self.base / "abs-victim"
        absolute_victim.mkdir()
        (absolute_victim / "keep.txt").write_text("keep", encoding="utf-8")
        plugins_root = self.root.resolve()

        bad_names = ["../victim", str(absolute_victim), ".", "..", "alpha/../victim", "", "alpha\n"]
        for bad in bad_names:
            with self.subTest(name=bad):
                with self.assertRaises(plugins.PluginError) as ctx:
                    plugins.remove_plugin(bad, sync_skills=False, root=self.root)
                self.assertEqual(ctx.exception.code, "invalid_name")
                self.assertEqual(ctx.exception.exit_code, EXIT_USAGE)
                self.assertTrue((traversal_victim / "keep.txt").is_file())
                self.assertTrue((absolute_victim / "keep.txt").is_file())
                self.assertTrue((plugins_root / "alpha").is_dir())

        with self.assertRaises(plugins.PluginError) as dry_ctx:
            plugins.remove_plugin("../victim", dry_run=True, sync_skills=False, root=self.root)
        self.assertEqual(dry_ctx.exception.code, "invalid_name")
        self.assertTrue((traversal_victim / "keep.txt").is_file())

        with self.assertRaises(plugins.PluginError) as toggle_ctx:
            plugins.set_plugin_enabled("../victim", enabled=False, root=self.root)
        self.assertEqual(toggle_ctx.exception.code, "invalid_name")
        self.assertTrue((traversal_victim / "keep.txt").is_file())

        with self.assertRaises(plugins.PluginError) as upgrade_ctx:
            plugins.upgrade_plugin("alpha\n", dry_run=True, root=self.root)
        self.assertEqual(upgrade_ctx.exception.code, "invalid_name")
        self.assertTrue((plugins_root / "alpha").is_dir())

        # Legitimate removal still works and publishes a coherent index.
        res = plugins.remove_plugin("alpha", sync_skills=False, root=self.root)
        self.assertEqual(res["name"], "alpha")
        self.assertFalse((plugins_root / "alpha").exists())
        self.assertNotIn("alpha", plugins.load_index(self.root)["plugins"])

    def test_lifecycle_refuses_symlinked_plugin_directory(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        self.root.mkdir(parents=True, exist_ok=True)
        link = self.root / "linked"
        link.symlink_to(outside, target_is_directory=True)

        for operation in (
            lambda: plugins.remove_plugin("linked", sync_skills=False, root=self.root),
            lambda: plugins.set_plugin_enabled("linked", enabled=False, root=self.root),
        ):
            with self.assertRaises(plugins.PluginError) as ctx:
                operation()
            self.assertEqual(ctx.exception.code, "unsafe_plugin_path")
        self.assertTrue(link.is_symlink())
        self.assertTrue((outside / "keep.txt").is_file())

    def test_invalid_sibling_manifest_does_not_block_remove_or_toggle(self) -> None:
        self._install("alpha", ["alphacmd"])
        self._install("beta", ["betacmd"])
        broken = self.root / "broken"
        broken.mkdir(parents=True)
        (broken / "plugin.json").write_text('{"schema_version": 99}', encoding="utf-8")

        res = plugins.remove_plugin("alpha", sync_skills=False, root=self.root)
        self.assertEqual(res["name"], "alpha")
        index = plugins.load_index(self.root)
        self.assertNotIn("alpha", index["plugins"])
        self.assertIn("beta", index["plugins"])
        self.assertNotIn("alphacmd", index["commands"])
        self.assertEqual([entry["dir"] for entry in index["invalid"]], [str(broken)])
        self.assertIsNone(plugins.resolve_command("alphacmd", root=self.root))
        self.assertEqual(plugins.resolve_command("betacmd", root=self.root)["name"], "beta")

        plugins.set_plugin_enabled("beta", enabled=False, root=self.root)
        index = plugins.load_index(self.root)
        self.assertFalse(index["plugins"]["beta"]["enabled"])
        self.assertIsNone(plugins.resolve_command("betacmd", root=self.root))
        plugins.set_plugin_enabled("beta", enabled=True, root=self.root)

        listed = plugins.list_plugins(root=self.root)
        by_name = {item["name"]: item for item in listed["plugins"]}
        self.assertEqual(by_name["broken"]["status"], "invalid_manifest")
        self.assertFalse(by_name["broken"]["enabled"])
        self.assertTrue(by_name["broken"]["issue"])
        self.assertEqual(by_name["beta"]["status"], "ready")

        doc = plugins.doctor_plugins(fix=True, root=self.root)
        self.assertFalse(doc["healthy"])
        self.assertTrue(doc["index_rebuilt"])
        self.assertTrue(doc["index_exists"])
        checks = {check["name"]: check for check in doc["checks"]}
        self.assertFalse(checks["broken"]["ok"])
        self.assertTrue(checks["beta"]["ok"])
        index = plugins.load_index(self.root)
        self.assertIn("beta", index["plugins"])
        self.assertEqual([entry["dir"] for entry in index["invalid"]], [str(broken)])

    def test_remove_and_toggle_restore_state_when_index_publication_fails(self) -> None:
        self._install("alpha", ["alphacmd"])

        with mock.patch.object(plugins, "rebuild_index", side_effect=RuntimeError("cannot publish index")):
            with self.assertRaisesRegex(RuntimeError, "cannot publish index"):
                plugins.remove_plugin("alpha", sync_skills=False, root=self.root)
        self.assertTrue((self.root / "alpha" / "plugin.json").is_file())
        self.assertIn("alpha", plugins.load_index(self.root)["plugins"])

        with mock.patch.object(plugins, "rebuild_index", side_effect=RuntimeError("cannot publish index")):
            with self.assertRaisesRegex(RuntimeError, "cannot publish index"):
                plugins.set_plugin_enabled("alpha", enabled=False, root=self.root)
        manifest = json.loads((self.root / "alpha" / "plugin.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["enabled"])
        self.assertTrue(plugins.load_index(self.root)["plugins"]["alpha"]["enabled"])

    def test_corrupted_entrypoint_dispatch_returns_structured_error(self) -> None:
        self._install("demo", ["demo"])
        (self.root / "demo" / "bin" / "corral-demo").unlink()

        result = self._run_cli("demo", "--json")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_entrypoint")
        self.assertTrue(any("plugin doctor --fix" in cmd for cmd in payload["error"]["next_commands"]))

    def test_interactive_dispatch_failure_prints_message_without_traceback(self) -> None:
        from corral import bootstrap

        self._install("demo", ["demo"])
        (self.root / "demo" / "bin" / "corral-demo").unlink()
        plugin = plugins.resolve_command("demo", root=self.root)
        self.assertIsNotNone(plugin)
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.object(sys, "argv", ["corral", "demo"]),
            mock.patch.object(sys, "stdout", fake_stdout),
            mock.patch.object(plugins, "resolve_command", return_value=plugin),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            with self.assertRaises(SystemExit) as ctx:
                bootstrap.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("not executable", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class PluginConflictIsolationTests(unittest.TestCase):
    """Command-conflict isolation, explicit rejection, and removal transaction order."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.xdg = self.base / "xdg"
        self.root = self.xdg / "corral" / "plugins"
        self.src = self.base / "src"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.xdg),
                "XDG_CACHE_HOME": str(self.base / "cache"),
                "XDG_STATE_HOME": str(self.base / "state"),
                "CORRAL_SKILL_SYNC_BACKEND": "none",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _install(self, name: str, commands: list[str]) -> None:
        source = _write_dummy_plugin(self.src, name=name, commands=commands)
        plugins.install_plugin(str(source), sync_skills=False, root=self.root)

    def _drop(self, name: str, commands: list[str], *, dir_name: str | None = None) -> Path:
        return _write_dummy_plugin(self.root, name=name, commands=commands, dir_name=dir_name)

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.update(
            {
                "XDG_CONFIG_HOME": str(self.xdg),
                "XDG_CACHE_HOME": str(self.base / "cache"),
                "XDG_STATE_HOME": str(self.base / "state"),
                "CORRAL_SKILL_SYNC_BACKEND": "none",
                "CORRAL_PLUGIN_NO_EXEC": "1",
            }
        )
        src_dir = str(Path(__file__).resolve().parent.parent / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return subprocess.run(
            [sys.executable, "-m", "corral", *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_conflicting_sibling_is_isolated_without_blocking_unrelated_lifecycle(self) -> None:
        self._install("alpha", ["sharedcmd"])
        self._install("beta", ["betacmd"])
        alpha_entry = json.dumps(plugins.load_index(self.root)["plugins"]["alpha"], sort_keys=True)
        alpha_manifest = (self.root / "alpha" / "plugin.json").read_bytes()

        dropped = self._drop("bad", ["sharedcmd", "badcmd"])
        dropped_manifest = (dropped / "plugin.json").read_bytes()

        res = plugins.remove_plugin("beta", sync_skills=False, root=self.root)
        self.assertEqual(res["name"], "beta")

        index = plugins.load_index(self.root)
        self.assertNotIn("beta", index["plugins"])
        self.assertEqual(index["commands"], {"sharedcmd": "alpha"})
        self.assertEqual(json.dumps(index["plugins"]["alpha"], sort_keys=True), alpha_entry)
        self.assertEqual(plugins.resolve_command("sharedcmd", root=self.root)["name"], "alpha")
        self.assertIsNone(plugins.resolve_command("betacmd", root=self.root))
        self.assertIsNone(plugins.resolve_command("badcmd", root=self.root))

        self.assertEqual(len(index["invalid"]), 1)
        conflict = index["invalid"][0]
        self.assertEqual(conflict["name"], "bad")
        self.assertEqual(conflict["reason"], "command_conflict")
        self.assertEqual(conflict["command"], "sharedcmd")
        self.assertEqual(conflict["owner"], "alpha")
        self.assertEqual(conflict["state"], "conflict")
        self.assertEqual(conflict["dir"], str(dropped.resolve()))
        self.assertIn("sharedcmd", conflict["error"])
        self.assertIn("alpha", conflict["error"])

        # No collateral mutation: the survivor and the isolated sibling are untouched.
        self.assertEqual((dropped / "plugin.json").read_bytes(), dropped_manifest)
        self.assertEqual((self.root / "alpha" / "plugin.json").read_bytes(), alpha_manifest)
        self.assertTrue((dropped / "bin" / "corral-demo").is_file())

        listed = {item["name"]: item for item in plugins.list_plugins(root=self.root)["plugins"]}
        self.assertEqual(listed["alpha"]["status"], "ready")
        self.assertNotIn("beta", listed)
        self.assertEqual(listed["bad"]["status"], "command_conflict")
        self.assertFalse(listed["bad"]["enabled"])
        self.assertIn("sharedcmd", listed["bad"]["issue"])
        self.assertIn("alpha", listed["bad"]["issue"])
        conflicted = plugins.resolve_conflicting_command("badcmd", root=self.root)
        self.assertIsNotNone(conflicted)
        self.assertEqual(conflicted["name"], "bad")
        self.assertIsNone(plugins.resolve_conflicting_command("betacmd", root=self.root))

    def test_isolated_claimant_never_inherits_a_vacated_command_without_approval(self) -> None:
        self._install("alpha", ["sharedcmd"])
        self._drop("bad", ["sharedcmd", "badcmd"])

        plugins.set_plugin_enabled("alpha", enabled=False, root=self.root)
        index = plugins.load_index(self.root)
        self.assertEqual(index["commands"], {})
        self.assertIsNone(plugins.resolve_command("sharedcmd", root=self.root))
        self.assertIsNone(plugins.resolve_command("badcmd", root=self.root))
        conflict = index["invalid"][0]
        self.assertEqual(conflict["name"], "bad")
        self.assertEqual(conflict["command"], "sharedcmd")
        self.assertEqual(conflict["owner"], "alpha")
        self.assertEqual(conflict["state"], "vacated")

        # Removing the previous owner does not hand its command to the dropped directory.
        plugins.remove_plugin("alpha", sync_skills=False, root=self.root)
        index = plugins.load_index(self.root)
        self.assertEqual(index["commands"], {})
        self.assertIsNone(plugins.resolve_command("sharedcmd", root=self.root))
        self.assertEqual([entry["name"] for entry in index["invalid"]], ["bad"])

        # An explicit enable is the approval path.
        plugins.set_plugin_enabled("bad", enabled=True, root=self.root)
        index = plugins.load_index(self.root)
        self.assertEqual(index["commands"], {"badcmd": "bad", "sharedcmd": "bad"})
        self.assertNotIn("invalid", index)
        self.assertEqual(plugins.resolve_command("sharedcmd", root=self.root)["name"], "bad")
        listed = {item["name"]: item for item in plugins.list_plugins(root=self.root)["plugins"]}
        self.assertEqual(listed["bad"]["status"], "ready")
        self.assertTrue(listed["bad"]["enabled"])

    def test_conflicting_directories_without_ownership_evidence_fail_closed(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._drop("aaa", ["sharedcmd"])
        self._drop("bbb", ["sharedcmd"])

        index = plugins.rebuild_index(self.root)
        self.assertEqual(index["commands"], {})
        self.assertIsNone(plugins.resolve_command("sharedcmd", root=self.root))
        conflicts = {entry["name"]: entry for entry in index["invalid"]}
        self.assertEqual(sorted(conflicts), ["aaa", "bbb"])
        self.assertEqual(conflicts["aaa"]["state"], "unresolved")
        self.assertEqual(plugins.resolve_conflicting_command("sharedcmd", root=self.root)["name"], "aaa")

        plugins.set_plugin_enabled("bbb", enabled=True, root=self.root)
        self.assertEqual(plugins.resolve_command("sharedcmd", root=self.root)["name"], "bbb")

    def test_install_and_enable_still_reject_conflicting_claims(self) -> None:
        self._install("alpha", ["sharedcmd"])
        self._drop("bad", ["sharedcmd"])
        plugins.rebuild_index(self.root)
        index_before = (self.root / "index.json").read_bytes()
        alpha_manifest = (self.root / "alpha" / "plugin.json").read_bytes()

        source = _write_dummy_plugin(self.src, name="gamma", commands=["sharedcmd"])
        with self.assertRaises(plugins.PluginError) as ctx:
            plugins.install_plugin(str(source), sync_skills=False, root=self.root)
        self.assertEqual(ctx.exception.code, "command_conflict")
        self.assertEqual(ctx.exception.exit_code, EXIT_CONFLICT)
        self.assertFalse((self.root / "gamma").exists())
        self.assertEqual((self.root / "index.json").read_bytes(), index_before)
        self.assertEqual((self.root / "alpha" / "plugin.json").read_bytes(), alpha_manifest)

        with self.assertRaises(plugins.PluginError) as enable_ctx:
            plugins.set_plugin_enabled("bad", enabled=True, root=self.root)
        self.assertEqual(enable_ctx.exception.code, "command_conflict")
        self.assertEqual((self.root / "index.json").read_bytes(), index_before)
        self.assertEqual((self.root / "alpha" / "plugin.json").read_bytes(), alpha_manifest)

        # An unrelated install still succeeds while the conflict exists.
        self._install("gamma", ["gammacmd"])
        index = plugins.load_index(self.root)
        self.assertEqual(index["commands"]["gammacmd"], "gamma")
        self.assertEqual(index["commands"]["sharedcmd"], "alpha")
        self.assertEqual([entry["name"] for entry in index["invalid"]], ["bad"])

    def test_doctor_reports_conflict_and_keeps_unrelated_plugins_usable(self) -> None:
        self._install("alpha", ["sharedcmd"])
        self._install("beta", ["betacmd"])
        dropped = self._drop("bad", ["sharedcmd"])
        dropped_manifest = (dropped / "plugin.json").read_bytes()

        doc = plugins.doctor_plugins(fix=True, root=self.root)
        self.assertFalse(doc["healthy"])
        self.assertTrue(doc["index_rebuilt"])
        self.assertTrue(doc["index_exists"])
        checks = {check["name"]: check for check in doc["checks"]}
        self.assertTrue(checks["alpha"]["ok"])
        self.assertTrue(checks["beta"]["ok"])
        self.assertFalse(checks["bad"]["ok"])
        self.assertIn("sharedcmd", checks["bad"]["issue"])
        self.assertIn("alpha", checks["bad"]["issue"])
        self.assertEqual(doc["repaired"], [])
        self.assertEqual((dropped / "plugin.json").read_bytes(), dropped_manifest)
        self.assertEqual(plugins.resolve_command("betacmd", root=self.root)["name"], "beta")
        self.assertEqual([entry["name"] for entry in plugins.load_index(self.root)["invalid"]], ["bad"])

        # Removing the isolated directory restores a healthy report.
        plugins.remove_plugin("bad", sync_skills=False, root=self.root)
        doc = plugins.doctor_plugins(fix=True, root=self.root)
        self.assertTrue(doc["healthy"])
        self.assertNotIn("invalid", plugins.load_index(self.root))

    def test_dispatch_reports_isolated_plugin_instead_of_unknown_command(self) -> None:
        self._install("alpha", ["sharedcmd"])
        self._drop("bad", ["sharedcmd", "badcmd"])
        plugins.rebuild_index(self.root)

        served = self._run_cli("sharedcmd")
        self.assertEqual(served.returncode, EXIT_OK, served.stderr)
        self.assertEqual(json.loads(served.stdout)["argv"], ["sharedcmd"])

        blocked = self._run_cli("badcmd", "--json")
        self.assertEqual(blocked.returncode, EXIT_CONFLICT)
        self.assertNotIn("Traceback", blocked.stderr)
        payload = json.loads(blocked.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "plugin_conflict")
        self.assertIn("bad", payload["error"]["message"])
        self.assertTrue(any("plugin remove bad" in cmd for cmd in payload["error"]["next_commands"]))

    def test_interactive_conflict_message_names_the_isolated_plugin(self) -> None:
        from corral import bootstrap

        self._install("alpha", ["sharedcmd"])
        self._drop("bad", ["sharedcmd", "badcmd"])
        plugins.rebuild_index(self.root)

        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.object(sys, "argv", ["corral", "badcmd"]),
            mock.patch.object(sys, "stdout", fake_stdout),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            with self.assertRaises(SystemExit) as ctx:
                bootstrap.main()
        self.assertEqual(ctx.exception.code, EXIT_CONFLICT)
        self.assertIn("isolated", stderr.getvalue())
        self.assertIn("plugin remove bad", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_duplicate_manifest_name_cannot_take_over_an_installed_plugin(self) -> None:
        self._install("alpha", ["sharedcmd"])
        alpha_entry = plugins.load_index(self.root)["plugins"]["alpha"]
        dropped = self._drop("alpha", ["sharedcmd"], dir_name="aaa-alpha")

        plugins.rebuild_index(self.root)
        index = plugins.load_index(self.root)
        self.assertEqual(index["plugins"]["alpha"]["plugin_dir"], alpha_entry["plugin_dir"])
        self.assertEqual(index["plugins"]["alpha"]["entrypoint"], alpha_entry["entrypoint"])
        self.assertEqual(index["commands"], {"sharedcmd": "alpha"})
        duplicate = [entry for entry in index["invalid"] if entry.get("reason") == "duplicate_name"]
        self.assertEqual([entry["dir"] for entry in duplicate], [str(dropped)])
        resolved = plugins.resolve_command("sharedcmd", root=self.root)
        self.assertEqual(resolved["entrypoint"], alpha_entry["entrypoint"])

    def test_remove_publishes_the_index_before_unsyncing_skills(self) -> None:
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        log_file = self.base / "skills_calls.log"
        skills_shim = bin_dir / "skills"
        skills_shim.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        os.chmod(skills_shim, 0o755)

        source = _write_dummy_plugin(self.src, name="demo", commands=["demo"])
        skill_dir = source / "skills" / "corral-demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: corral-demo\ndescription: d\n---\n", encoding="utf-8")
        manifest = json.loads((source / "plugin.json").read_text(encoding="utf-8"))
        manifest["skills_dir"] = "skills"
        (source / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        plugins.install_plugin(str(source), sync_skills=False, root=self.root)

        with mock.patch.dict(
            os.environ,
            {"PATH": str(bin_dir), "CORRAL_SKILL_SYNC_BACKEND": "skills"},
            clear=False,
        ):
            # A failed publication restores the plugin with its registrations intact.
            with mock.patch.object(plugins, "rebuild_index", side_effect=RuntimeError("cannot publish index")):
                with self.assertRaisesRegex(RuntimeError, "cannot publish index"):
                    plugins.remove_plugin("demo", root=self.root)
            self.assertTrue((self.root / "demo" / "plugin.json").is_file())
            self.assertFalse(log_file.exists())
            self.assertIn("demo", plugins.load_index(self.root)["plugins"])

            # On success the index is already coherent when skills are unsynced,
            # and skill names are read from the retired copy.
            published: list[dict] = []
            real_unsync = plugins.unsync_plugin_skills

            def _spy(name, skills_dir=None, *, dry_run=False):
                published.append(plugins.load_index(self.root))
                return real_unsync(name, skills_dir, dry_run=dry_run)

            with mock.patch.object(plugins, "unsync_plugin_skills", side_effect=_spy):
                res = plugins.remove_plugin("demo", root=self.root)

        self.assertTrue(published)
        self.assertNotIn("demo", published[0]["plugins"])
        self.assertNotIn("demo", plugins.load_index(self.root)["plugins"])
        self.assertEqual(res["skill_sync"]["backend"], "skills")
        self.assertEqual(res["skill_sync"]["status"], "applied")
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
        removes = [argv for argv in calls if argv[:1] == ["remove"]]
        self.assertEqual(len(removes), 1)
        self.assertIn("corral-demo", removes[0])


if __name__ == "__main__":
    unittest.main()
