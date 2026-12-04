"""Regressions for replay node identity, deterministic waits and single-owner claims.

These cover the verified durability defects where checkpoint replay reused node
IDs, default approval/timer keys drifted, and a live owner could be overwritten
by a second resumer.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import corral_workflow
from corral_workflow import cli as wf_cli
from corral_workflow.engine import WorkflowEngine, _step_input_hash
from corral_workflow.errors import EXIT_CONFLICT, EXIT_OK, WorkflowError
from corral_workflow.rpc import WorkflowRpcServer
from corral_workflow.store import WorkflowStore


def _run_cli(argv: list[str], *, root: Path) -> tuple[int, dict]:
    buf = io.StringIO()
    with mock.patch.dict(os.environ, {"CORRAL_WORKFLOW_ROOT": str(root)}), redirect_stdout(buf):
        code = wf_cli.main(["--root", str(root), *argv])
    raw = buf.getvalue().strip()
    return code, json.loads(raw) if raw else {}


def _marker_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def _nodes_by_key(store: WorkflowStore, wf_id: str) -> dict[str, list[dict]]:
    graph = store.get_graph(wf_id)
    out: dict[str, list[dict]] = {}
    for node in graph["nodes"]:
        if node.get("step_key"):
            out.setdefault(node["step_key"], []).append(node)
    return out


class RecoveryIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "wf"
        self.work = Path(self.tmp.name) / "work"
        self.work.mkdir()
        self.store = WorkflowStore(self.root)

    def _engine(self) -> WorkflowEngine:
        return WorkflowEngine(self.store, auto_scan=False)

    def test_shell_fail_then_recover_keeps_checkpoint_identity_and_runs_a_once(self) -> None:
        marker = self.work / "marker.txt"
        allow_b = self.work / "allow-b"
        allow_c = self.work / "allow-c"
        script = f"""
phase("Start")
a = await shell("printf 'a\\n' >> {shlex.quote(str(marker))}", step_key="a")
b = await shell("test -e {shlex.quote(str(allow_b))}", step_key="b", check=True)
c = await shell("test -e {shlex.quote(str(allow_c))}", step_key="c", check=True)
return {{"a": a.ok, "b": b.ok, "c": c.ok}}
"""
        wf_id = "wf_replay_identity"
        engine = self._engine()
        with self.assertRaises(WorkflowError) as first:
            asyncio.run(engine.run_script(script, name="replay", wf_id=wf_id))
        self.assertEqual(first.exception.code, "shell_failed")
        self.assertEqual(_marker_lines(marker), ["a"])

        a_node = self.store.find_completed_checkpoint(wf_id, "a")
        b_failed = _nodes_by_key(self.store, wf_id)["b"][0]
        self.assertEqual(b_failed["status"], "failed")
        a_id = a_node["node_id"]
        b_id = b_failed["node_id"]
        self.assertNotEqual(a_id, b_id)

        allow_b.write_text("ok", encoding="utf-8")
        with self.assertRaises(WorkflowError) as second:
            asyncio.run(engine.run_script(script, name="replay", wf_id=wf_id, resume=True))
        self.assertEqual(second.exception.code, "shell_failed")
        self.assertEqual(_marker_lines(marker), ["a"], "checkpointed shell A re-executed on recovery")
        b_after = self.store.get_node(wf_id, b_id)
        self.assertEqual(b_after["status"], "completed")
        self.assertEqual(b_after["step_key"], "b")
        # A's completed checkpoint node must survive the retried B/C allocations.
        a_after = self.store.get_node(wf_id, a_id)
        self.assertEqual(a_after["status"], "completed")
        self.assertEqual(a_after["step_key"], "a")

        allow_c.write_text("ok", encoding="utf-8")
        # Only downstream shell C is newly allocated; historical replay must not
        # consume max_total_steps.
        done = asyncio.run(
            engine.run_script(script, name="replay", wf_id=wf_id, resume=True, max_total_steps=1)
        )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["a"])
        by_key = _nodes_by_key(self.store, wf_id)
        for key in ("a", "b", "c"):
            self.assertEqual(len(by_key[key]), 1, f"step_key {key} must map to exactly one node")
        self.assertEqual(by_key["a"][0]["node_id"], a_id)
        self.assertEqual(by_key["b"][0]["node_id"], b_id)
        self.assertNotIn(by_key["c"][0]["node_id"], {a_id, b_id})

    def test_parallel_and_pipeline_replay_reuses_nodes_without_budget_charges(self) -> None:
        script = """
phase("Fan Out")
async def item(i):
    return await shell(f"echo item-{i}", step_key=f"item:{i}")

items = await parallel(list(range(4)), item, max_concurrency=4, label="Fan")
phase("Pipe")
async def pipe_item(i):
    return await shell(f"echo pipe-{i}", step_key=f"pipe:{i}")

