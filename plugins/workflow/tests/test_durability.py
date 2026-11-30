"""Tests for Phase 2.5 lightweight multi-day durability & in-node session resume."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from corral_workflow.engine import AgentBackend, AgentSessionRef, BackendTurnOutcome, WorkflowEngine
from corral_workflow.errors import WorkflowError
from corral_workflow.store import SCHEMA_VERSION, WorkflowStore


class _ResumableFakeBackend(AgentBackend):
    """Fake backend recording create_session vs resume_session calls and prompts."""

    def __init__(self, store: WorkflowStore) -> None:
        self.store = store
        self.created: list[dict[str, Any]] = []
        self.resumed: list[dict[str, Any]] = []
        self.prompts: list[str] = []

    async def create_session(
        self,
        *,
        runtime: str,
        cwd: str,
        model: str | None,
        wf_id: str,
        node_id: str,
        actor: str,
    ) -> AgentSessionRef:
        idx = len(self.created) + 1
        ref = f"{runtime}:fresh-{idx}"
        self.created.append({"runtime": runtime, "cwd": cwd, "ref": ref, "node_id": node_id})
        return AgentSessionRef(session_id=ref, runtime=runtime, session_ref=ref, keepalive_name=ref, model=model)

    async def resume_session(
        self,
        *,
        session_ref: str,
        keepalive_name: str | None,
        runtime: str,
        cwd: str,
        model: str | None,
        wf_id: str,
        node_id: str,
        actor: str,
    ) -> AgentSessionRef | None:
        self.resumed.append({"runtime": runtime, "cwd": cwd, "session_ref": session_ref, "node_id": node_id})
        return AgentSessionRef(
            session_id=session_ref,
            runtime=runtime,
            session_ref=session_ref,
            keepalive_name=keepalive_name or session_ref,
            model=model,
        )

    async def run_turn(
        self,
        session: AgentSessionRef,
        *,
        prompt: str,
        request_id: str,
        timeout: float | None,
        actor: str,
    ) -> BackendTurnOutcome:
        self.prompts.append(prompt)
        # Commit structured output directly into the workflow store for the current running node.
        parts = request_id.split(":")
        wf_id, node_id = parts[0], parts[1]
        self.store.commit_step_output(wf_id, node_id, {"ok": True, "via": session.session_ref}, actor=actor)
        return BackendTurnOutcome(
            state="completed",
            final_response='{"ok": true}',
            observed_runtime=session.runtime,
            observed_model=session.model,
            session_ref=session.session_ref,
            keepalive_name=session.keepalive_name,
            had_tool_activity=True,
        )

    async def close_session(self, session: AgentSessionRef, *, actor: str) -> None:
        return None


class MultiDayDurabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "wf"
        self.store = WorkflowStore(self.root)

    def _seed_targets(self) -> None:
        self.store.replace_inventory_targets(
            [
                {
                    "id": "pi-default",
                    "kind": "runtime",
                    "runtime": "pi",
                    "model": "default",
                    "available": True,
                    "capabilities": ["code-review"],
                },
                {
                    "id": "codex-default",
                    "kind": "runtime",
                    "runtime": "codex",
                    "model": "gpt-6.2-sol",
                    "available": True,
                    "capabilities": ["code-review"],
                },
            ]
        )

    def test_schema_v4_migration_and_run_epoch_fencing(self) -> None:
        # Build a legacy v2 DB without v3/v4 columns and verify automatic migration.
        self.root.mkdir(parents=True, exist_ok=True)
        db = self.root / "workflows.sqlite3"
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE workflow_runs (
                wf_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                script_path TEXT,
                script_sha256 TEXT,
                script_source TEXT,
                cwd TEXT,
                args_json TEXT NOT NULL,
                status TEXT NOT NULL,
                active_phase TEXT,
                max_concurrency INTEGER NOT NULL,
                owner_pid INTEGER,
                cancel_requested_at REAL,
                result_json TEXT,
                error_json TEXT,
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE workflow_nodes (
                wf_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                step_key TEXT,
                input_hash TEXT,
                parent_id TEXT,
                node_type TEXT NOT NULL,
                kind TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT NOT NULL,
                requested_json TEXT,
                resolved_json TEXT,
                observed_json TEXT,
                schema_json TEXT,
                output_json TEXT,
                output_committed INTEGER NOT NULL DEFAULT 0,
                session_ref TEXT,
                keepalive_name TEXT,
                worktree_path TEXT,
                attempt INTEGER NOT NULL DEFAULT 0,
                progress_note TEXT,
                error_json TEXT,
                started_at REAL,
                finished_at REAL,
                duration_ms INTEGER,
                updated_at REAL NOT NULL,
                PRIMARY KEY (wf_id, node_id)
            );
            CREATE TABLE workflow_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                wf_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                node_id TEXT,
                payload_json TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE audit_log (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target_id TEXT NOT NULL,
                before_version TEXT,
                after_version TEXT,
                detail_json TEXT,
                timestamp REAL NOT NULL,
                timestamp_utc TEXT NOT NULL
            );
            PRAGMA user_version=2;
            """
        )
        conn.close()

        run1 = self.store.create_workflow_run(
            wf_id="wf_epoch",
            name="epoch-test",
            script_path=None,
            script_sha256=None,
            args={},
            max_concurrency=4,
            actor="tester",
        )
        self.assertEqual(run1["run_epoch"], 1)
        with self.store.connection() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

        # Resume increments epoch to 2; stale epoch 1 writes must be rejected.
        run2 = self.store.set_workflow_owner("wf_epoch", 12345, clear_cancel=True, actor="tester")
        self.assertEqual(run2["run_epoch"], 2)
        self.assertFalse(self.store.touch_heartbeat("wf_epoch", expected_epoch=1))
        self.assertTrue(self.store.touch_heartbeat("wf_epoch", expected_epoch=2))

        with self.assertRaises(WorkflowError) as ctx:
            self.store.update_workflow_run("wf_epoch", status="completed", finished=True, expected_epoch=1)
        self.assertEqual(ctx.exception.code, "stale_run_epoch")

        with self.assertRaises(WorkflowError) as ctx2:
            self.store.upsert_node("wf_epoch", "n1", status="completed", expected_epoch=1)
        self.assertEqual(ctx2.exception.code, "stale_run_epoch")

    def test_reconcile_interrupted_runs_marks_dead_owner_and_preserves_session_ref(self) -> None:
        self.store.create_workflow_run(
            wf_id="wf_dead",
            name="dead-owner",
            script_path=None,
            script_sha256=None,
            owner_pid=99999999,
            args={},
            max_concurrency=4,
            actor="tester",
        )
        self.store.upsert_node(
            "wf_dead",
            "step-1",
            step_key="audit",
            kind="agent",
            role="Auditor",
            status="running",
            session_ref="pi:ses_alive_ctx",
            keepalive_name="ses_alive_ctx",
        )

        reconciled = self.store.reconcile_interrupted_runs()
        self.assertEqual(reconciled, ["wf_dead"])
        run = self.store.get_workflow_run("wf_dead")
        self.assertEqual(run["status"], "interrupted")
        self.assertIsNone(run["owner_pid"])
        node = self.store.get_node("wf_dead", "step-1")
        self.assertEqual(node["status"], "interrupted")
        self.assertEqual(node["session_ref"], "pi:ses_alive_ctx")

    def test_wait_for_approval_and_sleep_until_zero_process_pause_and_resume(self) -> None:
        script = """
phase("1. Prep")
s1 = await shell("echo step1", step_key="s1")
await wait_for_approval("Approve deploy to prod", step_key="gate1")
phase("2. After Approval")
s2 = await shell("echo step2", step_key="s2")
return {"s1": s1.ok, "s2": s2.ok}
"""
        engine = WorkflowEngine(self.store, auto_scan=False)
        paused = asyncio.run(engine.run_script(script, name="approval-wf", wf_id="wf_appr"))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause_reason"], "Approve deploy to prod")
        self.assertIsNone(paused["owner_pid"])

        # Resuming approves the waiting gate, hits s1 checkpoint, and finishes cleanly.
        completed = asyncio.run(engine.run_script(script, name="approval-wf", wf_id="wf_appr", resume=True))
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["result"], {"s1": True, "s2": True})
        self.assertEqual(completed["run_epoch"], 2)

        # Verify sleep_until pauses for future timestamps and proceeds once elapsed.
        future_ts = time.time() + 3600
        sleep_script = f"""
await sleep_until({future_ts}, step_key="wake1", reason="wait until tomorrow")
return {{"woke": True}}
"""
        slept = asyncio.run(engine.run_script(sleep_script, name="sleep-wf", wf_id="wf_sleep"))
        self.assertEqual(slept["status"], "paused")
        self.assertAlmostEqual(slept["resume_at"], future_ts, places=1)

        past_script = f"""
r = await sleep_until({time.time() - 5}, step_key="wake2", reason="already due")
return r
"""
        woke = asyncio.run(engine.run_script(past_script, name="wake-wf", wf_id="wf_wake"))
        self.assertEqual(woke["status"], "completed")
        self.assertTrue(woke["result"]["woke"])

    def test_deadline_guardrail_pauses_run_cleanly(self) -> None:
        script = """
await shell("sleep 1.2", step_key="slow")
return {"done": True}
"""
        engine = WorkflowEngine(self.store, auto_scan=False)
        paused = asyncio.run(
            engine.run_script(script, name="deadline-wf", wf_id="wf_deadline", max_runtime_s=0.15)
        )
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause_reason"], "deadline_exceeded")

    def test_in_node_session_resume_handoff_and_fresh_override(self) -> None:
        self._seed_targets()
        script = """
res = await agent("Review calc.py", runtime="pi", step_key="rev", schema={"type": "object"})
return res.value
"""
        # 1. Seed an interrupted uncommitted node with a pi session_ref.
        self.store.create_workflow_run(
            wf_id="wf_in_node",
            name="in-node-resume",
            script_path=None,
            script_sha256=None,
            script_source=script,
            cwd=str(self.root),
            args={},
            max_concurrency=4,
            actor="tester",
        )
        self.store.upsert_node(
            "wf_in_node",
            "step-old",
            step_key="rev",
            kind="agent",
            role="Review calc.py",
            status="interrupted",
            resolved={"target_id": "pi-default", "runtime": "pi", "model": "default"},
            session_ref="pi:ses_prev_99",
            keepalive_name="ses_prev_99",
            output_committed=False,
        )

        # Same-runtime resume should invoke resume_session (NOT create_session).
        backend = _ResumableFakeBackend(self.store)
        engine = WorkflowEngine(self.store, backend=backend, auto_scan=False)
        done = asyncio.run(engine.run_script(script, name="in-node-resume", wf_id="wf_in_node", resume=True))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(backend.resumed), 1)
        self.assertEqual(backend.resumed[0]["session_ref"], "pi:ses_prev_99")
        self.assertEqual(len(backend.created), 0)
        self.assertIn("previous run was interrupted", backend.prompts[0].lower())

        # 2. Cross-runtime handoff when switched from pi -> codex via override_targets.
        self.store.create_workflow_run(
            wf_id="wf_handoff",
            name="handoff-test",
            script_path=None,
            script_sha256=None,
            script_source=script,
            cwd=str(self.root),
            args={},
            max_concurrency=4,
            actor="tester",
        )
        self.store.upsert_node(
            "wf_handoff",
            "step-old",
            step_key="rev",
            kind="agent",
            role="Review calc.py",
            status="interrupted",
            resolved={"target_id": "pi-default", "runtime": "pi", "model": "default"},
            session_ref="pi:ses_prev_handoff",
            keepalive_name="ses_prev_handoff",
            output_committed=False,
        )
        backend2 = _ResumableFakeBackend(self.store)
        engine2 = WorkflowEngine(self.store, backend=backend2, auto_scan=False)
        with patch("corral_workflow.engine.build_handoff_context", return_value="SUMMARY: found bug on line 4"):
            done2 = asyncio.run(
                engine2.run_script(
                    script,
                    name="handoff-test",
                    wf_id="wf_handoff",
                    resume=True,
                    override_targets={"rev": "codex-default"},
                )
            )
        self.assertEqual(done2["status"], "completed")
        self.assertEqual(len(backend2.resumed), 0)
        self.assertEqual(len(backend2.created), 1)
        self.assertEqual(backend2.created[0]["runtime"], "codex")
        self.assertIn("SUMMARY: found bug on line 4", backend2.prompts[0])

        # 3. --fresh (fresh_steps=True) starts a clean session even on same runtime.
        self.store.create_workflow_run(
            wf_id="wf_fresh",
            name="fresh-test",
            script_path=None,
            script_sha256=None,
            script_source=script,
            cwd=str(self.root),
            args={},
            max_concurrency=4,
            actor="tester",
        )
        self.store.upsert_node(
            "wf_fresh",
            "step-old",
            step_key="rev",
            kind="agent",
            role="Review calc.py",
            status="interrupted",
            resolved={"target_id": "pi-default", "runtime": "pi", "model": "default"},
            session_ref="pi:ses_prev_fresh",
            keepalive_name="ses_prev_fresh",
            output_committed=False,
        )
        backend3 = _ResumableFakeBackend(self.store)
        engine3 = WorkflowEngine(self.store, backend=backend3, auto_scan=False)
        done3 = asyncio.run(
            engine3.run_script(script, name="fresh-test", wf_id="wf_fresh", resume=True, fresh_steps=True)
        )
        self.assertEqual(done3["status"], "completed")
        self.assertEqual(len(backend3.resumed), 0)
        self.assertEqual(len(backend3.created), 1)


if __name__ == "__main__":
    unittest.main()
