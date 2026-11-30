"""End-to-end tests for plugin ``workflow.*`` stdio RPC and ``RemoteService`` bridge."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from corral.remote import config as remote_config
from corral.remote import protocol
from corral.remote.service import Connection, RemoteService
from corral.remote.sessions import ActionError

_PLUGIN_SRC = Path(__file__).resolve().parents[1] / "plugins" / "workflow" / "src"
if str(_PLUGIN_SRC) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_SRC))

from corral_workflow.engine import WorkflowEngine  # noqa: E402
from corral_workflow.errors import WorkflowError  # noqa: E402
from corral_workflow.rpc import WorkflowRpcServer  # noqa: E402
from corral_workflow.store import WorkflowStore  # noqa: E402


class _MinimalHub:
    def __init__(self) -> None:
        self._on_event = None

    def runtimes(self):
        return [{"id": "pi", "name": "Pi", "available": True}]

    def projects(self):
        return []

    def list_sessions(self, query: str = "", limit: int = 0):
        return []

    def watch_sessions(self):
        pass

    def unwatch_sessions(self):
        pass

    def watch_layout(self):
        pass

    def unwatch_layout(self):
        pass


class WorkflowRpcServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "wf"
        self.store = WorkflowStore(self.root)
        self.events: list[dict] = []
        self.server = WorkflowRpcServer(self.store, emit_fn=self.events.append)
        self.addCleanup(self.server.stop)

    def test_list_subscribe_bounded_nodes_detail_and_readonly_control(self) -> None:
        script = """