piped = await pipeline(list(range(2)), pipe_item, label="Pipe")
return {"items": len(items), "piped": len(piped)}
"""
        wf_id = "wf_parallel_replay"
        engine = self._engine()
        first = asyncio.run(engine.run_script(script, name="fan", wf_id=wf_id, max_total_steps=20))
        self.assertEqual(first["status"], "completed")
        before = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"]}
        self.assertEqual(sum(1 for n in before.values() if n["node_type"] == "phase"), 2)
        self.assertEqual(sum(1 for n in before.values() if n["node_type"] == "group"), 2)

        # A completed run replays entirely from checkpoints/structural reuse; with a
        # one-step budget any accidental new allocation would fail.
        replay = asyncio.run(
            engine.run_script(script, name="fan", wf_id=wf_id, resume=True, max_total_steps=1)
        )
        self.assertEqual(replay["status"], "completed")
        self.assertEqual(replay["result"], first["result"])
        after = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"]}
        self.assertEqual(set(after), set(before))
        for node_id, node in before.items():
            self.assertEqual(after[node_id]["status"], "completed")
            self.assertEqual(after[node_id]["step_key"], node["step_key"])
        by_key = _nodes_by_key(self.store, wf_id)
        for key in [f"item:{i}" for i in range(4)] + [f"pipe:{i}" for i in range(2)]:
            self.assertEqual(len(by_key[key]), 1, f"duplicate replay node for {key}")

    def test_no_key_approval_after_checkpoint_resumes_once(self) -> None:
        marker = self.work / "approval-marker.txt"
        script = f"""
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await wait_for_approval("Review deploy")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_approval_identity"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name="approval", wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause_reason"], "Review deploy")
        nodes = _nodes_by_key(self.store, wf_id)
        self.assertIn("approval:auto:1", nodes)
        approval_id = nodes["approval:auto:1"][0]["node_id"]
        self.assertEqual(_marker_lines(marker), ["prep"])

        done = asyncio.run(engine.run_script(script, name="approval", wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["run_epoch"], 2)
        self.assertEqual(_marker_lines(marker), ["prep", "post"])
        approval = self.store.get_node(wf_id, approval_id)
        self.assertEqual(approval["status"], "completed")
        self.assertEqual(approval["step_key"], "approval:auto:1")

    def test_no_key_approval_after_parallel_batch_resumes_once(self) -> None:
        marker = self.work / "parallel-approval-marker.txt"
        marker_literal = json.dumps(str(marker))
        script = f"""
phase("Fan")
async def item(i):
    return await shell("echo item-" + str(i) + " >> " + {marker_literal}, step_key=f"item:{{i}}")

items = await parallel(list(range(3)), item, max_concurrency=3, label="Fan")
await wait_for_approval("Ship")
await shell("echo post >> " + {marker_literal}, step_key="post")
return {{"items": len(items)}}
"""
        wf_id = "wf_parallel_approval"
        engine = self._engine()
        first = asyncio.run(engine.run_script(script, name="parallel-approval", wf_id=wf_id))
        self.assertEqual(first["status"], "paused")
        self.assertEqual(_marker_lines(marker), ["item-0", "item-1", "item-2"])
        item_ids = {f"item:{i}": _nodes_by_key(self.store, wf_id)[f"item:{i}"][0]["node_id"] for i in range(3)}
        approval = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]

        done = asyncio.run(engine.run_script(script, name="parallel-approval", wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["item-0", "item-1", "item-2", "post"])
        by_key = _nodes_by_key(self.store, wf_id)
        for key, node_id in item_ids.items():
            self.assertEqual(by_key[key][0]["node_id"], node_id)
        self.assertEqual(by_key["approval:auto:1"][0]["node_id"], approval["node_id"])
        self.assertEqual(by_key["approval:auto:1"][0]["status"], "completed")

    def test_two_no_key_gates_keep_stable_occurrence_keys(self) -> None:
        marker = self.work / "gates-marker.txt"
        script = f"""
phase("Gates")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await wait_for_approval("Gate one")
await wait_for_approval("Gate two")
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_two_gates"
        engine = self._engine()
        first = asyncio.run(engine.run_script(script, name="gates", wf_id=wf_id))
        self.assertEqual(first["status"], "paused")
        self.assertEqual(first["pause_reason"], "Gate one")

        second = asyncio.run(engine.run_script(script, name="gates", wf_id=wf_id, resume=True))
        self.assertEqual(second["status"], "paused")
        self.assertEqual(second["pause_reason"], "Gate two")
        nodes = _nodes_by_key(self.store, wf_id)
        gate_one = nodes["approval:auto:1"][0]
        gate_two = nodes["approval:auto:2"][0]
        self.assertEqual(gate_one["status"], "completed")
        self.assertEqual(gate_two["status"], "waiting_input")
        self.assertEqual(_marker_lines(marker), ["prep"])

        third = asyncio.run(engine.run_script(script, name="gates", wf_id=wf_id, resume=True))
        self.assertEqual(third["status"], "completed")
        self.assertEqual(third["run_epoch"], 3)
        self.assertEqual(_marker_lines(marker), ["prep", "done"])
        nodes = _nodes_by_key(self.store, wf_id)
        self.assertEqual(len(nodes["approval:auto:1"]), 1)
        self.assertEqual(len(nodes["approval:auto:2"]), 1)
        self.assertEqual(nodes["approval:auto:1"][0]["node_id"], gate_one["node_id"])
        self.assertEqual(nodes["approval:auto:2"][0]["node_id"], gate_two["node_id"])

    def test_no_key_timer_after_checkpoint_keeps_identity(self) -> None:
        marker = self.work / "timer-marker.txt"
        wake_at = time.time() + 1.2
        script = f"""
phase("Timer")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await sleep_until({wake_at!r}, reason="wake")
await shell("printf 'after\\n' >> {shlex.quote(str(marker))}", step_key="after")
await wait_for_approval("Final gate")
return {{"ok": True}}
"""
        wf_id = "wf_timer_identity"
        engine = self._engine()
        first = asyncio.run(engine.run_script(script, name="timer", wf_id=wf_id))
        self.assertEqual(first["status"], "paused")
        self.assertEqual(first["pause_reason"], "wake")
        timer = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]
        timer_id = timer["node_id"]
        self.assertEqual(timer["status"], "paused")
        self.assertEqual(_marker_lines(marker), ["prep"])

        time.sleep(max(0.0, wake_at - time.time()) + 0.15)
        second = asyncio.run(engine.run_script(script, name="timer", wf_id=wf_id, resume=True))
        self.assertEqual(second["status"], "paused")
        self.assertEqual(second["pause_reason"], "Final gate")
        self.assertEqual(_marker_lines(marker), ["prep", "after"])
        timer_after = self.store.get_node(wf_id, timer_id)
        self.assertEqual(timer_after["status"], "completed")
        self.assertEqual(timer_after["step_key"], "sleep:auto:1")
        nodes = _nodes_by_key(self.store, wf_id)
        self.assertEqual(len(nodes["sleep:auto:1"]), 1)
        self.assertEqual(nodes["sleep:auto:1"][0]["node_id"], timer_id)

        third = asyncio.run(engine.run_script(script, name="timer", wf_id=wf_id, resume=True))
        self.assertEqual(third["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep", "after"])

    def test_repeated_keyed_shell_charges_budget_per_execution(self) -> None:
        counter = self.work / "repeat-counter.txt"
        script = f"""
for i in range(6):
    await shell(f"echo {{i}} >> {shlex.quote(str(counter))}", step_key="repeat")
return {{"ok": True}}
"""
        wf_id = "wf_repeat_budget"
        engine = self._engine()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name="repeat", wf_id=wf_id, max_total_steps=2))
        self.assertEqual(caught.exception.code, "step_budget_exceeded")
        # Each re-execution of the reused keyed node is charged: two executions run,
        # the third is refused before it touches the counter. Before this accounting
        # fix the same script executed all six shells.
        self.assertEqual(_marker_lines(counter), ["0", "1"])
        nodes = _nodes_by_key(self.store, wf_id)["repeat"]
        self.assertEqual(len(nodes), 1, "one step_key must keep one node across re-executions")

    def test_repeated_identical_keyed_step_replays_without_charging_budget(self) -> None:
        counter = self.work / "identical-counter.txt"
        script = f"""
for _ in range(5):
    await shell("printf 'once\\n' >> {shlex.quote(str(counter))}", step_key="repeat")
return {{"ok": True}}
"""
        wf_id = "wf_identical_repeat"
        done = asyncio.run(self._engine().run_script(script, name="identical", wf_id=wf_id, max_total_steps=1))
        self.assertEqual(done["status"], "completed")
        # Identical input is a checkpoint-only replay: it performs no work and must
        # not consume the one execution unit available to this run.
        self.assertEqual(_marker_lines(counter), ["once"])
        self.assertEqual(len(_nodes_by_key(self.store, wf_id)["repeat"]), 1)

    def _seed_legacy_paused_run(
        self,
        wf_id: str,
        script: str,
        *,
        nodes: list[dict],
        pause_reason: str,
        resume_at: float | None = None,
    ) -> None:
        """Seed a run paused by the pre-fix engine (implicit ``approval:<seq>`` keys).

        The rows reproduce what the pre-change engine persisted: keys were computed
        from the same counter that allocated the node, so an implicit gate key suffix
        equals the node ID suffix (verified against the pre-fix sources).
        """
        script_file = self.work / f"{wf_id}.py"
        script_file.write_text(script, encoding="utf-8")
        self.store.create_workflow_run(
            wf_id=wf_id,
            name=wf_id,
            script_path=str(script_file),
            script_sha256=hashlib.sha256(script.encode("utf-8")).hexdigest()[:16],
            script_source=script,
            cwd=str(self.work),
            owner_pid=None,
            args={},
            max_concurrency=2,
            actor="tester",
        )
        for node in nodes:
            payload = dict(node)
            node_id = payload.pop("node_id")
            self.store.upsert_node(wf_id, node_id, **payload)
        self.store.pause_workflow_run(wf_id, reason=pause_reason, resume_at=resume_at, actor="tester")

    def _audit_rows(self, query: str) -> list[tuple]:
        conn = sqlite3.connect(self.root / "workflows.sqlite3")
        try:
            return list(conn.execute(query))
        finally:
            conn.close()

    def _prep_node(self, *, step_key: str, cwd: Path) -> dict:
        now = time.time()
        input_hash = _step_input_hash({"kind": "shell", "cmd": "true", "cwd": str(cwd.resolve()), "check": False})
        return {
            "node_id": "shell-0002",
            "step_key": step_key,
            "input_hash": input_hash,
            "parent_id": "phase-0001",
            "node_type": "step",
            "kind": "shell",
            "role": "true",
            "status": "completed",
            "output": {"output": "", "returncode": 0},
            "output_committed": True,
            "started_at": now,
            "finished_at": now,
        }

    def _phase_node(self, *, role: str) -> dict:
        return {
            "node_id": "phase-0001",
            "node_type": "phase",
            "kind": "phase",
            "role": role,
            "status": "running",
            "started_at": time.time(),
        }

    def test_pre_change_paused_approval_keeps_node_identity(self) -> None:
        marker = self.work / "legacy-approval-marker.txt"
        script = f"""
phase("Prepare")
await shell("true", step_key="prep")
await wait_for_approval("Review deploy")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_approval"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Prepare"),
                self._prep_node(step_key="prep", cwd=self.work),
                {
                    "node_id": "approval-0003",
                    "step_key": "approval:3",
                    "parent_id": "phase-0001",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review deploy",
                    "status": "waiting_input",
                    "progress_note": "Review deploy",
                    "started_at": time.time(),
                },
            ],
            pause_reason="Review deploy",
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        approvals = [n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["node_id"], "approval-0003")
        self.assertEqual(approvals[0]["step_key"], "approval:3")
        self.assertEqual(approvals[0]["status"], "waiting_input")
        audit = [row[0] for row in self._audit_rows("SELECT action FROM audit_log ORDER BY rowid")]
        self.assertNotIn("workflow.migrate_gate_key", audit)
        self.assertNotIn("workflow.approve_gate", audit)

    def test_stranded_pre_change_gate_blocks_instead_of_approving(self) -> None:
        marker = self.work / "deterministic-gate-marker.txt"
        script = f"""
phase("Prepare")
await shell("true", step_key="prep")
await wait_for_approval("Review deploy")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_deterministic_gate_wins"
        approved = time.time()
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Prepare"),
                self._prep_node(step_key="prep", cwd=self.work),
                {
                    "node_id": "approval-0003",
                    "step_key": "approval:3",
                    "parent_id": "phase-0001",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review deploy",
                    "status": "waiting_input",
                    "progress_note": "Review deploy",
                    "started_at": approved,
                },
                {
                    "node_id": "approval-0004",
                    "step_key": "approval:auto:1",
                    "parent_id": "phase-0001",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review deploy",
                    "status": "completed",
                    "progress_note": "Review deploy",
                    "output": {"approved": True},
                    "output_committed": True,
                    "started_at": approved,
                    "finished_at": approved,
                },
            ],
            pause_reason="Review deploy",
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        # Neither the deterministic occurrence nor the older pending gate has
        # recorded key origin, so replay must stop before consuming either.
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        nodes = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"}
        self.assertEqual(nodes["approval-0004"]["step_key"], "approval:auto:1")
        self.assertEqual(nodes["approval-0004"]["status"], "completed")
        self.assertEqual(nodes["approval-0003"]["step_key"], "approval:3")
        self.assertEqual(nodes["approval-0003"]["status"], "waiting_input")

    def test_pre_change_paused_timer_keeps_node_identity(self) -> None:
        marker = self.work / "legacy-timer-marker.txt"
        wake_at = time.time() - 60
        script = f"""
