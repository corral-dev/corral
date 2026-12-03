"""On-demand newline-delimited JSON-RPC over stdio for ``corral-workflow``.

Bridged lazily by ``corral remote`` when paired desktop/mobile clients open
the Workflows workspace. Runs with zero reverse imports from ``corral``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from corral_workflow.errors import EXIT_CONFLICT, EXIT_USAGE, WorkflowError
from corral_workflow.store import WorkflowStore, _pid_alive

_OUTPUT_PREVIEW_MAX_BYTES = 64 * 1024
_ERROR_MESSAGE_MAX_CHARS = 400
_POLL_INTERVAL_SEC = 1.0


def cancel_workflow_run(
    store: WorkflowStore,
    wf_id: str,
    *,
    actor: str,
    wait: float = 5.0,
    force: bool = False,
) -> dict[str, Any]:
    """Request cancellation on ``wf_id``, signal live owner PID, and settle terminal status."""
    res = store.request_cancel_workflow(wf_id, actor=actor)
    wf_rec = res["workflow"]
    owner_pid = res.get("owner_pid")
    if not res["already_terminal"] and res["owner_alive"] and owner_pid:
        try:
            os.kill(owner_pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + max(0.0, float(wait))
        while time.monotonic() < deadline:
            wf_rec = store.get_workflow_run(wf_id)
            if wf_rec["status"] in {"cancelled", "completed", "failed"}:
                break
            if not _pid_alive(owner_pid):
                wf_rec = store.finalize_cancelled_workflow(wf_id, actor=actor)
                break
            time.sleep(0.05)
        else:
            wf_rec = store.get_workflow_run(wf_id)
            if wf_rec["status"] not in {"cancelled", "completed", "failed"}:
                if not _pid_alive(owner_pid):
                    wf_rec = store.finalize_cancelled_workflow(wf_id, actor=actor)
                elif force:
                    try:
                        os.kill(owner_pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    kill_deadline = time.monotonic() + 1.0
                    while time.monotonic() < kill_deadline and _pid_alive(owner_pid):
                        time.sleep(0.05)
                    if not _pid_alive(owner_pid):
                        wf_rec = store.finalize_cancelled_workflow(wf_id, actor=actor)
    return {
        "workflow": wf_rec,
        "cancel_confirmed": wf_rec["status"] == "cancelled",
        "already_terminal": res["already_terminal"],
    }


def compact_run_summary(run: dict[str, Any]) -> dict[str, Any]:
    """Strip bulky ``result`` blobs while keeping progress, timing, and error summary."""
    err = run.get("error")
    compact_err = None
    if isinstance(err, dict):
        msg = str(err.get("message") or "")
        if len(msg) > _ERROR_MESSAGE_MAX_CHARS:
            msg = msg[:_ERROR_MESSAGE_MAX_CHARS] + "…"
        compact_err = {
            "code": str(err.get("code") or "error"),
            "message": msg,
        }
    return {
        "wf_id": run["wf_id"],
        "name": run["name"],
        "status": run["status"],
        "active_phase": run.get("active_phase"),
        "cwd": run.get("cwd"),
        "initiator_session_ref": run.get("initiator_session_ref"),
        "run_epoch": int(run.get("run_epoch") or 1),
        "pause_reason": run.get("pause_reason"),
        "resume_at": run.get("resume_at"),
        "deadline_at": run.get("deadline_at"),
        "counts": run.get("counts")
        or {
            "total": 0,
            "queued": 0,
            "running": 0,
            "waiting_input": 0,
            "blocked": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
        },
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "elapsed_ms": run.get("elapsed_ms"),
        "updated_at": run.get("updated_at"),
        "error": compact_err,
    }


def _slim_resolved(resolved: Any, requested: Any) -> tuple[dict[str, Any] | None, bool, str | None]:
    if not isinstance(resolved, dict):
        return None, False, None
    attempts = resolved.get("attempts") if isinstance(resolved.get("attempts"), list) else []
    slim: dict[str, Any] = {
        "target_id": resolved.get("target_id"),
        "runtime": resolved.get("runtime"),
        "model": resolved.get("model"),
        "attempt_count": len(attempts),
    }
    degraded = bool(resolved.get("degraded"))
    degraded_reason = resolved.get("degraded_reason")
    if not degraded and isinstance(requested, dict):
        req_rt = requested.get("runtime")
        res_rt = resolved.get("runtime")
        req_target = requested.get("target_id")
        res_target = resolved.get("target_id")
        if req_rt and res_rt and req_rt != res_rt:
            degraded = True
            degraded_reason = degraded_reason or f"fallback from {req_rt}"
        elif req_target and res_target and req_target != res_target and not str(req_target).startswith("cap:"):
            degraded = True
            degraded_reason = degraded_reason or f"fallback from {req_target}"
    if not degraded and len(attempts) > 1:
        degraded = True
        degraded_reason = degraded_reason or f"recovered after {len(attempts)} attempts"
    slim["degraded"] = degraded
    if degraded_reason:
        slim["degraded_reason"] = str(degraded_reason)[:200]
    return slim, degraded, (str(degraded_reason)[:200] if degraded_reason else None)


def compact_node_summary(node: dict[str, Any]) -> dict[str, Any]:
    """Bounded topology/live-status projection for DAG canvas rendering."""
    requested = node.get("requested") if isinstance(node.get("requested"), dict) else None
    slim_req = None
    if requested is not None:
        slim_req = {
            "capability": requested.get("capability") or requested.get("profile"),
            "target_id": requested.get("target_id"),
            "runtime": requested.get("runtime"),
            "model": requested.get("model"),
        }
    slim_res, degraded, degraded_reason = _slim_resolved(node.get("resolved"), requested)
    err = node.get("error")
    compact_err = None
    if isinstance(err, dict):
        msg = str(err.get("message") or "")
        if len(msg) > _ERROR_MESSAGE_MAX_CHARS:
            msg = msg[:_ERROR_MESSAGE_MAX_CHARS] + "…"
        compact_err = {
            "code": str(err.get("code") or "error"),
            "message": msg,
        }
    note = node.get("progress_note")
    if isinstance(note, str) and len(note) > 200:
        note = note[:200] + "…"
    return {
        "node_id": node["node_id"],
        "step_key": node.get("step_key"),
        "parent_id": node.get("parent_id"),
        "node_type": node["node_type"],
        "kind": node["kind"],
        "role": node["role"],
        "status": node["status"],
        "requested": slim_req,
        "resolved": slim_res,
        "observed": node.get("observed") if isinstance(node.get("observed"), dict) else None,
        "degraded": degraded,
        "degraded_reason": degraded_reason,
        "output_committed": bool(node.get("output_committed")),
        "has_output": node.get("output") is not None,
        "session_ref": node.get("session_ref"),
        "keepalive_name": node.get("keepalive_name"),
        "attempt": int(node.get("attempt") or 0),
        "progress_note": note,
        "error": compact_err,
        "started_at": node.get("started_at"),
        "finished_at": node.get("finished_at"),
        "duration_ms": node.get("duration_ms"),
    }


def _bounded_output_preview(output: Any) -> tuple[str | None, bool]:
    if output is None:
        return None, False
    if isinstance(output, str):
        raw = output
    else:
        raw = json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True)
    encoded = raw.encode("utf-8")
    if len(encoded) <= _OUTPUT_PREVIEW_MAX_BYTES:
        return raw, False
    truncated = encoded[:_OUTPUT_PREVIEW_MAX_BYTES].decode("utf-8", errors="ignore")
    return truncated + "\n… [truncated]", True


class WorkflowRpcServer:
    """Line-delimited JSON-RPC handler & event poller backed by ``WorkflowStore``."""

    def __init__(self, store: WorkflowStore, *, emit_fn=None) -> None:
        self.store = store
        self._emit_fn = emit_fn
        self._write_lock = threading.Lock()
        self._watch_lock = threading.Lock()
        self._watch_list_params: dict[str, Any] | None = None
        self._last_list_sig: str | None = None
        self._watched_graphs: dict[str, str | None] = {}
        self._stop_event = threading.Event()
        self._poller: threading.Thread | None = None

    def _emit_frame(self, frame: dict[str, Any]) -> None:
        if self._emit_fn is not None:
            self._emit_fn(frame)
            return
        line = json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _ensure_poller(self) -> None:
        if self._poller is not None and self._poller.is_alive():
            return
        self._poller = threading.Thread(target=self._poll_loop, daemon=True, name="corral-wf-rpc-poll")
        self._poller.start()

    def _list_payload(self, params: dict[str, Any]) -> dict[str, Any]:
        self.store.reconcile_interrupted_runs()
        status = params.get("status")
        if status is not None:
            status = str(status).strip() or None
        limit = max(1, min(int(params.get("limit") or 50), 200))
        runs = self.store.list_workflow_runs(status=status, limit=limit)
        return {"workflows": [compact_run_summary(r) for r in runs]}

    def _graph_payload(self, wf_id: str) -> dict[str, Any]:
        self.store.reconcile_interrupted_runs(wf_id)
        graph = self.store.get_graph(wf_id)
        next_cursor = 0
        try:
            events_info = self.store.list_events(wf_id, after=0, limit=500)
            next_cursor = int(events_info.get("next_cursor") or 0)
        except Exception:
            next_cursor = 0
        return {
            "kind": "graph_snapshot",
            "workflow": compact_run_summary(graph["workflow"]),
            "nodes": [compact_node_summary(n) for n in graph["nodes"]],
            "edges": graph["edges"],
            "next_cursor": next_cursor,
        }

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(_POLL_INTERVAL_SEC):
            with self._watch_lock:
                watch_params = dict(self._watch_list_params) if self._watch_list_params is not None else None
                watched_ids = list(self._watched_graphs.keys())
            if watch_params is None and not watched_ids:
                continue

            if watch_params is not None:
                try:
                    payload = self._list_payload(watch_params)
                    sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                    emit = False
                    with self._watch_lock:
                        if self._watch_list_params is not None and sig != self._last_list_sig:
                            self._last_list_sig = sig
                            emit = True
                    if emit:
                        self._emit_frame({"event": True, "channel": "workflows", "data": payload})
                except Exception:
                    pass

            for wf_id in watched_ids:
                try:
                    payload = self._graph_payload(wf_id)
                    sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                    emit = False
                    with self._watch_lock:
                        if wf_id in self._watched_graphs and sig != self._watched_graphs[wf_id]:
                            self._watched_graphs[wf_id] = sig
                            emit = True
                    if emit:
                        self._emit_frame(
                            {"event": True, "channel": f"workflow:{wf_id}", "data": payload}
                        )
                except Exception:
                    pass

    def handle_request(self, method: str, params: dict[str, Any], *, readonly: bool = False) -> dict[str, Any]:
        if method == "workflow.list":
            return self._list_payload(params)

        if method == "workflow.watch":
            payload = self._list_payload(params)
            sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            with self._watch_lock:
                self._watch_list_params = {
                    "status": params.get("status"),
                    "limit": params.get("limit") or 50,
                }
                self._last_list_sig = sig
            self._ensure_poller()
            return payload

        if method == "workflow.unwatch":
            with self._watch_lock:
                self._watch_list_params = None
                self._last_list_sig = None
            return {"ok": True}

        if method == "workflow.subscribe":
            wf_id = str(params.get("wf_id") or "").strip()
            if not wf_id:
                raise WorkflowError("usage_error", "Missing required parameter 'wf_id'.", EXIT_USAGE)
            payload = self._graph_payload(wf_id)
            sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            with self._watch_lock:
                self._watched_graphs[wf_id] = sig
            self._ensure_poller()
            return payload

        if method == "workflow.unsubscribe":
            wf_id = str(params.get("wf_id") or "").strip()
            if wf_id:
                with self._watch_lock:
                    self._watched_graphs.pop(wf_id, None)
            return {"ok": True}

        if method == "workflow.step.detail":
            wf_id = str(params.get("wf_id") or "").strip()
            node_id = str(params.get("node_id") or "").strip()
            if not wf_id or not node_id:
                raise WorkflowError("usage_error", "Parameters 'wf_id' and 'node_id' are required.", EXIT_USAGE)
            node = self.store.get_node(wf_id, node_id)
            preview, truncated = _bounded_output_preview(node.get("output"))
            compact_node = compact_node_summary(node)
            compact_node["worktree_path"] = node.get("worktree_path")
            return {
                "node": compact_node,
                "output_preview": preview,
                "output_truncated": truncated,
            }

        if method == "workflow.control":
            if readonly:
                raise WorkflowError(
                    "unauthorized",
                    "Read-only pairing cannot modify or cancel workflows.",
                    EXIT_USAGE,
                )
            wf_id = str(params.get("wf_id") or "").strip()
            action = str(params.get("action") or "").strip().lower()
            if not wf_id or not action:
                raise WorkflowError("usage_error", "Parameters 'wf_id' and 'action' are required.", EXIT_USAGE)
            actor = "remote-client"
            if action == "cancel":
                wait = float(params.get("wait") or 5.0)
                force = bool(params.get("force", False))
                res = cancel_workflow_run(self.store, wf_id, actor=actor, wait=wait, force=force)
                return {
                    "wf_id": wf_id,
                    "action": "cancel",
                    "cancel_confirmed": res["cancel_confirmed"],
                    "already_terminal": res["already_terminal"],
                    "workflow": compact_run_summary(res["workflow"]),
                }
            if action in {"resume", "resume_from_step", "override_target"}:
                run_rec = self.store.get_workflow_run(wf_id)
                live_owner = self.store.live_owner(wf_id)
                if live_owner is not None:
                    raise WorkflowError(
                        "already_running",
                        f"Workflow '{wf_id}' is already owned by live process {live_owner['owner_pid']}.",
                        EXIT_CONFLICT,
                        hint="Wait for the current owner to finish or cancel the workflow before resuming.",
                        retryable=True,
                        context={"wf_id": wf_id, **live_owner},
                    )
                argv = [
                    sys.executable,
                    "-m",
                    "corral_workflow",
                    "workflow",
                    "--root",
                    str(self.store.root),
                    "resume",
                    wf_id,
                    "--json",
                ]
                if self.store.get_workflow_script_source(wf_id) is not None:
                    argv.append("--use-saved-script")
                step_key = str(params.get("step_key") or "").strip()
                target = str(params.get("target") or "").strip()
                if action in {"resume_from_step", "override_target"} and not step_key:
                    raise WorkflowError("usage_error", f"Action '{action}' requires 'step_key'.", EXIT_USAGE)
                if action == "resume_from_step" and step_key:
                    argv.extend(["--from-step", step_key])
                if action == "override_target":
                    if not target:
                        raise WorkflowError("usage_error", "Action 'override_target' requires 'target'.", EXIT_USAGE)
                    argv.extend(["--override-target", f"{step_key}={target}"])
                    if bool(params.get("from_step", True)):
                        argv.extend(["--from-step", step_key])
                logs_dir = self.store.root / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                with open(logs_dir / f"{wf_id}.log", "ab") as log_fp:
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=log_fp,
                        stderr=subprocess.STDOUT,
                        cwd=run_rec.get("cwd") or os.getcwd(),
                        start_new_session=True,
                        close_fds=True,
                    )
                pid = proc.pid
                proc._child_created = False
                return {
                    "wf_id": wf_id,
                    "action": action,
                    "status": "resuming",
                    "pid": pid,
                }
            raise WorkflowError("usage_error", f"Unsupported workflow.control action: {action}", EXIT_USAGE)

        raise WorkflowError("usage_error", f"Unknown workflow RPC method: {method}", EXIT_USAGE)

    def serve_stdio(self, stdin=None) -> int:
        stream = stdin if stdin is not None else sys.stdin
        try:
            for raw_line in stream:
                line = raw_line.strip()
                if not line:
                    continue
                req_id = 0
                try:
                    req = json.loads(line)
                    if not isinstance(req, dict):
                        raise ValueError("Request frame must be a JSON object.")
                    req_id = int(req.get("id") or 0)
                    method = str(req.get("method") or "")
                    params = req.get("params") if isinstance(req.get("params"), dict) else {}
                    readonly = bool(req.get("readonly", False))
                    data = self.handle_request(method, params, readonly=readonly)
                    self._emit_frame({"id": req_id, "ok": True, "data": data})
                except WorkflowError as exc:
                    self._emit_frame(
                        {
                            "id": req_id,
                            "ok": False,
                            "error": {"code": exc.code, "message": exc.message},
                        }
                    )
                except Exception as exc:
                    self._emit_frame(
                        {
                            "id": req_id,
                            "ok": False,
                            "error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"},
                        }
                    )
        finally:
            self.stop()
        return 0

    def stop(self) -> None:
        self._stop_event.set()
        if self._poller is not None and self._poller.is_alive() and threading.current_thread() is not self._poller:
            self._poller.join(timeout=1.5)


def run_rpc_stdio(store: WorkflowStore) -> int:
    server = WorkflowRpcServer(store)
    return server.serve_stdio()