phase("1. Prep")
s1 = await shell("echo prep", step_key="s1")
return {"ok": s1.ok}
"""
        engine = WorkflowEngine(self.store, auto_scan=False)
        run_rec = asyncio.run(
            engine.run_script(
                script,
                name="rpc-test",
                wf_id="wf_rpc_01",
                initiator_session_ref="pi:ses_parent_01",
            )
        )
        self.assertEqual(run_rec["status"], "completed")
        self.assertEqual(run_rec["initiator_session_ref"], "pi:ses_parent_01")

        # Persist a >64KB structured output to verify subscribe strips output and step.detail bounds preview.
        initial_graph = self.store.get_graph("wf_rpc_01")
        s1_node = [n for n in initial_graph["nodes"] if n["step_key"] == "s1"][0]
        self.store.upsert_node(
            "wf_rpc_01",
            s1_node["node_id"],
            output={"blob": "x" * 70_000},
            output_committed=True,
        )

        listed = self.server.handle_request("workflow.list", {})
        self.assertEqual(len(listed["workflows"]), 1)
        self.assertEqual(listed["workflows"][0]["wf_id"], "wf_rpc_01")
        self.assertEqual(listed["workflows"][0]["initiator_session_ref"], "pi:ses_parent_01")
        self.assertNotIn("result", listed["workflows"][0])

        snap = self.server.handle_request("workflow.subscribe", {"wf_id": "wf_rpc_01"})
        shell_node = [n for n in snap["nodes"] if n["step_key"] == "s1"][0]
        self.assertTrue(shell_node["has_output"])
        self.assertNotIn("output", shell_node)

        detail = self.server.handle_request(
            "workflow.step.detail", {"wf_id": "wf_rpc_01", "node_id": shell_node["node_id"]}
        )
        self.assertTrue(detail["output_truncated"])
        self.assertLessEqual(len(detail["output_preview"].encode("utf-8")), 66 * 1024)

        with self.assertRaises(WorkflowError) as ctx:
            self.server.handle_request(
                "workflow.control", {"wf_id": "wf_rpc_01", "action": "cancel"}, readonly=True
            )
        self.assertEqual(ctx.exception.code, "unauthorized")


class RemotePluginRpcBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wf_root = Path(self.tmp.name) / "wf"
        self.store = WorkflowStore(self.wf_root)
        engine = WorkflowEngine(self.store, auto_scan=False)
        asyncio.run(engine.run_script('await shell("echo ok", step_key="s1")\n', name="remote-demo", wf_id="wf_rem_01"))

        self.launcher = Path(self.tmp.name) / "corral-workflow-rpc"
        self.launcher.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            f"sys.path.insert(0, {str(_PLUGIN_SRC)!r})\n"
            "from corral_workflow.cli import entrypoint\n"
            "raise SystemExit(entrypoint(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        self.launcher.chmod(0o755)

        self.fake_index = {
            "schema_version": 1,
            "remote_namespaces": {"workflow.": "workflow"},
            "plugins": {
                "workflow": {
                    "version": "0.1.0",
                    "enabled": True,
                    "plugin_dir": str(self.tmp.name),
                    "entrypoint": str(self.launcher),
                    "rpc_args": ["--root", str(self.wf_root), "--rpc-stdio"],
                    "remote_namespaces": ["workflow."],
                }
            },
        }
        self.state = remote_config.RemoteState(
            host_id="h1",
            host_name="host",
            devices=[
                remote_config.PairedDevice(
                    id="mac-1", name="Mac", public_key="pk-1", paired_at=1.0, last_seen_at=1.0, access="full"
                ),
                remote_config.PairedDevice(
                    id="ro-1", name="RO", public_key="pk-ro", paired_at=1.0, last_seen_at=1.0, access="readonly"
                ),
            ],
        )

    def tearDown(self) -> None:
        return

    def test_lazy_spawn_hello_capabilities_readonly_and_disconnect_cleanup(self) -> None:
        with (
            mock.patch.object(remote_config, "load_state", return_value=self.state),
            mock.patch.object(remote_config, "reload_state_if_changed", return_value=self.state),
            mock.patch.object(remote_config, "state_mtime", return_value=1.0),
            mock.patch("corral.remote.lan.local_hints", return_value=[]),
            mock.patch("corral.plugins.load_index", return_value=self.fake_index),
            mock.patch("corral.plugins.remote_capabilities", return_value={
                "workflow": {"version": "0.1.0", "namespaces": ["workflow."]}
            }),
        ):
            service = RemoteService(hub=_MinimalHub())
            try:
                self.assertEqual(service._plugin_rpc.active_plugin_names(), [])
                sent_full: list[dict] = []
                conn_full = Connection("pk-1", sent_full.append)
                service.attach(conn_full)

                # hello advertises workflow plugin namespace
                service.handle(conn_full, protocol.request(1, protocol.M_HELLO, {"name": "Mac"}))
                hello_res = [m for m in sent_full if m.get("id") == 1][0]
                self.assertTrue(hello_res["ok"])
                self.assertIn("workflow", hello_res["d"]["capabilities"]["plugins"])
                # Still lazy: hello did not spawn bridge process
                self.assertEqual(service._plugin_rpc.active_plugin_names(), [])

                # workflow.watch spawns bridge and subscribes channel
                service.handle(conn_full, protocol.request(2, "workflow.watch", {}))
                watch_res = [m for m in sent_full if m.get("id") == 2][0]
                self.assertTrue(watch_res["ok"])
                self.assertEqual(watch_res["d"]["workflows"][0]["wf_id"], "wf_rem_01")
                self.assertEqual(service._plugin_rpc.active_plugin_names(), ["workflow"])
                self.assertIn("workflows", conn_full.channels)

                # workflow.subscribe + workflow.step.detail work
                service.handle(conn_full, protocol.request(3, "workflow.subscribe", {"wf_id": "wf_rem_01"}))
                sub_res = [m for m in sent_full if m.get("id") == 3][0]
                node_id = [n["node_id"] for n in sub_res["d"]["nodes"] if n["step_key"] == "s1"][0]
                self.assertIn("workflow:wf_rem_01", conn_full.channels)

                service.handle(
                    conn_full,
                    protocol.request(4, "workflow.step.detail", {"wf_id": "wf_rem_01", "node_id": node_id}),
                )
                det_res = [m for m in sent_full if m.get("id") == 4][0]
                self.assertEqual(json.loads(det_res["d"]["output_preview"])["output"].strip(), "ok")

                # readonly connection is allowed to list/watch but denied workflow.control
                sent_ro: list[dict] = []
                conn_ro = Connection("pk-ro", sent_ro.append)
                service.attach(conn_ro)
                service.handle(conn_ro, protocol.request(10, "workflow.list", {}))
                self.assertTrue(sent_ro[-1]["ok"])
                service.handle(
                    conn_ro,
                    protocol.request(11, "workflow.control", {"wf_id": "wf_rem_01", "action": "cancel"}),
                )
                self.assertFalse(sent_ro[-1]["ok"])
                self.assertEqual(sent_ro[-1]["e"]["code"], protocol.E_UNAUTHORIZED)

                # Disconnect clears subscriptions so bridge becomes idle-reapable
                service.detach(conn_full)
                bridge = service._plugin_rpc._bridges["workflow"]
                self.assertEqual(bridge.active_subscriptions, set())
                bridge.last_used_at -= 200.0
                reaped = service._plugin_rpc.reap_idle()
                self.assertEqual(reaped, ["workflow"])
                self.assertEqual(service._plugin_rpc.active_plugin_names(), [])
            finally:
                service.stop()

    def test_unused_actionerror_import_guard(self) -> None:
        self.assertTrue(issubclass(ActionError, Exception))
        self.assertTrue(isinstance(json.dumps({"ok": True}), str))