phase("Timer")
await shell("true", step_key="prep2")
await sleep_until({wake_at!r}, reason="cooldown")
await shell("printf 'after\\n' >> {shlex.quote(str(marker))}", step_key="after")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_timer"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Timer"),
                self._prep_node(step_key="prep2", cwd=self.work),
                {
                    "node_id": "timer-0003",
                    "step_key": "sleep:3",
                    "parent_id": "phase-0001",
                    "node_type": "step",
                    "kind": "timer",
                    "role": "cooldown",
                    "status": "paused",
                    "progress_note": "cooldown",
                    "started_at": time.time(),
                },
            ],
            pause_reason="cooldown",
            resume_at=wake_at,
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        timers = [n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "timer"]
        self.assertEqual(len(timers), 1)
        self.assertEqual(timers[0]["node_id"], "timer-0003")
        self.assertEqual(timers[0]["step_key"], "sleep:3")
        self.assertEqual(timers[0]["status"], "paused")

    def test_pre_change_paused_gate_with_changed_script_conflicts_inside_the_claim(self) -> None:
        marker = self.work / "legacy-mismatch-marker.txt"
        original = f"""
phase("Prepare")
await shell("true", step_key="prep")
await wait_for_approval("Review deploy")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        edited = original.replace("Review deploy", "Review staging")
        wf_id = "wf_legacy_changed_gate"
        self._seed_legacy_paused_run(
            wf_id,
            original,
            nodes=[
                self._phase_node(role="Prepare"),
                self._prep_node(step_key="prep", cwd=self.work),
                self._legacy_approval_node("approval-0003", 3, role="Review deploy", status="waiting_input"),
            ],
            pause_reason="Review deploy",
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(edited, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "pending_gate_script_changed")
        self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
        self.assertIn("--use-saved-script", caught.exception.hint or "")
        self.assertTrue(any("resume" in cmd and "--use-saved-script" in cmd for cmd in caught.exception.next_commands))
        self.assertEqual(_marker_lines(marker), [], "no step after an unbound gate may run")
        # The source check runs inside the claim's write transaction and rolls it back,
        # so the paused gate is neither approved nor re-keyed and the run stays paused.
        approval = self.store.get_node(wf_id, "approval-0003")
        self.assertEqual(approval["status"], "waiting_input")
        self.assertEqual(approval["step_key"], "approval:3")
        run_rec = self.store.get_workflow_run(wf_id)
        self.assertEqual(run_rec["status"], "paused")
        self.assertEqual(run_rec["run_epoch"], 1)
        self.assertIsNone(run_rec["error"])

        # Even the saved source cannot establish whether the origin-less legacy
        # key was explicit or implicit; preserve it instead of transferring it.
        with self.assertRaises(WorkflowError) as ambiguous:
            asyncio.run(self._engine().run_script(original, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(ambiguous.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        approval = self.store.get_node(wf_id, "approval-0003")
        self.assertEqual(approval["step_key"], "approval:3")
        self.assertEqual(approval["status"], "waiting_input")

    def test_pre_change_paused_gate_deleted_from_script_conflicts_inside_the_claim(self) -> None:
        marker = self.work / "legacy-deleted-marker.txt"
        original = f"""
phase("Prepare")
await shell("true", step_key="prep")
await wait_for_approval("Review deploy")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        deleted = f"""
phase("Prepare")
await shell("true", step_key="prep")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_deleted_gate"
        self._seed_legacy_paused_run(
            wf_id,
            original,
            nodes=[
                self._phase_node(role="Prepare"),
                self._prep_node(step_key="prep", cwd=self.work),
                self._legacy_approval_node("approval-0003", 3, role="Review deploy", status="waiting_input"),
            ],
            pause_reason="Review deploy",
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(deleted, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "pending_gate_script_changed")
        self.assertEqual(_marker_lines(marker), [], "deleting the gate must not release downstream work")
        approval = self.store.get_node(wf_id, "approval-0003")
        self.assertEqual(approval["status"], "waiting_input")
        self.assertEqual(self.store.get_workflow_run(wf_id)["status"], "paused")
        self.assertEqual(self.store.get_workflow_run(wf_id)["run_epoch"], 1)

    def _assert_claim_refused(self, wf_id: str, error: WorkflowError, *, marker: Path, marker_lines: list[str]) -> None:
        """Assert a refused claim left run, nodes, source, events and audit untouched."""
        self.assertEqual(error.code, "pending_gate_script_changed")
        self.assertEqual(error.exit_code, EXIT_CONFLICT)
        self.assertIn("--use-saved-script", error.hint or "")
        self.assertTrue(any("resume" in cmd and "--use-saved-script" in cmd for cmd in error.next_commands))
        self.assertEqual(_marker_lines(marker), marker_lines, "a refused claim must not run downstream work")
        run_rec = self.store.get_workflow_run(wf_id)
        self.assertEqual(run_rec["status"], "paused")
        self.assertEqual(run_rec["run_epoch"], 1)
        self.assertIsNone(run_rec["error"])

    def test_new_implicit_gate_source_change_conflicts_atomically(self) -> None:
        marker = self.work / "implicit-gate-marker.txt"
        original = f"""
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await wait_for_approval("Approve deployment")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        deleted = f"""
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        rewritten = original.replace("Approve deployment", "Approve staging")
        wf_id = "wf_new_gate_source_change"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        gate = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        self.assertEqual(gate["status"], "waiting_input")
        audit_before = self._audit_rows("SELECT action FROM audit_log ORDER BY rowid")
        events_before = len(self.store.list_events(wf_id)["events"])

        for refused, snapshot_update in ((deleted, True), (rewritten, False)):
            with self.assertRaises(WorkflowError) as caught:
                asyncio.run(
                    engine.run_script(
                        refused, name=wf_id, wf_id=wf_id, resume=True, update_script_snapshot=snapshot_update
                    )
                )
            self._assert_claim_refused(wf_id, caught.exception, marker=marker, marker_lines=["prep"])
            self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "waiting_input")
            # Even --allow-script-change cannot rewrite the snapshot a pending gate belongs to.
            self.assertEqual(self.store.get_workflow_script_source(wf_id), original)
            self.assertEqual(self._audit_rows("SELECT action FROM audit_log ORDER BY rowid"), audit_before)
            self.assertEqual(len(self.store.list_events(wf_id)["events"]), events_before)

        done = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep", "post"])
        approvals = [n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"]
        self.assertEqual(len(approvals), 1, "the identical snapshot must reuse the pending gate")
        self.assertEqual(approvals[0]["node_id"], gate["node_id"])
        self.assertEqual(approvals[0]["status"], "completed")

    def test_explicit_key_gate_source_change_conflicts_atomically(self) -> None:
        marker = self.work / "explicit-gate-marker.txt"
        original = f"""
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await wait_for_approval("Ship release", step_key="ship-approval")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        rewritten = original.replace("Ship release", "Ship hotfix")
        retargeted = original.replace('step_key="ship-approval"', 'step_key="ship-approval-2"')
        wf_id = "wf_explicit_gate_source_change"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        gate = _nodes_by_key(self.store, wf_id)["ship-approval"][0]
        self.assertEqual(gate["status"], "waiting_input")

        for refused in (rewritten, retargeted):
            with self.assertRaises(WorkflowError) as caught:
                asyncio.run(engine.run_script(refused, name=wf_id, wf_id=wf_id, resume=True))
            self._assert_claim_refused(wf_id, caught.exception, marker=marker, marker_lines=["prep"])
            self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "waiting_input")
            self.assertEqual(self.store.get_workflow_script_source(wf_id), original)

        done = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep", "post"])
        self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "completed")

    def test_pending_timer_source_change_conflicts_atomically(self) -> None:
        marker = self.work / "timer-source-marker.txt"
        wake_at = time.time() + 2.0
        original = f"""
phase("Timer")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await sleep_until({wake_at!r}, reason="cooldown")
await shell("printf 'after\\n' >> {shlex.quote(str(marker))}", step_key="after")
return {{"ok": True}}
"""
        changed = original.replace('reason="cooldown"', 'reason="cool down"')
        wf_id = "wf_pending_timer_source_change"
        engine = self._engine()
        first = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id))
        self.assertEqual(first["status"], "paused")
        self.assertEqual(first["pause_reason"], "cooldown")
        timer = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]
        self.assertEqual(timer["status"], "paused")

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(changed, name=wf_id, wf_id=wf_id, resume=True))
        self._assert_claim_refused(wf_id, caught.exception, marker=marker, marker_lines=["prep"])
        self.assertEqual(self.store.get_node(wf_id, timer["node_id"])["status"], "paused")
        self.assertEqual(self.store.get_workflow_script_source(wf_id), original)

        time.sleep(max(0.0, wake_at - time.time()) + 0.15)
        done = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep", "after"])
        timer_after = self.store.get_node(wf_id, timer["node_id"])
        self.assertEqual(timer_after["status"], "completed")
        self.assertEqual(timer_after["step_key"], "sleep:auto:1")

    def test_pending_gate_paused_after_resume_read_is_not_approved(self) -> None:
        marker = self.work / "race-marker.txt"
        original = f"""
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await wait_for_approval("Approve deployment")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        deleted = f"""
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_pending_gate_race"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        approval = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        # An approval granted before this resume leaves the run paused with no pending gate,
        # so only the gate inserted during the resume can be pending at claim time.
        self.store.upsert_node(
            wf_id,
            approval["node_id"],
            kind="approval",
            status="completed",
            output={"approved": True},
            output_committed=True,
            finished_at=time.time(),
        )
        self.assertEqual(self.store.get_node(wf_id, approval["node_id"])["status"], "completed")
        phase_id = next(n["node_id"] for n in self.store.get_graph(wf_id)["nodes"] if n["node_type"] == "phase")
        read_identity = self.store.load_gate_identity

        def identity_with_concurrent_pause(run_id: str) -> dict:
            identity = read_identity(run_id)
            # Another process pauses a gate after this resume read its state and before
            # its claim runs; the old snapshot must not approve that gate.
            self.store.upsert_node(
                wf_id,
                "approval-9999",
                step_key="approval:5",
                parent_id=phase_id,
                kind="approval",
                role="Late approval",
                status="waiting_input",
                progress_note="Late approval",
                started_at=time.time(),
            )
            return identity

        with mock.patch.object(self.store, "load_gate_identity", side_effect=identity_with_concurrent_pause):
            with self.assertRaises(WorkflowError) as caught:
                asyncio.run(engine.run_script(deleted, name=wf_id, wf_id=wf_id, resume=True))
        self._assert_claim_refused(wf_id, caught.exception, marker=marker, marker_lines=["prep"])
        self.assertEqual(self.store.get_node(wf_id, "approval-9999")["status"], "waiting_input")
        self.assertEqual(self.store.get_workflow_script_source(wf_id), original)

        # The injected gate was verified for this resume, so an identical-source replay that
        # never reaches it cannot complete or run downstream work either.
        with self.assertRaises(WorkflowError) as unreached:
            asyncio.run(engine.run_script(original, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(unreached.exception.code, "pending_gate_unreached")
        self.assertEqual(_marker_lines(marker), ["prep"])
        self.assertEqual(self.store.get_node(wf_id, "approval-9999")["status"], "waiting_input")
        self.assertEqual(self.store.get_workflow_run(wf_id)["status"], "failed")

    def test_gate_origin_is_reloaded_after_concurrent_preclaim_insert(self) -> None:
        marker = self.work / "concurrent-origin-marker.txt"
        script = f'''
await wait_for_approval("Review")
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
'''
        wf_id = "wf_concurrent_origin"
        self._seed_legacy_paused_run(wf_id, script, nodes=[], pause_reason="Review")
        load_identity = self.store.load_gate_identity
        reads = 0

        def insert_after_first_read(run_id: str) -> dict:
            nonlocal reads
            identity = load_identity(run_id)
            reads += 1
            if reads == 1:
                self.store.upsert_node(
                    wf_id, "approval-0001", step_key="approval:auto:1", kind="approval",
                    role="Review", status="waiting_input", progress_note="Review", started_at=time.time(),
                )
            return identity

        with mock.patch.object(self.store, "load_gate_identity", side_effect=insert_after_first_read):
            with self.assertRaises(WorkflowError) as caught:
                asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertGreaterEqual(reads, 2)
        self.assertEqual(_marker_lines(marker), [])
        gate = self.store.get_node(wf_id, "approval-0001")
        self.assertEqual(gate["status"], "waiting_input")
        self.assertFalse(gate["output_committed"])
        actions = [row[0] for row in self._audit_rows("SELECT action FROM audit_log ORDER BY rowid")]
        self.assertNotIn("workflow.approve_gate", actions)

    def test_same_source_branch_skip_blocks_side_effects_and_completion(self) -> None:
        marker = self.work / "branch-marker.txt"
        flag = self.work / "flag"
        flag.write_text("on", encoding="utf-8")
        script = f"""
import os
phase("Prepare")
await shell("printf 'prep\\n' >> {shlex.quote(str(marker))}", step_key="prep")
if os.path.exists({str(flag)!r}):
    await wait_for_approval("Approve staging")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_branch_skip"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        gate = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        self.assertEqual(gate["status"], "waiting_input")

        flag.unlink()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "pending_gate_unreached")
        self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
        self.assertIn("--use-saved-script", caught.exception.hint or "")
        # The earlier checkpointed step replays without re-execution; the skipped gate
        # authorizes nothing, so the downstream shell never runs and the run is not completed.
        self.assertEqual(_marker_lines(marker), ["prep"])
        self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "waiting_input")
        run_rec = self.store.get_workflow_run(wf_id)
        self.assertEqual(run_rec["status"], "failed")
        self.assertEqual(run_rec["error"]["code"], "pending_gate_unreached")
        self.assertEqual(run_rec["run_epoch"], 2)
        actions = [row[0] for row in self._audit_rows("SELECT action FROM audit_log ORDER BY rowid")]
        self.assertNotIn("workflow.approve_gate", actions)

        flag.write_text("on", encoding="utf-8")
        done = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep", "post"])
        approved = self.store.get_node(wf_id, gate["node_id"])
        self.assertEqual(approved["status"], "completed")
        self.assertEqual(approved["step_key"], "approval:auto:1")
        audit = self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid")
        approvals = [row for row in audit if row[0] == "workflow.approve_gate"]
        self.assertEqual(len(approvals), 1, "the gate is approved once, when the replay reaches it")
        self.assertEqual(approvals[0][1], f"{wf_id}/{gate['node_id']}")

    def test_explicit_key_gate_skipped_by_branch_blocks_side_effects(self) -> None:
        marker = self.work / "explicit-branch-marker.txt"
        flag = self.work / "explicit-flag"
        flag.write_text("on", encoding="utf-8")
        script = f"""
import os
phase("Prepare")
if os.path.exists({str(flag)!r}):
    await wait_for_approval("Ship release", step_key="ship-approval")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_explicit_branch_skip"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        flag.unlink()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "pending_gate_unreached")
        self.assertEqual(_marker_lines(marker), [])
        gate = _nodes_by_key(self.store, wf_id)["ship-approval"][0]
        self.assertEqual(gate["status"], "waiting_input")
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["status"], "completed")
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["run_epoch"], 1)

    def test_pending_timer_skipped_by_branch_keeps_paused_and_blocks_completion(self) -> None:
        marker = self.work / "timer-branch-marker.txt"
        flag = self.work / "timer-flag"
        flag.write_text("on", encoding="utf-8")
        wake_at = time.time() + 3600
        script = f"""
import os
phase("Timer")
if os.path.exists({str(flag)!r}):
    await sleep_until({wake_at!r}, reason="cooldown")
await shell("printf 'after\\n' >> {shlex.quote(str(marker))}", step_key="after")
return {{"ok": True}}
"""
        wf_id = "wf_timer_branch_skip"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause_reason"], "cooldown")
        timer = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]
        flag.unlink()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "pending_gate_unreached")
        self.assertEqual(_marker_lines(marker), [])
        self.assertEqual(self.store.get_node(wf_id, timer["node_id"])["status"], "paused")
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["status"], "completed")

    def test_different_gate_reached_while_pending_approves_and_runs_nothing(self) -> None:
        marker = self.work / "other-gate-marker.txt"
        first = self.work / "first-flag"
        second = self.work / "second-flag"
        first.write_text("on", encoding="utf-8")
        script = f"""
import os
phase("Gates")
if os.path.exists({str(first)!r}):
    await wait_for_approval("Gate A")
if os.path.exists({str(second)!r}):
    await wait_for_approval("Gate B")
await shell("printf 'post\\n' >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_other_gate_reached"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause_reason"], "Gate A")
        gate_a = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]

        first.unlink()
        second.write_text("on", encoding="utf-8")
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        # Gate B takes the first occurrence key of this replay, which belongs to the still
        # pending Gate A; the changed prompt proves it is a different gate.
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
        self.assertEqual(_marker_lines(marker), [])
        self.assertEqual(self.store.get_node(wf_id, gate_a["node_id"])["status"], "waiting_input")
        keys = _nodes_by_key(self.store, wf_id)
        self.assertNotIn("approval:auto:2", keys, "no second approval may be granted or allocated")
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["status"], "completed")

    def test_explicit_prefixed_key_is_not_adopted_by_implicit_gate(self) -> None:
        marker = self.work / "explicit-prefix-marker.txt"
        script = f"""
