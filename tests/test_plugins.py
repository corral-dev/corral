"""Tests for the external executable plugin runtime, Core contracts, and Wave 1 workflow plugin."""

from __future__ import annotations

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
) -> Path:
    pdir = root / name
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


if __name__ == "__main__":
    unittest.main()
