"""Tests for remote ``plugin.*`` protocol, security boundaries, and TUI PluginsModal."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from textual.app import App, ComposeResult
from textual.widgets import ListView

from corral.remote import config as remote_config
from corral.remote import crypto, protocol
from corral.remote.plugins_hub import PluginHub
from corral.remote.service import Connection, RemoteService
from corral.ui.plugins_modal import PluginsModal


def _write_plugin_src(root: Path, *, name: str = "demo", commands: list[str] | None = None) -> Path:
    pdir = root / name
    pdir.mkdir(parents=True, exist_ok=True)
    ep = pdir / "bin" / f"corral-{name}"
    ep.parent.mkdir(parents=True, exist_ok=True)
    ep.write_text(f"#!{sys.executable}\nimport sys\nprint('{name}', sys.argv[1:])\n", encoding="utf-8")
    os.chmod(ep, 0o755)
    (pdir / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": name,
                "version": "0.1.0",
                "description": f"Demo plugin {name}",
                "core_api": ">=1.0,<2.0",
                "runtime": "executable",
                "commands": commands or [name],
                "entrypoint": f"bin/corral-{name}",
                "remote_namespaces": [f"{name}."],
            }
        ),
        encoding="utf-8",
    )
    return pdir


class _FakeHub:
    def runtimes(self):
        return []

    def watch_sessions(self):
        pass

    def unwatch_sessions(self):
        pass


class _PluginsModalHost(App[None]):
    def compose(self) -> ComposeResult:
        return []


def _rpc(service: RemoteService, conn: Connection, req_id: int, method: str, params: dict | None = None) -> dict:
    service.dispatch(conn, protocol.request(req_id, method, params or {}))
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        for frame in reversed(conn.sent):  # type: ignore[attr-defined]
            if frame.get("t") == "res" and frame.get("id") == req_id:
                return frame
        time.sleep(0.01)
    raise AssertionError(f"missing response for id={req_id} method={method}: {conn.sent}")


def _paired_conn(service: RemoteService, *, access: str = "full") -> Connection:
    pub = (crypto.random_id(16) + crypto.random_id(16))[:64]
    device = remote_config.PairedDevice(
        id=f"id-{access}",
        name=f"dev-{access}",
        public_key=pub,
        paired_at=time.time(),
        access=access,
    )
    remote_config.add_device(service.state, device)
    service._sync_state_mtime()
    sent: list[dict] = []
    sent_event = threading.Event()

    def _send(msg: dict) -> None:
        sent.append(msg)
        if msg.get("t") == "evt":
            sent_event.set()

    conn = Connection(pub, _send)
    conn.paired = True
    conn.access = access
    conn.device_name = f"dev-{access}"
    conn.sent = sent  # type: ignore[attr-defined]
    conn.event_flag = sent_event  # type: ignore[attr-defined]
    with service._lock:
        service._connections.add(conn)
    return conn


class RemotePluginsProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.xdg = Path(self.tmp.name) / "xdg"
        self.src_root = Path(self.tmp.name) / "plugins-src"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.xdg),
                "CORRAL_SKILL_SYNC_BACKEND": "none",
                "CORRAL_WORKFLOW_ROOT": str(self.xdg / "corral" / "workflows"),
            },
            clear=False,
        )
        self.env_patch.start()
        self.state_dir = self.xdg / "corral"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.service = RemoteService(hub=_FakeHub())

    def tearDown(self) -> None:
        self.service.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_hello_advertises_plugin_management_and_lifecycle_broadcasts(self) -> None:
        full_conn = _paired_conn(self.service, access="full")
        hello = _rpc(self.service, full_conn, 1, protocol.M_HELLO, {"name": "Mac"})
        self.assertTrue(hello["ok"])
        caps = hello["d"]["capabilities"]
        self.assertTrue(caps[protocol.CAPABILITY_PLUGIN_MANAGEMENT])
        self.assertEqual(caps["plugins"], {})

        # Watch + initial snapshot shows official workflow plugin in catalog.
        watch_res = _rpc(self.service, full_conn, 2, protocol.M_PLUGIN_WATCH)
        self.assertTrue(watch_res["ok"])
        self.assertTrue(watch_res["d"]["healthy"])
        self.assertEqual(watch_res["d"]["plugins"], [])
        self.assertTrue(any(c["name"] == "workflow" for c in watch_res["d"]["catalog"]))

        # Async install official `workflow` plugin -> broadcasts CH_PLUGINS and CH_CAPABILITIES.
        inst_res = _rpc(self.service, full_conn, 3, protocol.M_PLUGIN_INSTALL, {"spec": "workflow"})
        self.assertTrue(inst_res["ok"], inst_res)
        self.assertEqual(inst_res["d"]["state"], "running")

        deadline = time.monotonic() + 15.0
        settled_evt = None
        caps_evt = None
        while time.monotonic() < deadline:
            evts = [f for f in full_conn.sent if f.get("t") == "evt"]  # type: ignore[attr-defined]
            for e in evts:
                if e.get("c") == protocol.CH_PLUGINS and any(
                    p.get("name") == "workflow" and p.get("operation") is None
                    for p in e["d"].get("plugins", [])
                ):
                    settled_evt = e
                if e.get("c") == protocol.CH_CAPABILITIES and "workflow" in (
                    e["d"].get("capabilities", {}).get("plugins") or {}
                ):
                    caps_evt = e
            if settled_evt is not None and caps_evt is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(settled_evt, f"missing settled CH_PLUGINS event: {full_conn.sent}")  # type: ignore[attr-defined]
        self.assertIsNotNone(caps_evt, f"missing CH_CAPABILITIES event: {full_conn.sent}")  # type: ignore[attr-defined]

        # Toggle enabled -> updates capabilities immediately via broadcast.
        dis_res = _rpc(
            self.service,
            full_conn,
            4,
            protocol.M_PLUGIN_SET_ENABLED,
            {"name": "workflow", "enabled": False},
        )
        self.assertTrue(dis_res["ok"], dis_res)
        self.assertEqual(dis_res["d"]["capabilities_plugins"], {})
        cap_events = [
            f for f in full_conn.sent if f.get("t") == "evt" and f.get("c") == protocol.CH_CAPABILITIES  # type: ignore[attr-defined]
        ]
        self.assertEqual(cap_events[-1]["d"]["capabilities"]["plugins"], {})

        # Doctor + remove
        doc_res = _rpc(self.service, full_conn, 5, protocol.M_PLUGIN_DOCTOR, {"fix": True})
        self.assertTrue(doc_res["ok"])
        self.assertTrue(doc_res["d"]["healthy"])

        rm_res = _rpc(self.service, full_conn, 6, protocol.M_PLUGIN_REMOVE, {"name": "workflow", "purge_state": False})
        self.assertTrue(rm_res["ok"], rm_res)
        self.assertEqual(rm_res["d"]["removed"], "workflow")

        unwatch_res = _rpc(self.service, full_conn, 7, protocol.M_PLUGIN_UNWATCH)
        self.assertTrue(unwatch_res["ok"])

    def test_plugin_list_reports_isolated_conflict_as_unhealthy(self) -> None:
        from corral import plugins

        root = self.state_dir / "plugins"
        plugins.install_plugin(
            str(_write_plugin_src(self.src_root, name="alpha", commands=["sharedcmd"])),
            sync_skills=False,
            root=root,
        )
        plugins.install_plugin(
            str(_write_plugin_src(self.src_root, name="beta", commands=["betacmd"])),
            sync_skills=False,
            root=root,
        )
        _write_plugin_src(root, name="bad", commands=["sharedcmd"])
        plugins.rebuild_index(root)

        res = _rpc(self.service, _paired_conn(self.service), 1, protocol.M_PLUGIN_LIST)
        self.assertTrue(res["ok"], res)
        snapshot = res["d"]
        self.assertFalse(snapshot["healthy"])
        by_name = {item["name"]: item for item in snapshot["plugins"]}
        self.assertEqual(by_name["alpha"]["status"], "ready")
        self.assertEqual(by_name["beta"]["status"], "ready")
        self.assertEqual(by_name["bad"]["status"], "command_conflict")
        self.assertIn("sharedcmd", by_name["bad"]["issue"])

        # The isolated plugin advertises no remote namespaces either.
        capabilities = plugins.remote_capabilities(root=root)
        self.assertIn("alpha", capabilities)
        self.assertNotIn("bad", capabilities)

    def test_readonly_and_unverified_remote_install_security_boundaries(self) -> None:
        ro_conn = _paired_conn(self.service, access="readonly")
        full_conn = _paired_conn(self.service, access="full")

        self.assertTrue(_rpc(self.service, ro_conn, 1, protocol.M_PLUGIN_LIST)["ok"])
        self.assertTrue(_rpc(self.service, ro_conn, 2, protocol.M_PLUGIN_DOCTOR, {"fix": False})["ok"])

        for req_id, (method, params) in enumerate(
            [
                (protocol.M_PLUGIN_SET_ENABLED, {"name": "workflow", "enabled": False}),
                (protocol.M_PLUGIN_INSTALL, {"spec": "workflow"}),
                (protocol.M_PLUGIN_UPGRADE, {"name": "workflow"}),
                (protocol.M_PLUGIN_REMOVE, {"name": "workflow"}),
                (protocol.M_PLUGIN_DOCTOR, {"fix": True}),
            ],
            start=10,
        ):
            res = _rpc(self.service, ro_conn, req_id, method, params)
            self.assertFalse(res["ok"], f"{method} unexpectedly succeeded on readonly")
            self.assertEqual(res["e"]["code"], protocol.E_FORBIDDEN)

        # Unverified local path rejected over remote by default.
        unverified_dir = _write_plugin_src(self.src_root, name="custom")
        bad_inst = _rpc(self.service, full_conn, 20, protocol.M_PLUGIN_INSTALL, {"spec": str(unverified_dir)})
        self.assertFalse(bad_inst["ok"])
        self.assertEqual(bad_inst["e"]["code"], protocol.E_FORBIDDEN)

        # Conflict guard for concurrent op on same plugin name.
        hub = PluginHub()
        with hub._lock:
            hub._inflight_ops["workflow"] = {"op_id": "op_busy", "kind": "install", "stage": "provisioning"}
        with self.assertRaises(Exception) as ctx:
            hub.start_install("workflow")
        self.assertIn("already running", str(ctx.exception))

    def test_full_and_readonly_remote_remove_reject_traversal_without_deleting(self) -> None:
        full_conn = _paired_conn(self.service, access="full")
        ro_conn = _paired_conn(self.service, access="readonly")
        plugins_root = self.xdg / "corral" / "plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        traversal_victim = plugins_root.parent / "victim"
        traversal_victim.mkdir()
        (traversal_victim / "keep.txt").write_text("keep", encoding="utf-8")
        absolute_victim = Path(self.tmp.name) / "abs-victim"
        absolute_victim.mkdir()
        (absolute_victim / "keep.txt").write_text("keep", encoding="utf-8")
        bad_names = ("../victim", str(absolute_victim), ".", "alpha/../../victim")

        for req_id, bad_name in enumerate(bad_names, start=40):
            res = _rpc(self.service, full_conn, req_id, protocol.M_PLUGIN_REMOVE, {"name": bad_name})
            self.assertFalse(res["ok"], f"remove accepted {bad_name!r}")
            self.assertEqual(res["e"]["code"], protocol.E_USAGE)
            self.assertTrue((traversal_victim / "keep.txt").is_file())
            self.assertTrue((absolute_victim / "keep.txt").is_file())
            self.assertTrue(plugins_root.is_dir())

        forbidden = _rpc(self.service, ro_conn, 50, protocol.M_PLUGIN_REMOVE, {"name": "../victim"})
        self.assertFalse(forbidden["ok"])
        self.assertEqual(forbidden["e"]["code"], protocol.E_FORBIDDEN)
        self.assertTrue((traversal_victim / "keep.txt").is_file())

        toggle = _rpc(
            self.service,
            full_conn,
            51,
            protocol.M_PLUGIN_SET_ENABLED,
            {"name": "../victim", "enabled": False},
        )
        self.assertFalse(toggle["ok"])
        self.assertEqual(toggle["e"]["code"], protocol.E_USAGE)
        self.assertTrue((traversal_victim / "keep.txt").is_file())

        # A validated installed plugin remains removable over full-access RPC.
        from corral import plugins

        src = _write_plugin_src(self.src_root, name="demo", commands=["demo"])
        plugins.install_plugin(str(src), sync_skills=False)
        removed = _rpc(self.service, full_conn, 52, protocol.M_PLUGIN_REMOVE, {"name": "demo"})
        self.assertTrue(removed["ok"], removed)
        self.assertEqual(removed["d"]["removed"], "demo")
        self.assertFalse((plugins_root / "demo").exists())


class TUIPluginsModalTests(unittest.IsolatedAsyncioTestCase):
    async def test_modal_lists_toggles_and_dismisses_on_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp) / "xdg"
            src = Path(tmp) / "src"
            plugin_dir = _write_plugin_src(src, name="demo")
            with mock.patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": str(xdg), "CORRAL_SKILL_SYNC_BACKEND": "none"},
                clear=False,
            ):
                from corral import plugins

                plugins.install_plugin(str(plugin_dir))

                app = _PluginsModalHost()
                async with app.run_test() as pilot:
                    modal = PluginsModal()
                    app.push_screen(modal)
                    await pilot.pause()

                    lv = modal.query_one("#plugins-list", ListView)
                    self.assertGreaterEqual(len(lv.children), 1)
                    self.assertTrue(modal._rows[0].enabled)

                    await pilot.press("space")
                    for _ in range(20):
                        await pilot.pause(0.05)
                        if not modal._busy and not modal._rows[0].enabled:
                            break
                    self.assertFalse(modal._rows[0].enabled)

                    await pilot.press("escape")
                    await pilot.pause()
                    self.assertIs(app.screen, app.screen_stack[0])


if __name__ == "__main__":
    unittest.main()