await wait_for_approval("Review", step_key="approval:1")
await wait_for_approval("Review")
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_explicit_prefixed_key"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        nodes = _nodes_by_key(self.store, wf_id)
        self.assertEqual([n["node_id"] for n in nodes["approval:1"]], ["approval-0001"])

        second = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        # The explicit gate is approved at its reach point; the implicit gate must not
        # inherit it through pre-change adoption, so it pauses under its own node.
        self.assertEqual(second["status"], "paused")
        self.assertEqual(second["pause_reason"], "Review")
        self.assertEqual(_marker_lines(marker), [])
        explicit = self.store.get_node(wf_id, "approval-0001")
        self.assertEqual(explicit["status"], "completed")
        self.assertEqual(explicit["step_key"], "approval:1")
        implicit = _nodes_by_key(self.store, wf_id)["approval:auto:2"][0]
        self.assertEqual(implicit["status"], "waiting_input")
        self.assertNotEqual(implicit["node_id"], "approval-0001")

        done = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["done"])

    def test_explicit_prefixed_timer_is_not_adopted_by_implicit_timer(self) -> None:
        marker = self.work / "explicit-timer-marker.txt"
        past = time.time() - 60
        wake_at = time.time() + 3600
        script = f"""
await sleep_until({past!r}, step_key="sleep:1")
await sleep_until({wake_at!r})
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_explicit_prefixed_timer"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(_marker_lines(marker), [])
        timers = _nodes_by_key(self.store, wf_id)
        explicit = timers["sleep:1"][0]
        self.assertEqual(explicit["status"], "completed")
        pending = timers["sleep:auto:2"][0]
        self.assertEqual(pending["status"], "paused")

        # The implicit timer must not adopt the completed explicit timer whose key
        # merely looks like a pre-change key; the schedule is still not due.
        again = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(again["status"], "paused")
        self.assertEqual(_marker_lines(marker), [])
        self.assertEqual(self.store.get_node(wf_id, explicit["node_id"])["step_key"], "sleep:1")
        self.assertEqual(self.store.get_node(wf_id, pending["node_id"])["status"], "paused")
        self.assertEqual(self.store.get_node(wf_id, pending["node_id"])["step_key"], "sleep:auto:2")

    def _legacy_approval_node(self, node_id: str, seq: int, *, role: str, status: str) -> dict:
        now = time.time()
        node = {
            "node_id": node_id,
            "step_key": f"approval:{seq}",
            "parent_id": "phase-0001",
            "node_type": "step",
            "kind": "approval",
            "role": role,
            "status": status,
            "progress_note": role,
            "started_at": now,
        }
        if status == "completed":
            node.update({"output": {"approved": True}, "output_committed": True, "finished_at": now})
        return node

    def _legacy_timer_node(self, node_id: str, seq: int, *, reason: str, status: str) -> dict:
        now = time.time()
        node = {
            "node_id": node_id,
            "step_key": f"sleep:{seq}",
            "parent_id": "phase-0001",
            "node_type": "step",
            "kind": "timer",
            "role": reason,
            "status": status,
            "progress_note": reason,
            "started_at": now,
        }
        if status == "completed":
            node.update(
                {"output": {"woke_at": now, "resume_at": now}, "output_committed": True, "finished_at": now}
            )
        return node

    def test_three_identical_pre_change_approvals_keep_ambiguous_records(self) -> None:
        marker = self.work / "three-gates-marker.txt"
        script = f"""
phase("Gates")
await shell("true", step_key="prep")
await wait_for_approval("Continue?")
await wait_for_approval("Continue?")
await wait_for_approval("Continue?")
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_three_gates"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Gates"),
                self._prep_node(step_key="prep", cwd=self.work),
                self._legacy_approval_node("approval-0003", 3, role="Continue?", status="completed"),
                self._legacy_approval_node("approval-0005", 5, role="Continue?", status="completed"),
                self._legacy_approval_node("approval-0007", 7, role="Continue?", status="waiting_input"),
            ],
            pause_reason="Continue?",
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        approvals = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"}
        self.assertEqual(len(approvals), 3)
        self.assertEqual(
            [approvals[nid]["step_key"] for nid in ("approval-0003", "approval-0005", "approval-0007")],
            ["approval:3", "approval:5", "approval:7"],
        )
        self.assertEqual(approvals["approval-0007"]["status"], "waiting_input")

    def test_three_identical_pre_change_timers_keep_ambiguous_records(self) -> None:
        marker = self.work / "three-timers-marker.txt"
        wake_at = time.time() - 60
        script = f"""
phase("Timers")
await shell("true", step_key="prep")
await sleep_until({wake_at!r}, reason="cooldown")
await sleep_until({wake_at!r}, reason="cooldown")
await sleep_until({wake_at!r}, reason="cooldown")
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_three_timers"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Timers"),
                self._prep_node(step_key="prep", cwd=self.work),
                self._legacy_timer_node("timer-0003", 3, reason="cooldown", status="completed"),
                self._legacy_timer_node("timer-0005", 5, reason="cooldown", status="completed"),
                self._legacy_timer_node("timer-0007", 7, reason="cooldown", status="paused"),
            ],
            pause_reason="cooldown",
            resume_at=wake_at,
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        timers = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "timer"}
        self.assertEqual(len(timers), 3)
        self.assertEqual(
            [timers[nid]["step_key"] for nid in ("timer-0003", "timer-0005", "timer-0007")],
            ["sleep:3", "sleep:5", "sleep:7"],
        )
        self.assertEqual(timers["timer-0007"]["status"], "paused")

    def test_partially_migrated_pre_change_gate_does_not_prove_origin(self) -> None:
        marker = self.work / "partial-migration-marker.txt"
        script = f"""
phase("Gates")
await shell("true", step_key="prep")
await wait_for_approval("Continue?")
await wait_for_approval("Continue?")
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_partial_migration"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Gates"),
                self._prep_node(step_key="prep", cwd=self.work),
                self._legacy_approval_node("approval-0003", 3, role="Continue?", status="completed"),
                self._legacy_approval_node("approval-0005", 5, role="Continue?", status="waiting_input"),
            ],
            pause_reason="Continue?",
        )
        # A previous migration preserves the old key, but does not prove whether
        # that key was implicit or explicitly chosen by the workflow author.
        self.store.adopt_legacy_gate_key(
            wf_id, "approval-0003", legacy_key="approval:3", step_key="approval:auto:1", actor="tester"
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        approvals = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"}
        self.assertEqual(len(approvals), 2)
        self.assertEqual(approvals["approval-0003"]["step_key"], "approval:auto:1")
        self.assertEqual(approvals["approval-0005"]["step_key"], "approval:5")
        self.assertEqual(approvals["approval-0005"]["status"], "waiting_input")

    def test_new_gate_before_unbound_pre_change_gate_fails_closed(self) -> None:
        marker = self.work / "fresh-gate-marker.txt"
        script = f"""
phase("Gates")
await shell("true", step_key="prep")
await wait_for_approval("Continue?")
await wait_for_approval("Continue?")
await shell("printf 'done\\n' >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_fresh_before_legacy"
        now = time.time()
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                self._phase_node(role="Gates"),
                self._prep_node(step_key="prep", cwd=self.work),
                self._legacy_approval_node("approval-0003", 3, role="Continue?", status="waiting_input"),
                {
                    "node_id": "approval-0004",
                    "step_key": "approval:auto:1",
                    "parent_id": "phase-0001",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Continue?",
                    "status": "completed",
                    "progress_note": "Continue?",
                    "output": {"approved": True},
                    "output_committed": True,
                    "started_at": now,
                    "finished_at": now,
                },
            ],
            pause_reason="Continue?",
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [], "an unprovable gate identity must not run downstream work")
        approvals = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"}
        self.assertEqual(set(approvals), {"approval-0003", "approval-0004"})
        self.assertEqual(approvals["approval-0003"]["step_key"], "approval:3")
        self.assertEqual(approvals["approval-0004"]["step_key"], "approval:auto:1")
        self.assertEqual(self.store.get_workflow_run(wf_id)["error"]["code"], "gate_identity_ambiguous")

    def test_from_step_refuses_to_clear_verified_pending_gate(self) -> None:
        marker = self.work / "from-step-gate-marker.txt"
        script = f"""
phase("Prepare")
await shell("echo prep >> {shlex.quote(str(marker))}", step_key="prep")
await wait_for_approval("Review deploy")
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_from_step_pending_gate"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        gate = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        prep = _nodes_by_key(self.store, wf_id)["prep"][0]
        audit_before = self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid")
        events_before = len(self.store.list_events(wf_id)["events"])

        # The gate itself and an earlier step whose cutoff includes it must both refuse.
        for from_step in ("approval:auto:1", "prep"):
            with self.assertRaises(WorkflowError) as caught:
                asyncio.run(
                    engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True, clear_from_step=from_step)
                )
            self.assertEqual(caught.exception.code, "pending_gate_protected")
            self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
            self.assertEqual(_marker_lines(marker), ["prep"], "a refused clear must not run downstream work")
            gate_after = self.store.get_node(wf_id, gate["node_id"])
            self.assertEqual(gate_after["status"], "waiting_input")
            self.assertEqual(gate_after["step_key"], "approval:auto:1")
            self.assertFalse(gate_after["output_committed"])
            prep_after = self.store.get_node(wf_id, prep["node_id"])
            self.assertEqual(prep_after["status"], "completed")
            self.assertTrue(prep_after["output_committed"])
            # The clear runs inside the ownership claim, so a refusal rolls the claim back.
            run_rec = self.store.get_workflow_run(wf_id)
            self.assertEqual(run_rec["status"], "paused")
            self.assertEqual(run_rec["run_epoch"], 1)
            self.assertEqual(self.store.get_workflow_script_source(wf_id), script)
            self.assertEqual(self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid"), audit_before)
            self.assertEqual(len(self.store.list_events(wf_id)["events"]), events_before)

        done = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep", "post"])
        self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "completed")

    def test_cascade_checkpoint_clear_refuses_to_touch_pending_gate(self) -> None:
        marker = self.work / "cascade-marker.txt"
        value_file = self.work / "cascade-value.txt"
        value_file.write_text("one", encoding="utf-8")
        script = (
            'phase("Prepare")\n'
            f'with open({str(value_file)!r}, encoding="utf-8") as fh:\n'
            '    value = fh.read().strip()\n'
            f'await shell("echo prep-" + value + " >> {shlex.quote(str(marker))}", step_key="prep")\n'
            'await wait_for_approval("Review deploy")\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_cascade_pending_gate"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(_marker_lines(marker), ["prep-one"])
        gate = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        prep = _nodes_by_key(self.store, wf_id)["prep"][0]

        # Same source, changed external input: the checkpoint cascade would reach the gate.
        value_file.write_text("two", encoding="utf-8")
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "pending_gate_protected")
        self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
        self.assertEqual(_marker_lines(marker), ["prep-one"])
        self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "waiting_input")
        prep_after = self.store.get_node(wf_id, prep["node_id"])
        self.assertEqual(prep_after["status"], "completed")
        self.assertTrue(prep_after["output_committed"])
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["status"], "completed")

        value_file.write_text("one", encoding="utf-8")
        done = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["prep-one", "post"])
        self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "completed")

    def test_approve_pending_gate_requires_pending_state_and_matching_epoch(self) -> None:
        script = 'await wait_for_approval("Review")\nreturn {"ok": True}\n'
        wf_id = "wf_approve_guard"
        paused = asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        gate = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        epoch = self.store.get_workflow_run(wf_id)["run_epoch"]

        audit_before = self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid")
        events_before = len(self.store.list_events(wf_id)["events"])
        with self.assertRaises(WorkflowError) as stale:
            self.store.approve_pending_gate(wf_id, gate["node_id"], expected_epoch=epoch + 1, actor="tester")
        self.assertEqual(stale.exception.code, "stale_run_epoch")
        self.assertEqual(self.store.get_node(wf_id, gate["node_id"])["status"], "waiting_input")
        self.assertEqual(self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid"), audit_before)
        self.assertEqual(len(self.store.list_events(wf_id)["events"]), events_before)

        # An invalidated gate is not approvable, and the refusal writes nothing.
        self.store.upsert_node(wf_id, gate["node_id"], status="queued")
        audit_before = self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid")
        events_before = len(self.store.list_events(wf_id)["events"])
        with self.assertRaises(WorkflowError) as invalidated:
            self.store.approve_pending_gate(wf_id, gate["node_id"], expected_epoch=epoch, actor="tester")
        self.assertEqual(invalidated.exception.code, "gate_not_approvable")
        self.assertEqual(invalidated.exception.exit_code, EXIT_CONFLICT)
        node = self.store.get_node(wf_id, gate["node_id"])
        self.assertEqual(node["status"], "queued")
        self.assertFalse(node["output_committed"])
        self.assertIsNone(node["output"])
        self.assertEqual(self._audit_rows("SELECT action, target_id FROM audit_log ORDER BY rowid"), audit_before)
        self.assertEqual(len(self.store.list_events(wf_id)["events"]), events_before)

        self.store.upsert_node(wf_id, gate["node_id"], status="waiting_input")
        approved = self.store.approve_pending_gate(wf_id, gate["node_id"], expected_epoch=epoch, actor="tester")
        self.assertEqual(approved["status"], "completed")
        self.assertTrue(approved["output_committed"])
        self.assertEqual(approved["output"], {"approved": True})
        repeated = self.store.approve_pending_gate(wf_id, gate["node_id"], expected_epoch=epoch, actor="tester")
        self.assertEqual(repeated["status"], "completed")
        self.assertEqual(repeated["finished_at"], approved["finished_at"])

        # A completed gate whose approval was never committed is not an approval.
        self.store.upsert_node(wf_id, gate["node_id"], status="completed", output_committed=False)
        with self.assertRaises(WorkflowError) as uncommitted:
            self.store.approve_pending_gate(wf_id, gate["node_id"], expected_epoch=epoch, actor="tester")
        self.assertEqual(uncommitted.exception.code, "gate_not_approvable")

    def test_dynamic_prompt_suffix_must_match_the_recorded_digest(self) -> None:
        marker = self.work / "dynamic-prompt-marker.txt"
        tail_file = self.work / "prompt-tail.txt"
        tail_file.write_text("safe", encoding="utf-8")
        script = (
            f'with open({str(tail_file)!r}, encoding="utf-8") as fh:\n'
            '    tail = fh.read().strip()\n'
            'await wait_for_approval("X" * 200 + tail)\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_dynamic_prompt"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        gate = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        self.assertEqual(gate["progress_note"], "X" * 200)
        digest = gate["gate_detail_hash"]
        self.assertTrue(digest, "a new approval gate must persist a full-prompt digest")

        tail_file.write_text("unsafe", encoding="utf-8")
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
        self.assertEqual(_marker_lines(marker), [])
        still_pending = self.store.get_node(wf_id, gate["node_id"])
        self.assertEqual(still_pending["status"], "waiting_input")
        self.assertEqual(still_pending["progress_note"], "X" * 200)
        self.assertEqual(still_pending["gate_detail_hash"], digest)
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["status"], "completed")

        tail_file.write_text("safe", encoding="utf-8")
        done = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["post"])
        approved = self.store.get_node(wf_id, gate["node_id"])
        self.assertEqual(approved["status"], "completed")
        self.assertEqual(approved["gate_detail_hash"], digest)

    def test_completed_approval_checkpoint_revalidates_dynamic_prompt(self) -> None:
        marker = self.work / "completed-approval-post.txt"
        prompt_file = self.work / "completed-approval-prompt.txt"
        allow = self.work / "completed-approval-allow.txt"
        prompt_file.write_text("safe", encoding="utf-8")
        script = f'''
with open({str(prompt_file)!r}, encoding="utf-8") as fh:
    prompt = fh.read()
await wait_for_approval(prompt, step_key="gate")
await shell("test -e {shlex.quote(str(allow))}", step_key="required", check=True)
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
'''
        wf_id = "wf_completed_approval_changed_prompt"
        engine = self._engine()
        self.assertEqual(asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))["status"], "paused")
        with self.assertRaises(WorkflowError) as failed:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(failed.exception.code, "shell_failed")
        gate = _nodes_by_key(self.store, wf_id)["gate"][0]
        self.assertEqual(gate["status"], "completed")
        self.assertEqual(gate["output"], {"approved": True})
        prompt_file.write_text("dangerous", encoding="utf-8")
        allow.touch()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.context["reason"], "pending_gate_content_changed")
        self.assertEqual(_marker_lines(marker), [])
        after = self.store.get_node(wf_id, gate["node_id"])
        self.assertEqual(after["status"], "completed")
        self.assertEqual(after["gate_detail_hash"], gate["gate_detail_hash"])
        self.assertEqual(after["output"], gate["output"])
        prompt_file.write_text("safe", encoding="utf-8")
        replay = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(replay["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["post"])
        actions = [row[0] for row in self._audit_rows("SELECT action FROM audit_log ORDER BY rowid")]
        self.assertEqual(actions.count("workflow.approve_gate"), 1)

    def test_completed_approval_without_positive_output_is_not_reused(self) -> None:
        marker = self.work / "negative-approval-post.txt"
        script = f'''
await wait_for_approval("Review", step_key="gate")
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
'''
        wf_id = "wf_negative_approval_checkpoint"
        self._seed_legacy_paused_run(
            wf_id, script, nodes=[{
                "node_id": "approval-0001", "step_key": "gate", "kind": "approval", "node_type": "step",
                "role": "Review", "status": "completed", "progress_note": "Review",
                "output": {"approved": False}, "output_committed": True, "started_at": time.time(),
            }], pause_reason="test",
        )
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "gate_not_approvable")
        self.assertEqual(_marker_lines(marker), [])
        self.assertEqual(self.store.get_node(wf_id, "approval-0001")["output"], {"approved": False})

    def test_legacy_note_at_exact_truncation_boundary_is_unprovable(self) -> None:
        marker = self.work / "legacy-exact-200-post.txt"
        prompt_file = self.work / "legacy-exact-200-prompt.txt"
        prompt_file.write_text("X" * 200 + "old suffix", encoding="utf-8")
        script = f'''
with open({str(prompt_file)!r}, encoding="utf-8") as fh:
    prompt = fh.read()
await wait_for_approval(prompt)
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
'''
        wf_id = "wf_legacy_exact_200"
        self._seed_legacy_paused_run(
            wf_id, script, nodes=[{
                "node_id": "approval-0001", "step_key": "approval:1", "kind": "approval", "node_type": "step",
                "role": "X" * 64, "status": "waiting_input", "progress_note": "X" * 200,
                "started_at": time.time(),
            }], pause_reason="X" * 64,
        )
        prompt_file.write_text("X" * 200, encoding="utf-8")
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "gate_prompt_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        gate = self.store.get_node(wf_id, "approval-0001")
        self.assertEqual(gate["status"], "waiting_input")
        self.assertEqual(gate["step_key"], "approval:1")
        self.assertFalse(gate["output_committed"])

    def test_dynamic_or_aliased_explicit_legacy_key_cannot_be_inherited(self) -> None:
        for suffix, explicit in (
            ("dynamic", 'await wait_for_approval("Review", step_key="approval:" + str(1))'),
            ("alias", 'gate = wait_for_approval\nawait gate("Review", **{"step_key": "approval:" + str(1)})'),
        ):
            with self.subTest(case=suffix):
                marker = self.work / f"legacy-explicit-{suffix}-post.txt"
                past = time.time() - 60
                script = f'''
await sleep_until({past!r}, reason="cooldown", step_key="legacy-cooldown")
await wait_for_approval("Review")
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
{explicit}
return {{"ok": True}}
'''
                wf_id = f"wf_legacy_explicit_{suffix}"
                self._seed_legacy_paused_run(
                    wf_id, script, nodes=[
                        self._legacy_approval_node("approval-0001", 1, role="Review", status="completed"),
                        {**self._legacy_timer_node("timer-0001", 1, reason="cooldown", status="paused"),
                         "step_key": "legacy-cooldown"},
                    ], pause_reason="cooldown", resume_at=past,
                )
                with self.assertRaises(WorkflowError) as caught:
                    asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
                self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
                self.assertEqual(_marker_lines(marker), [])
                gate = self.store.get_node(wf_id, "approval-0001")
                self.assertEqual(gate["step_key"], "approval:1")
                self.assertEqual(gate["status"], "completed")
                self.assertEqual(gate["output"], {"approved": True})
                self.assertFalse(any(e["kind"] == "node.key_migrated" for e in self.store.list_events(wf_id)["events"]))

    def test_approval_rejects_existing_shell_or_timer_key_without_mutation(self) -> None:
        for kind, first in (
            ("shell", 'await shell("true", step_key="shared")'),
            ("timer", 'await sleep_until(0, step_key="shared")'),
        ):
            with self.subTest(kind=kind):
                marker = self.work / f"kind-collision-{kind}.txt"
                script = f'''
{first}
await wait_for_approval("Review", step_key="shared")
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
'''
                wf_id = f"wf_gate_kind_{kind}"
                with self.assertRaises(WorkflowError) as caught:
                    asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id))
                self.assertEqual(caught.exception.code, "gate_kind_mismatch")
                self.assertEqual(_marker_lines(marker), [])
                nodes = _nodes_by_key(self.store, wf_id)["shared"]
                self.assertEqual(len(nodes), 1)
                self.assertEqual(nodes[0]["kind"], kind)
                self.assertEqual(nodes[0]["status"], "completed")
                self.assertTrue(nodes[0]["output_committed"])

    def test_legacy_truncated_prompt_fails_closed_instead_of_approving_by_prefix(self) -> None:
        marker = self.work / "legacy-long-prompt-marker.txt"
        script = (
            'await wait_for_approval("X" * 200 + "tail")\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_legacy_long_prompt"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                {
                    "node_id": "approval-0001",
                    "step_key": "approval:1",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "X" * 64,
                    "status": "waiting_input",
                    "progress_note": "X" * 200,
                    "started_at": time.time(),
                }
            ],
            pause_reason="X" * 64,
        )

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.context["reason"], "gate_prompt_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        pending = self.store.get_node(wf_id, "approval-0001")
        self.assertEqual(pending["status"], "waiting_input")
        self.assertEqual(pending["step_key"], "approval:1")
        self.assertIsNone(pending["gate_detail_hash"])
        self.assertNotEqual(self.store.get_workflow_run(wf_id)["status"], "completed")

    def test_recomputed_timer_time_cannot_move_the_recorded_deadline(self) -> None:
        marker = self.work / "timer-authority-marker.txt"
        deadline_file = self.work / "deadline.txt"
        original = time.time() + 3600
        deadline_file.write_text(str(original), encoding="utf-8")
        script = (
            f'with open({str(deadline_file)!r}, encoding="utf-8") as fh:\n'
            '    target = float(fh.read().strip())\n'
            'await sleep_until(target, reason="cooldown")\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_timer_authority"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        timer = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]
        self.assertAlmostEqual(self.store.get_workflow_run(wf_id)["resume_at"], original, delta=0.01)
        self.assertAlmostEqual(timer["gate_deadline_at"], original, delta=0.01)

        for recomputed in (time.time() - 60, original + 3600):
            deadline_file.write_text(str(recomputed), encoding="utf-8")
            again = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
            self.assertEqual(again["status"], "paused")
            self.assertAlmostEqual(again["resume_at"], original, delta=0.01)
            self.assertEqual(_marker_lines(marker), [])
            current = self.store.get_node(wf_id, timer["node_id"])
            self.assertEqual(current["status"], "paused")
            self.assertAlmostEqual(current["gate_deadline_at"], original, delta=0.01)

    def test_relative_timer_recomputation_keeps_the_first_deadline(self) -> None:
        marker = self.work / "relative-timer-marker.txt"
        script = (
            "import time\n"
            'await sleep_until(time.time() + 60, reason="cooldown")\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_relative_timer"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        recorded = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]["gate_deadline_at"]
        self.assertIsNotNone(recorded)
        self.assertAlmostEqual(paused["resume_at"], recorded, delta=0.01)

        # Every resume recomputes now+60, which is later than the first plan; the
        # original deadline stays authoritative instead of drifting forward.
        again = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(again["status"], "paused")
        self.assertAlmostEqual(again["resume_at"], recorded, delta=0.01)
        self.assertEqual(_marker_lines(marker), [])
        timer = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]
        self.assertEqual(timer["status"], "paused")
        self.assertAlmostEqual(timer["gate_deadline_at"], recorded, delta=0.01)

    def test_timer_completes_at_the_recorded_deadline_and_does_not_repause_on_replay(self) -> None:
        marker = self.work / "timer-expiry-marker.txt"
        deadline_file = self.work / "deadline-expiry.txt"
        original = time.time() + 0.4
        deadline_file.write_text(str(original), encoding="utf-8")
        script = (
            f'with open({str(deadline_file)!r}, encoding="utf-8") as fh:\n'
            '    target = float(fh.read().strip())\n'
            'await sleep_until(target, reason="cooldown")\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_timer_expiry"
        engine = self._engine()
        paused = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id))
        self.assertEqual(paused["status"], "paused")
        timer = _nodes_by_key(self.store, wf_id)["sleep:auto:1"][0]
        self.assertAlmostEqual(timer["gate_deadline_at"], original, delta=0.01)

        # An early resume recomputes a past deadline but must re-pause at the recorded one.
        deadline_file.write_text(str(time.time() - 60), encoding="utf-8")
        early = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(early["status"], "paused")
        self.assertAlmostEqual(early["resume_at"], original, delta=0.01)
        self.assertEqual(_marker_lines(marker), [])

        time.sleep(max(0.0, original - time.time()) + 0.1)
        done = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["post"])
        fired = self.store.get_node(wf_id, timer["node_id"])
        self.assertEqual(fired["status"], "completed")
        self.assertEqual(fired["output"]["resume_at"], original)
        self.assertAlmostEqual(fired["gate_deadline_at"], original, delta=0.01)

        # Replaying the completed timer with a recomputed future time must not pause again.
        deadline_file.write_text(str(time.time() + 3600), encoding="utf-8")
        replay = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(replay["status"], "completed")
        self.assertEqual(_marker_lines(marker), ["post"])
        self.assertEqual(self.store.get_node(wf_id, timer["node_id"])["status"], "completed")

    def test_legacy_timer_without_a_single_authoritative_deadline_fails_closed(self) -> None:
        marker = self.work / "legacy-timer-ambiguity-marker.txt"
        future = time.time() + 3600
        script = f"""
await sleep_until({future!r}, reason="cooldown", step_key="legacy-cooldown")
await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_timer_no_deadline"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[{**self._legacy_timer_node("timer-0001", 1, reason="cooldown", status="paused"),
                    "step_key": "legacy-cooldown"}],
            pause_reason="cooldown",
        )
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(self._engine().run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.code, "gate_identity_ambiguous")
        self.assertEqual(caught.exception.context["reason"], "timer_deadline_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        self.assertEqual(self.store.get_node(wf_id, "timer-0001")["status"], "paused")

        two = (
            f'await sleep_until({future!r}, reason="first", step_key="legacy-first")\n'
            f'await sleep_until({future!r}, reason="second", step_key="legacy-second")\n'
            f'await shell("echo post >> {shlex.quote(str(marker))}", step_key="post")\n'
            'return {"ok": True}\n'
        )
        wf_id = "wf_legacy_timer_two_pending"
        self._seed_legacy_paused_run(
            wf_id,
            two,
            nodes=[
                {**self._legacy_timer_node("timer-0001", 1, reason="first", status="paused"),
                 "step_key": "legacy-first"},
                {**self._legacy_timer_node("timer-0003", 3, reason="second", status="paused"),
                 "step_key": "legacy-second"},
            ],
            pause_reason="first",
            resume_at=future,
        )
        with self.assertRaises(WorkflowError) as ambiguous:
            asyncio.run(self._engine().run_script(two, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(ambiguous.exception.code, "gate_identity_ambiguous")
        self.assertEqual(ambiguous.exception.context["reason"], "timer_deadline_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        self.assertEqual(self.store.get_node(wf_id, "timer-0001")["status"], "paused")
        self.assertEqual(self.store.get_node(wf_id, "timer-0003")["status"], "paused")

    def test_pre_change_explicit_shaped_approval_without_origin_is_not_reused(self) -> None:
        marker = self.work / "legacy-explicit-approval-marker.txt"
        script = f"""
await wait_for_approval("Review", step_key="approval:1")
await wait_for_approval("Review")
await shell("echo done >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_explicit_approval"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                {
                    "node_id": "approval-0001",
                    "step_key": "approval:1",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review",
                    "status": "waiting_input",
                    "progress_note": "Review",
                    "started_at": time.time(),
                }
            ],
            pause_reason="Review",
        )
        self.assertNotIn("approval-0001", self.store.load_gate_identity(wf_id)["key_origins"])
        engine = self._engine()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        gate = self.store.get_node(wf_id, "approval-0001")
        self.assertEqual(gate["status"], "waiting_input")
        self.assertEqual(gate["step_key"], "approval:1")
        self.assertFalse(gate["output_committed"])
        self.assertEqual(len([n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"]), 1)

    def test_pre_change_completed_explicit_approval_stays_bound_to_its_explicit_key(self) -> None:
        marker = self.work / "legacy-completed-explicit-approval-marker.txt"
        script = f"""
await wait_for_approval("Review", step_key="approval:1")
await wait_for_approval("Review")
await shell("echo done >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_completed_explicit_approval"
        now = time.time()
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                {
                    "node_id": "approval-0001",
                    "step_key": "approval:1",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review",
                    "status": "completed",
                    "progress_note": "Review",
                    "output": {"approved": True},
                    "output_committed": True,
                    "started_at": now,
                    "finished_at": now,
                },
                {
                    "node_id": "approval-0002",
                    "step_key": "approval:2",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review",
                    "status": "waiting_input",
                    "progress_note": "Review",
                    "started_at": now,
                },
            ],
            pause_reason="Review",
        )
        self.assertNotIn("approval-0001", self.store.load_gate_identity(wf_id)["key_origins"])
        engine = self._engine()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        approvals = {n["node_id"]: n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"}
        self.assertEqual(set(approvals), {"approval-0001", "approval-0002"})
        self.assertEqual(approvals["approval-0001"]["step_key"], "approval:1")
        self.assertEqual(approvals["approval-0001"]["status"], "completed")
        self.assertEqual(approvals["approval-0002"]["step_key"], "approval:2")
        self.assertEqual(approvals["approval-0002"]["status"], "waiting_input")

    def test_pre_change_explicit_shaped_timer_without_origin_is_not_reused(self) -> None:
        marker = self.work / "legacy-explicit-timer-marker.txt"
        past = time.time() - 60
        future = time.time() + 1.0
        script = f"""
await sleep_until({past!r}, step_key="sleep:1")
await sleep_until({future!r})
await shell("echo done >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_explicit_timer"
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                {
                    "node_id": "timer-0001",
                    "step_key": "sleep:1",
                    "node_type": "step",
                    "kind": "timer",
                    "role": "Scheduled Wake",
                    "status": "paused",
                    "progress_note": "Scheduled Wake",
                    "started_at": time.time(),
                }
            ],
            pause_reason="Scheduled Wake",
            resume_at=past,
        )
        self.assertNotIn("timer-0001", self.store.load_gate_identity(wf_id)["key_origins"])
        engine = self._engine()
        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        timer = self.store.get_node(wf_id, "timer-0001")
        self.assertEqual(timer["status"], "paused")
        self.assertEqual(timer["step_key"], "sleep:1")
        self.assertEqual(len([n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "timer"]), 1)

    def test_pre_change_completed_explicit_gate_is_not_adopted_before_its_explicit_reach(self) -> None:
        marker = self.work / "legacy-completed-explicit-marker.txt"
        past = time.time() - 60
        script = f"""
await sleep_until({past!r}, reason="cooldown", step_key="legacy-cooldown")
await wait_for_approval("Review")
await wait_for_approval("Review", step_key="approval:1")
await shell("echo done >> {shlex.quote(str(marker))}", step_key="done")
return {{"ok": True}}
"""
        wf_id = "wf_legacy_completed_explicit"
        now = time.time()
        self._seed_legacy_paused_run(
            wf_id,
            script,
            nodes=[
                {
                    "node_id": "approval-0001",
                    "step_key": "approval:1",
                    "node_type": "step",
                    "kind": "approval",
                    "role": "Review",
                    "status": "completed",
                    "progress_note": "Review",
                    "output": {"approved": True},
                    "output_committed": True,
                    "started_at": now,
                    "finished_at": now,
                },
                {
                    "node_id": "timer-0001",
                    "step_key": "legacy-cooldown",
                    "node_type": "step",
                    "kind": "timer",
                    "role": "cooldown",
                    "status": "paused",
                    "progress_note": "cooldown",
                    "started_at": now,
                },
            ],
            pause_reason="cooldown",
            resume_at=past,
        )
        # The pre-change engine recorded no key origin, so the explicit key looks
        # exactly like an implicit pre-change gate.
        identity = self.store.load_gate_identity(wf_id)
        self.assertNotIn("approval-0001", identity["key_origins"])
        self.assertEqual([n["node_id"] for n in identity["legacy"]["approval"]], ["approval-0001"])

        engine = self._engine()
        second = asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(second["status"], "paused")
        self.assertEqual(_marker_lines(marker), [])
        # The implicit occurrence must not migrate and consume the explicit gate's
        # already recorded approval, even though the explicit call is later in the script.
        explicit = self.store.get_node(wf_id, "approval-0001")
        self.assertEqual(explicit["status"], "completed")
        self.assertEqual(explicit["step_key"], "approval:1")
        implicit = _nodes_by_key(self.store, wf_id)["approval:auto:1"][0]
        self.assertNotEqual(implicit["node_id"], "approval-0001")
        self.assertEqual(implicit["status"], "waiting_input")

        with self.assertRaises(WorkflowError) as caught:
            asyncio.run(engine.run_script(script, name=wf_id, wf_id=wf_id, resume=True))
        self.assertEqual(caught.exception.context["reason"], "legacy_gate_origin_unprovable")
        self.assertEqual(_marker_lines(marker), [])
        approvals = [n for n in self.store.get_graph(wf_id)["nodes"] if n["kind"] == "approval"]
        self.assertEqual(len(approvals), 2)
        self.assertTrue(all(n["status"] == "completed" for n in approvals))
        self.assertEqual(self.store.get_node(wf_id, "approval-0001")["step_key"], "approval:1")


class OwnershipClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "wf"
        self.work = Path(self.tmp.name) / "work"
        self.work.mkdir()
        self.store = WorkflowStore(self.root)
        self._children: list[subprocess.Popen] = []
        self.addCleanup(self._kill_children)

    def _kill_children(self) -> None:
        for child in self._children:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)

    def _live_owner(self) -> int:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self._children.append(child)
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(child.pid, 0)
                return child.pid
            except ProcessLookupError:
                time.sleep(0.02)
        self.fail("live owner helper process did not start")

    def _seed_run(
        self,
        wf_id: str,
        script: str,
        *,
        owner_pid: int | None = None,
        prep_output: dict | None = None,
    ) -> Path:
        script_file = self.work / f"{wf_id}.py"
        script_file.write_text(script, encoding="utf-8")
        self.store.create_workflow_run(
            wf_id=wf_id,
            name=wf_id,
            script_path=str(script_file),
            script_sha256=hashlib.sha256(script.encode("utf-8")).hexdigest()[:16],
            script_source=script,
            cwd=str(self.work),
            owner_pid=owner_pid,
            args={},
            max_concurrency=2,
            actor="tester",
        )
        if prep_output is not None:
            now = time.time()
            self.store.upsert_node(
                wf_id,
                "step-0001",
                step_key="prep",
                input_hash="seed-hash",
                kind="shell",
                role="prep",
                status="completed",
                output=prep_output,
                output_committed=True,
                started_at=now,
                finished_at=now,
            )
        return script_file

    def test_live_owner_rejects_cli_resume_and_from_step_without_side_effects(self) -> None:
        script = 'await shell("echo should-not-run", step_key="prep")\nreturn {"ok": True}\n'
        owner_pid = self._live_owner()
        self._seed_run(
            "wf_live_cli",
            script,
            owner_pid=owner_pid,
            prep_output={"returncode": 0, "output": "seed"},
        )
        self.store.request_cancel_workflow("wf_live_cli", actor="tester")
        before_run = self.store.get_workflow_run("wf_live_cli")
        before_node = self.store.get_node("wf_live_cli", "step-0001")
        self.assertEqual(before_run["status"], "cancelling")
        self.assertIsNotNone(before_run["cancel_requested_at"])
        self.assertEqual(before_run["owner_pid"], owner_pid)

        code, env = _run_cli(["resume", "wf_live_cli", "--from-step", "prep"], root=self.root)
        self.assertEqual(code, EXIT_CONFLICT)
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "already_running")

        after_run = self.store.get_workflow_run("wf_live_cli")
        after_node = self.store.get_node("wf_live_cli", "step-0001")
        self.assertEqual(after_run["status"], "cancelling")
        self.assertEqual(after_run["cancel_requested_at"], before_run["cancel_requested_at"])
        self.assertEqual(after_run["owner_pid"], owner_pid)
        self.assertEqual(after_run["run_epoch"], before_run["run_epoch"])
        self.assertEqual(after_node["status"], "completed")
        self.assertEqual(after_node["output"], before_node["output"])
        self.assertTrue(after_node["output_committed"])
        self.assertEqual(after_node["input_hash"], "seed-hash")

    def test_rpc_resume_refuses_live_owner_before_spawning(self) -> None:
        script = 'await shell("echo should-not-run", step_key="prep")\nreturn {"ok": True}\n'
        owner_pid = self._live_owner()
        self._seed_run("wf_live_rpc", script, owner_pid=owner_pid)
        before = self.store.get_workflow_run("wf_live_rpc")
        server = WorkflowRpcServer(self.store)
        with self.assertRaises(WorkflowError) as ctx:
            server.handle_request(
                "workflow.control", {"wf_id": "wf_live_rpc", "action": "resume"}, readonly=False
            )
        self.assertEqual(ctx.exception.code, "already_running")
        self.assertEqual(ctx.exception.exit_code, EXIT_CONFLICT)
        after = self.store.get_workflow_run("wf_live_rpc")
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["owner_pid"], owner_pid)
        self.assertEqual(after["run_epoch"], before["run_epoch"])
        self.assertFalse((self.root / "logs" / "wf_live_rpc.log").exists())

    def test_two_concurrent_resume_processes_execute_exactly_once(self) -> None:
        marker = self.work / "concurrent-marker.txt"
        release = self.work / "concurrent-release"
        wait_loop = f"while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.05; done"
        append = f"printf 'run\\n' >> {shlex.quote(str(marker))}"
        shell_cmd = f"{append}; {wait_loop}"
        script = f"""
await wait_for_approval("Go")
await shell(
    {json.dumps(shell_cmd)},
    step_key="once",
)
return {{"ok": True}}
"""
        script_file = self.work / "concurrent.py"
        script_file.write_text(script, encoding="utf-8")
        code, env = _run_cli(["run", str(script_file), "--cwd", str(self.work)], root=self.root)
        self.assertEqual(code, EXIT_OK)
        wf_id = env["data"]["workflow"]["wf_id"]
        self.assertEqual(env["data"]["workflow"]["status"], "paused")
        self.assertEqual(_marker_lines(marker), [])

        plugin_src = Path(corral_workflow.__file__).resolve().parents[1]
        child_env = os.environ.copy()
        child_env["PYTHONPATH"] = str(plugin_src) + (
            os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else ""
        )
        argv = [
            sys.executable,
            "-m",
            "corral_workflow",
            "workflow",
            "--root",
            str(self.root),
            "resume",
            wf_id,
            "--json",
        ]
        procs = [
            subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env)
            for _ in range(2)
        ]
        results: list[tuple[int | None, str, str]] = []
        first_code: int | None = None
        try:
            # The winner blocks inside the shell until `release` exists; the loser
            # must exit with the ownership conflict while the winner is still alive.
            deadline = time.time() + 10
            while time.time() < deadline:
                if any(p.poll() is not None for p in procs):
                    break
                time.sleep(0.02)
            release.write_text("go", encoding="utf-8")
            for proc in procs:
                out, err = proc.communicate(timeout=60)
                results.append(
                    (proc.returncode, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace"))
                )
            first_code = next(
                (code for code, _, _ in results if code is not None and code != 0),
                None,
            )
        finally:
            if not release.exists():
                release.write_text("go", encoding="utf-8")
            for proc in procs:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)

        self.assertEqual(first_code, EXIT_CONFLICT, results)
        codes = sorted(code for code, _, _ in results if code is not None)
        self.assertEqual(codes, [EXIT_OK, EXIT_CONFLICT], results)
        conflict_envs = [json.loads(out) for code, out, _ in results if code == EXIT_CONFLICT]
        self.assertEqual(conflict_envs[0]["error"]["code"], "already_running")
        self.assertEqual(_marker_lines(marker), ["run"], results)
        run = self.store.get_workflow_run(wf_id)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["run_epoch"], 2)

    def test_cli_from_step_still_invalidates_and_replays_after_claim(self) -> None:
        marker = self.work / "from-step-marker.txt"
        script_file = self.work / "from-step.py"
        script_file.write_text(
            f"""
phase("Steps")
await shell("echo s1 >> " + {json.dumps(str(marker))}, step_key="s1")
await shell("echo s2 >> " + {json.dumps(str(marker))}, step_key="s2")
return {{"ok": True}}
""",
            encoding="utf-8",
        )
        code, env = _run_cli(["run", str(script_file), "--cwd", str(self.work)], root=self.root)
        wf_id = env["data"]["workflow"]["wf_id"]
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(_marker_lines(marker), ["s1", "s2"])
        s1_id = _nodes_by_key(self.store, wf_id)["s1"][0]["node_id"]

        code, env = _run_cli(["resume", wf_id, "--from-step", "s1"], root=self.root)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(env["data"]["workflow"]["status"], "completed")
        self.assertEqual(env["data"]["workflow"]["run_epoch"], 2)
        self.assertEqual(_marker_lines(marker), ["s1", "s2", "s1", "s2"])
        # Clearing from a step key reuses the same node identities; it does not
        # allocate duplicates or lose the downstream node.
        by_key = _nodes_by_key(self.store, wf_id)
        self.assertEqual(by_key["s1"][0]["node_id"], s1_id)
        self.assertEqual(len(by_key["s1"]), 1)
        self.assertEqual(len(by_key["s2"]), 1)

    def test_dead_owner_and_terminal_replay_remain_resumable(self) -> None:
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=30)
        with self.assertRaises(ProcessLookupError):
            os.kill(dead.pid, 0)
        marker = self.work / "dead-marker.txt"
        append_cmd = f"printf 'ok\\n' >> {shlex.quote(str(marker))}"
        script = f'await shell({json.dumps(append_cmd)}, step_key="prep")\nreturn {{"ok": True}}\n'
        self._seed_run("wf_dead_owner", script, owner_pid=dead.pid)
        engine = WorkflowEngine(self.store, auto_scan=False)
        resumed = asyncio.run(engine.run_script(script, name="dead", wf_id="wf_dead_owner", resume=True))
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["run_epoch"], 2)
        self.assertIsNone(resumed["owner_pid"])
        self.assertEqual(_marker_lines(marker), ["ok"])

        # Intentional terminal replay still works and reuses the checkpoint.
        replayed = asyncio.run(engine.run_script(script, name="dead", wf_id="wf_dead_owner", resume=True))
        self.assertEqual(replayed["status"], "completed")
        self.assertEqual(replayed["run_epoch"], 3)
        self.assertEqual(_marker_lines(marker), ["ok"])


if __name__ == "__main__":
    unittest.main()
