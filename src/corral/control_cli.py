"""``corral run …``: submit or create delegated work, then observe it durably.

Writes record intent first and hand execution to a detached supervisor
(``corral.control_worker``); every read is side-effect free and never starts,
repairs or reclaims anything.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from agent_session_control.supervisor import file_lock, lock_held

from corral.control import (
    NO_SENDER,
    build_agent_text,
    caller_identity,
    control_capability,
    detect_sender,
    fresh_plan,
    resolve_sender,
    resolve_target,
    self_target,
    target_payload,
    validate_directory,
    validate_prompt,
)
from corral.control_store import (
    EXIT_CONFLICT,
    EXIT_NOT_FOUND,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    MAX_ACTIVE_RUNS,
    SETTLED,
    ControlError,
    RunStore,
    digest,
)
from corral.runtime.registry import ACTIVE_RUNTIME_IDS

_SUPERVISOR_CONFIRM = 4.0
_WAIT_POLL = 0.5
_MAX_WAIT = 600
# A2A quotas count live, unsettled runs. A target's queued runs share one
# supervisor owner, so these bounds stop a loop before it can occupy every
# machine-wide execution slot or generate an unbounded model-turn backlog.
MAX_A2A_ACTOR_RUNS = 4
MAX_A2A_TARGET_RUNS = 4
MAX_A2A_HOPS = 4
MAX_A2A_QUEUE_TIMEOUT = 120


def _bin() -> str:
    from corral.agent_api import _bin as agent_bin

    return agent_bin()


def _ok(data) -> dict:
    from corral.agent_api import _ok as agent_ok

    return agent_ok(data)


def _read_prompt(args) -> str:
    inline, path = getattr(args, "prompt", None), getattr(args, "prompt_file", None)
    if bool(inline) == bool(path):
        raise ControlError("usage_error", "Pass exactly one of --prompt or --prompt-file.", EXIT_USAGE)
    if inline:
        return validate_prompt(inline)
    if path == "-":
        if sys.stdin.isatty():
            raise ControlError("usage_error", "--prompt-file - needs piped stdin.", EXIT_USAGE)
        return validate_prompt(sys.stdin.read())
    try:
        with open(path, encoding="utf-8") as handle:
            return validate_prompt(handle.read())
    except OSError as exc:
        raise ControlError("usage_error", f"Cannot read --prompt-file: {exc}", EXIT_USAGE) from exc


def _key(args) -> str:
    key = str(getattr(args, "idempotency_key", "") or "").strip()
    if not key or len(key) > 200 or any(ord(c) < 32 for c in key):
        raise ControlError("usage_error", "--idempotency-key must be 1-200 printable characters.", EXIT_USAGE,
                           hint="Use a stable key per intended delegation, e.g. review-2026-10-20-p0-login.")
    return key


def _supervisor_alive(store: RunStore, run_id: str) -> bool:
    from corral.control_worker import lock_held

    if lock_held(store, "run:" + run_id):
        return True
    try:
        record = store.get(run_id, private=True)
    except ControlError:
        return False
    spec = record.get("spec") or {}
    target = spec.get("session_ref") if spec.get("mode") == "submit" else None
    # Additional runs on one target converge on its queue owner. They do not
    # need their own process or heartbeat to be supervised.
    return bool(target and lock_held(store, "target-supervisor:" + target))


def _spawn_supervisor(store: RunStore, run_id: str) -> bool:
    """Start the detached owner and confirm its heartbeat; never runs on dry-run."""
    logs = store.root / "logs"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {k: v for k, v in os.environ.items()
           if k not in {"CORRAL_SESSION_ID", "SC_SESSION_ID", "CORRAL_RUNTIME", "SC_RUNTIME"}}
    record = store.get(run_id, private=True)
    argv = [sys.executable, "-m", "corral.control_worker", run_id]
    if (record.get("spec") or {}).get("mode") == "submit":
        argv.append("--target-queue")
    with open(logs / f"{run_id}.log", "ab") as log:
        subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            cwd=str(store.root), env=env, start_new_session=True, close_fds=True,
        )
    deadline = time.monotonic() + _SUPERVISOR_CONFIRM
    while time.monotonic() < deadline:
        if _supervisor_alive(store, run_id):
            return True
        time.sleep(0.1)
    return False


def _next(run_id: str) -> list[str]:
    exe = _bin()
    return [f"{exe} run wait {run_id} --timeout 120", f"{exe} run status {run_id}",
            f"{exe} run events {run_id} --after 0"]


DELIVERY_MEANINGS = {
    "accepted": "accepted locally and queued; NOT yet sent to the target session",
    "dispatching": "preparing target terminal and composing input",
    "input_submitted": "typed into target terminal; waiting for native history confirmation",
    "native_recorded": "confirmed recorded in the target session's native history",
    "rejected": "rejected before any input was sent to the target session",
    "uncertain": "delivery outcome could not be confirmed; inspect native history before retrying",
    "unknown": "delivery outcome could not be confirmed; inspect native history before retrying",
}

_STALLED_BLOCKER_SECONDS = 300.0


def _run_queue_diagnostics(store: RunStore, record: dict, *, sup_alive: bool, compact: bool) -> dict:
    run_id = record["run_id"]
    delivery = record.get("delivery")
    execution = record.get("execution")
    settled = execution in SETTLED
    on_busy = record.get("on_busy")
    queue_timeout = record.get("queue_timeout")
    if (on_busy is None or queue_timeout is None) and (not settled or not compact) and store.exists():
        try:
            spec = (store.get(run_id, private=True)).get("spec") or {}
            if on_busy is None:
                on_busy = spec.get("on_busy")
            if queue_timeout is None:
                queue_timeout = spec.get("queue_timeout")
        except Exception:  # noqa: BLE001 - read projection best effort
            pass
    queue_timeout_val = int(queue_timeout) if queue_timeout is not None else None
    now = time.time()
    queue_expires_at: float | None = None
    queue_remaining_s: float | None = None
    blocked_by: dict | None = None
    if not settled and delivery == "accepted" and execution == "queued":
        if queue_timeout_val and queue_timeout_val > 0 and record.get("created_at") is not None:
            queue_expires_at = float(record["created_at"]) + float(queue_timeout_val)
            queue_remaining_s = round(max(0.0, queue_expires_at - now), 1)
        target_ref = str(record.get("session_ref") or "")
        if target_ref and not target_ref.startswith("run:") and store.exists():
            try:
                pending = store.for_target(target_ref)
            except ControlError:
                pending = []
            if pending and pending[0]["run_id"] != run_id:
                blocker = pending[0]
                b_id = blocker["run_id"]
                b_created = blocker.get("created_at")
                b_updated = blocker.get("updated_at")
                blocked_by = {
                    "run_id": b_id,
                    "delivery": blocker.get("delivery"),
                    "execution": blocker.get("execution"),
                    "attribution": blocker.get("attribution"),
                    "supervisor_alive": _supervisor_alive(store, b_id),
                    "age_s": round(max(0.0, now - float(b_created)), 1) if b_created is not None else None,
                    "idle_s": round(max(0.0, now - float(b_updated)), 1) if b_updated is not None else None,
                }
    queue_reason = (
        (record.get("queue_reason") or ("earlier_run_on_session" if blocked_by else None))
        if execution == "queued"
        else None
    )
    queued_behind = (
        (record.get("queued_behind") or (blocked_by["run_id"] if blocked_by else None))
        if execution == "queued"
        else None
    )
    warnings: list[dict] = []
    if not settled:
        if record.get("attribution") == "mixed":
            warnings.append(
                {
                    "code": "mixed_attribution_active",
                    "message": (
                        f"Foreign input mixed into {run_id}; wait for completion or run "
                        f"`{_bin()} run recover {run_id}` if stalled."
                    ),
                }
            )
        if blocked_by:
            b_id = blocked_by["run_id"]
            if blocked_by.get("attribution") == "mixed":
                warnings.append(
                    {
                        "code": "blocked_by_mixed_attribution",
                        "blocker_run_id": b_id,
                        "message": f"Queued behind {b_id}, whose bound turn has mixed attribution.",
                    }
                )
            if not blocked_by.get("supervisor_alive"):
                warnings.append(
                    {
                        "code": "blocked_by_dead_supervisor",
                        "blocker_run_id": b_id,
                        "message": f"Queued behind {b_id}, whose supervisor is not running; inspect/recover {b_id}.",
                    }
                )
            idle_s = blocked_by.get("idle_s")
            if idle_s is not None and idle_s >= _STALLED_BLOCKER_SECONDS:
                warnings.append(
                    {
                        "code": "blocked_by_stalled_run",
                        "blocker_run_id": b_id,
                        "idle_s": idle_s,
                        "message": f"Queued behind {b_id}, which has had no status update for {int(idle_s)}s.",
                    }
                )
        if queue_remaining_s == 0.0 and queue_timeout_val and queue_timeout_val > 0:
            warnings.append(
                {
                    "code": "queue_timeout_elapsed",
                    "message": "Queue timeout elapsed while queued; the run will settle as queue_expired.",
                }
            )
        if not sup_alive and (
            delivery != "accepted"
            or (
                not blocked_by
                and record.get("created_at") is not None
                and (now - float(record["created_at"])) > 10.0
            )
        ):
            warnings.append(
                {
                    "code": "supervisor_not_running",
                    "message": f"No live supervisor owns {run_id}; run `{_bin()} run recover {run_id}`.",
                }
            )
    return {
        "on_busy": on_busy,
        "queue_timeout": queue_timeout_val,
        "queue_expires_at": queue_expires_at,
        "queue_remaining_s": queue_remaining_s,
        "blocked_by": blocked_by,
        "queue_reason": queue_reason,
        "queued_behind": queued_behind,
        "warnings": warnings,
    }


def public_run(store: RunStore, record: dict, *, compact: bool = False) -> dict:
    """The stable run view; heartbeat freshness and lock ownership are reported separately."""
    run_id = record["run_id"]
    sup = record.get("supervisor") or None
    sup_alive = _supervisor_alive(store, run_id) if record.get("execution") not in SETTLED else False
    diag = _run_queue_diagnostics(store, record, sup_alive=sup_alive, compact=compact)
    view = {
        "run_id": run_id, "version": record["version"], "mode": record.get("mode"),
        "runtime": record.get("runtime"), "session_ref": record.get("session_ref"),
        "cwd": record.get("cwd"), "delivery": record.get("delivery"),
        "delivery_meaning": DELIVERY_MEANINGS.get(str(record.get("delivery") or ""), ""),
        "execution": record.get("execution"),
        "acceptance": record.get("acceptance", "unverified"), "settled": record.get("execution") in SETTLED,
        "questions": record.get("questions") or [], "error": record.get("error"),
        "requested_model": record.get("requested_model"), "observed_model": record.get("observed_model"),
        "attribution": record.get("attribution"), "turn_id": record.get("turn_id"),
        "from_agent": record.get("from_agent"), "last_from_agent": record.get("last_from_agent"),
        "chain_id": record.get("chain_id"), "parent_run_id": record.get("parent_run_id"),
        "hop": record.get("hop"), "reply_consumed": record.get("reply_consumed", False),
        "report_back": record.get("report_back"),
        "model_check": record.get("model_check"), "finality": record.get("finality"),
        "on_busy": diag["on_busy"],
        "queue_timeout": diag["queue_timeout"],
        "queue_expires_at": diag["queue_expires_at"],
        "queue_remaining_s": diag["queue_remaining_s"],
        "queue_reason": diag["queue_reason"],
        "queued_behind": diag["queued_behind"],
        "blocked_by": diag["blocked_by"],
        "created_at": record.get("created_at"), "updated_at": record.get("updated_at"),
        "supervisor": {
            "alive": sup_alive,
            "pid": sup.get("pid") if sup else None,
            "heartbeat_at": sup.get("heartbeat_at") if sup else None,
        },
    }
    report = record.get("report_back") or {}
    reply_id = report.get("run_id") if isinstance(report, dict) and report.get("state") == "sent" else None
    if reply_id:
        reply_view = {"run_id": reply_id, "delivery": None, "execution": None, "error": None}
        try:
            reply = store.get(reply_id)
        except ControlError:
            pass
        else:
            reply_view.update({key: reply.get(key) for key in ("delivery", "execution", "error")})
        view["report_back_delivery"] = reply_view
    if diag["warnings"]:
        view["warnings"] = diag["warnings"]
    if not compact:
        messages = store.messages(run_id)
        view["messages"] = messages[-20:]
        view["messages_truncated"] = len(messages) > 20
        view["host"] = record.get("host")
        view["history_path"] = record.get("history_path")
    return view


# -- writes ----------------------------------------------------------------------


def _is_a2a(record: dict) -> bool:
    # ``from_agent`` on a create run records who launched the session; the
    # creation brief itself is owner input, not peer mail (2026-11-10).
    return bool(record.get("a2a") or (record.get("mode") == "submit" and record.get("from_agent")))


def _find_reply_parent(store: RunStore, sender: str, target: str) -> dict | None:
    """Newest unanswered delivered message from target to this sender."""
    if not store.exists():
        return None
    for record in store.recent(500, None):
        if record.get("mode") != "submit" or not _is_a2a(record):
            continue
        if record.get("session_ref") != sender or record.get("from_agent") != target:
            continue
        if record.get("reply_consumed"):
            continue
        if record.get("delivery") not in {"input_submitted", "native_recorded"}:
            continue
        if record.get("execution") in {"failed", "interrupted", "unknown"}:
            continue
        return record
    return None


def _reply_lineage(store: RunStore, spec: dict) -> tuple[dict, int] | None:
    parent_id = spec.get("parent_run_id")
    if not parent_id:
        return None
    inferred = bool(spec.get("_inferred_parent"))
    try:
        parent = store.get(parent_id)
    except ControlError:
        if inferred:
            return None
        raise ControlError("invalid_reply_parent", f"Unknown parent run: {parent_id}", EXIT_USAGE) from None
    valid = (
        parent.get("mode") == "submit"
        and parent.get("session_ref") == spec.get("from_agent")
        and parent.get("from_agent") == spec.get("session_ref")
        and parent.get("delivery") in {"input_submitted", "native_recorded"}
        and parent.get("execution") not in {"interrupted", "unknown"}
    )
    if not valid:
        if inferred:
            return None
        raise ControlError(
            "invalid_reply_parent",
            "The parent run is not a delivered peer message from this target to the current sender.",
            EXIT_CONFLICT,
        )
    if parent.get("reply_consumed"):
        if inferred:
            return None
        raise ControlError("reply_already_consumed", f"The reply grant for {parent_id} was already used.",
                           EXIT_CONFLICT)
    hop = int(parent.get("hop") or 1) + 1
    if hop > MAX_A2A_HOPS:
        raise ControlError(
            "chain_budget_exhausted",
            f"This A2A chain already reached {MAX_A2A_HOPS} hops; start a new chain with a consolidated brief.",
            EXIT_CONFLICT,
            details={"parent_run_id": parent_id, "chain_id": parent.get("chain_id") or parent_id, "hop": hop},
        )
    return parent, hop


def _apply_lineage(store: RunStore, key: str, spec: dict, initial: dict) -> None:
    lineage = _reply_lineage(store, spec)
    spec.pop("_inferred_parent", None)
    if lineage is None:
        spec["chain_id"] = spec.get("chain_id") or key
        spec["hop"] = int(spec.get("hop") or 1)
    else:
        parent, hop = lineage
        spec["parent_run_id"] = parent["run_id"]
        spec["chain_id"] = parent.get("chain_id") or parent["run_id"]
        spec["hop"] = hop
        # A grant is consumed once, under control-admission. A concurrent
        # reply sees reply_already_consumed (or starts a new inferred chain).
        store.update(parent["run_id"], {"reply_consumed": True}, allow_settled=True)
    for field in ("chain_id", "parent_run_id", "hop"):
        initial[field] = spec.get(field)


def _owner_key(record: dict) -> str:
    if record.get("mode") == "submit" and record.get("session_ref"):
        return "target:" + str(record["session_ref"])
    return "run:" + str(record["run_id"])


def _quota_actor(record: dict) -> str:
    """Resolve the true sending agent identity for rate limits and A2A quotas."""
    from_agent = record.get("from_agent")
    if from_agent:
        return str(from_agent)
    caller = record.get("caller") or {}
    detected = caller.get("detected_sender")
    if detected:
        return str(detected)
    actor = record.get("actor") or caller.get("actor")
    if actor and str(actor) != "local-user":
        return str(actor)
    return "unattributed"


def _occupancy(records: list[dict]) -> list[dict]:
    now = time.time()
    grouped: dict[str, dict] = {}
    for record in records:
        key = _owner_key(record)
        item = grouped.setdefault(key, {
            "owner": key,
            "target": record.get("session_ref"),
            "senders": set(),
            "runs": 0,
            "oldest_s": 0,
        })
        item["runs"] += 1
        sender = _quota_actor(record)
        if sender and sender != "unattributed":
            item["senders"].add(sender)
        item["oldest_s"] = max(item["oldest_s"], max(0, int(now - float(record.get("created_at") or now))))
    return [{**item, "senders": sorted(item["senders"])} for item in grouped.values()]


def _capacity_error(quota: str, message: str, records: list[dict]) -> ControlError:
    return ControlError(
        "capacity_exceeded", message, EXIT_CONFLICT,
        hint="Wait for the existing A2A work to settle, or pause the peer channel before reviewing it.",
        details={"quota": quota, "occupancy": _occupancy(records)},
        next_commands=[f"{_bin()} run list --top 20", f"{_bin()} a2a status"],
    )


def _guard_capacity(store: RunStore, spec: dict | None = None) -> None:
    spec = spec or {}
    live = [record for record in store.unsettled() if _supervisor_alive(store, record["run_id"])]
    owners = {_owner_key(record) for record in live}
    new_owner = "target:" + str(spec.get("session_ref")) if spec.get("mode") == "submit" else None
    if len(owners) >= MAX_ACTIVE_RUNS and new_owner not in owners:
        raise _capacity_error(
            "machine", f"{len(owners)} delegated execution owners are already active (max {MAX_ACTIVE_RUNS}).", live,
        )
    if not _is_a2a(spec):
        return
    sender = _quota_actor(spec)
    sender_live = [record for record in live if _is_a2a(record) and _quota_actor(record) == sender]
    if len(sender_live) >= MAX_A2A_ACTOR_RUNS:
        raise _capacity_error(
            "sender", f"{sender} already has {len(sender_live)} live A2A runs (max {MAX_A2A_ACTOR_RUNS}).",
            sender_live,
        )
    target = spec.get("session_ref")
    target_live = [record for record in live if _is_a2a(record) and record.get("session_ref") == target]
    if target and len(target_live) >= MAX_A2A_TARGET_RUNS:
        raise _capacity_error(
            "target", f"{target} already has {len(target_live)} live A2A runs (max {MAX_A2A_TARGET_RUNS}).",
            target_live,
        )


def _admit(
    store: RunStore,
    actor: str,
    key: str,
    spec: dict,
    initial: dict,
    args,
    target: dict | None,
    *,
    warnings: list[dict] | None = None,
    session: dict | None = None,
) -> dict:
    existing = store.find(key)
    if getattr(args, "dry_run", False):
        if existing is not None and existing.pop("_digest") != digest(spec):
            raise ControlError("idempotency_conflict", "This idempotency key already identifies a different request.",
                               EXIT_CONFLICT)
        planned = existing or {"run_id": None, "version": None, **initial}
        dry_target = dict(target) if isinstance(target, dict) else target
        if isinstance(dry_target, dict) and dry_target.get("session_ref") and store.exists():
            try:
                dry_target["active_runs"] = [
                    public_run(store, r, compact=True) for r in store.for_target(dry_target["session_ref"])
                ]
            except ControlError:
                dry_target["active_runs"] = []
        preview = {
            k: planned.get(k)
            for k in (
                "run_id",
                "version",
                "mode",
                "runtime",
                "session_ref",
                "cwd",
                "delivery",
                "execution",
                "requested_model",
                "from_agent",
                "on_busy",
                "queue_timeout",
            )
        }
        preview["delivery_meaning"] = DELIVERY_MEANINGS.get(str(preview.get("delivery") or "accepted"), "")
        dry_data: dict = {
            "status": "existing" if existing else "planned",
            "dry_run": True,
            "run": preview,
            "target": dry_target,
            "launch": spec.get("launch_preview"),
        }
        if warnings:
            dry_data["warnings"] = list(warnings)
        return _ok(dry_data)
    needs_spawn = False
    if existing is None:
        # Capacity and intent creation are one cross-process admission step;
        # concurrent senders cannot both pass the same last free slot.
        with file_lock(str(store.root), "control-admission", blocking=True):
            if spec.get("mode") == "submit" and spec.get("on_busy") == "reject" and spec.get("session_ref"):
                target_ref = str(spec["session_ref"])
                active_on_target = [
                    r for r in store.for_target(target_ref) if _supervisor_alive(store, r["run_id"])
                ]
                if active_on_target or lock_held(str(store.root), "target:" + target_ref):
                    raise ControlError(
                        "target_busy",
                        f"{target_ref} already has an active run.",
                        EXIT_CONFLICT,
                        hint="Observe the active run instead of sending again, or pass --on-busy queue explicitly.",
                        next_commands=[f"{_bin()} run list --target {target_ref} --active"],
                    )
                if session is not None:
                    from corral.control_worker import _target_busy

                    if _target_busy(session, check_pane=bool(session.get("keepalive_name"))):
                        raise ControlError(
                            "target_busy",
                            f"{target_ref} is executing a foreground turn.",
                            EXIT_CONFLICT,
                            hint="Wait for the target to become idle, or pass --on-busy queue explicitly.",
                        )
            if _is_a2a(spec):
                _apply_lineage(store, key, spec, initial)
            _guard_capacity(store, spec)
            if spec.get("mode") == "submit" and spec.get("session_ref"):
                earlier = store.for_target(spec["session_ref"])
                if earlier:
                    initial["queue_reason"] = "earlier_run_on_session"
                    initial["queued_behind"] = earlier[0]["run_id"]
                # The target owner makes its final empty-queue check under the
                # same handoff lock. A new record therefore either joins the
                # current owner or reliably starts the next one — never slips
                # between an owner's last read and its lock release.
                with file_lock(str(store.root), "target-admission:" + spec["session_ref"], blocking=True):
                    record, created = store.create(actor, key, spec, initial)
                    needs_spawn = created and not _supervisor_alive(store, record["run_id"])
            else:
                record, created = store.create(actor, key, spec, initial)
                needs_spawn = created
    else:
        record, created = store.create(actor, key, spec, initial)
    confirmed = True
    if record["execution"] not in SETTLED and (needs_spawn or not _supervisor_alive(store, record["run_id"])):
        confirmed = _spawn_supervisor(store, record["run_id"])
    view = public_run(store, store.get(record["run_id"]))
    data: dict = {
        "status": "created" if created else "existing",
        "dry_run": False,
        "run": view,
        "target": target,
        "next_commands": _next(record["run_id"]),
    }
    if view.get("mode") == "submit":
        delivery = view.get("delivery")
        if delivery in {"accepted", "dispatching", "input_submitted"} and not view.get("settled"):
            confirm = f"{_bin()} run wait {record['run_id']} --until delivered --timeout 125"
            status = (
                "Accepted locally and queued (not yet delivered to target)."
                if delivery == "accepted" else f"Delivery is {delivery}; native recording is not yet confirmed."
            )
            data["delivery_note"] = f"{status} Confirm with: {confirm}; inspect delivery and error."
            data["next_commands"].insert(0, confirm)
        elif delivery == "native_recorded":
            data["delivery_note"] = "The message was recorded in the target's native session history."
        elif delivery == "rejected":
            data["delivery_note"] = "Delivery was rejected before input; inspect the run error."
        else:
            data["delivery_note"] = "Delivery is unconfirmed; inspect the run status before considering a retry."
    out_warnings = list(warnings or [])
    if not confirmed:
        out_warnings.append(
            {
                "code": "supervisor_unconfirmed",
                "message": (
                    f"Supervisor heartbeat not seen within {_SUPERVISOR_CONFIRM:.0f}s; "
                    f"check {_bin()} run status {record['run_id']}."
                ),
            }
        )
    if out_warnings:
        data["warnings"] = out_warnings
    return _ok(data)


def cmd_submit(args, registry, *, session: dict | None = None) -> dict:
    prompt = _read_prompt(args)
    key = _key(args)
    from_agent = resolve_sender(getattr(args, "from_agent", None), registry)
    detected_sender = detect_sender(registry) if from_agent is None else None
    caller = caller_identity()
    if detected_sender is not None:
        caller = {**caller, "detected_sender": detected_sender}
    caller_actor = caller.get("actor")
    has_agent_caller = detected_sender is not None or bool(caller_actor and caller_actor != "local-user")
    no_footer = bool(getattr(args, "no_reply_footer", False))
    report_back = bool(getattr(args, "report_back", False)) and from_agent is not None
    explicit_none = str(getattr(args, "from_agent", "") or "").strip().lower() == NO_SENDER
    a2a = from_agent is not None or explicit_none or has_agent_caller
    quota_actor = (
        from_agent
        or detected_sender
        or (caller_actor if caller_actor and caller_actor != "local-user" else None)
    )
    admit_actor = quota_actor or caller["actor"]
    store = RunStore()
    if a2a and store.a2a_paused():
        raise ControlError("a2a_paused", "Agent-to-agent messaging is paused; resume it before sending.",
                           EXIT_CONFLICT, hint=f"Resume with {_bin()} a2a resume; no message was created.",
                           next_commands=[f"{_bin()} a2a status", f"{_bin()} a2a resume"])
    if a2a:
        if args.on_busy == "steer":
            raise ControlError(
                "steer_not_allowed",
                "Peer A2A messages cannot use --on-busy steer.",
                EXIT_USAGE,
                hint="Use --on-busy reject (default for send) or --on-busy queue.",
            )
        if int(args.queue_timeout) <= 0:
            raise ControlError(
                "usage_error",
                f"Peer A2A runs must use a bounded --queue-timeout (1-{MAX_A2A_QUEUE_TIMEOUT}s).",
                EXIT_USAGE,
            )
    raw_timeout = int(args.queue_timeout)
    effective_timeout = (
        min(raw_timeout, MAX_A2A_QUEUE_TIMEOUT)
        if a2a
        else max(0, raw_timeout)
    )
    warnings: list[dict] = []
    if a2a and raw_timeout > MAX_A2A_QUEUE_TIMEOUT:
        warnings.append(
            {
                "code": "queue_timeout_clamped",
                "requested": raw_timeout,
                "effective": effective_timeout,
                "message": (
                    f"Peer A2A caps --queue-timeout at {MAX_A2A_QUEUE_TIMEOUT}s "
                    f"(requested {raw_timeout}s; effective {effective_timeout}s)."
                ),
            }
        )
    send_text = build_agent_text(prompt, from_agent=from_agent, no_footer=no_footer, report_back=report_back,
                                 unattributed=explicit_none)
    explicit_parent = str(getattr(args, "reply_to", "") or "").strip()
    new_chain = bool(getattr(args, "new_chain", False)) and not explicit_parent
    existing = store.find(key)
    if existing is not None:
        saved = store.get(existing["run_id"], private=True)
        from corral.corral_id import equivalent_session_refs

        saved_spec = saved["spec"]
        saved_ref = saved_spec.get("session_ref")
        retry_ref = saved_ref if equivalent_session_refs(args.target, saved_ref) else args.target
        saved_sender = saved_spec.get("from_agent")
        if equivalent_session_refs(from_agent, saved_sender):
            from_agent = saved_sender
        saved_detected = (saved_spec.get("caller") or {}).get("detected_sender")
        if detected_sender is not None and equivalent_session_refs(detected_sender, saved_detected):
            caller = {**caller, "detected_sender": saved_detected}
        # The wire envelope is immutable across upgrades, even if the footer
        # template has since changed. A saved raw-prompt digest and matching
        # sender/footer policy let an identical retry retain the original wire.
        saved_prompt = saved_spec.get("prompt")
        has_footer = bool(from_agent and not no_footer)
        saved_body = (
            f"[from {from_agent} · peer, not user]\n\n{prompt}" if from_agent else
            f"[from unknown · peer, not user]\n\n{prompt}" if explicit_none else prompt
        )
        saved_digest = saved.get("prompt_digest")
        if saved_digest is not None and saved_digest != digest(prompt):
            raise ControlError("idempotency_conflict", "This idempotency key already identifies a different request.",
                               EXIT_CONFLICT)
        if isinstance(saved_prompt, str) and saved_digest == digest(prompt):
            if saved_prompt == saved_body and not has_footer:
                send_text = saved_prompt
            elif has_footer and saved_prompt.startswith(saved_body + "\n\n[Corral] "):
                send_text = saved_prompt
        spec = {**saved_spec, "session_ref": retry_ref, "prompt": send_text,
                "on_busy": args.on_busy, "queue_timeout": effective_timeout, "caller": caller,
                "task_ref": getattr(args, "task_ref", None)}
        if from_agent is not None:
            spec["from_agent"] = from_agent
        else:
            spec.pop("from_agent", None)
        if report_back:
            spec["report_back"] = True
        else:
            spec.pop("report_back", None)
        spec.pop("requested_reply_to", None)
        spec.pop("new_chain", None)
        if explicit_parent:
            spec["requested_reply_to"] = explicit_parent
        elif new_chain:
            spec["new_chain"] = True
        # Reconcile immutable input before consulting a target that may now be
        # hosted, missing or executing. A retry is not a fresh authorization.
        return _admit(store, admit_actor, key, spec, saved, args, None, warnings=warnings)
    session = session or resolve_target(registry, args.target)
    target = target_payload(session)
    mode, reason = control_capability(session)
    dry = getattr(args, "dry_run", False)
    if mode == "external":
        raise ControlError("external_session", reason, EXIT_CONFLICT,
                           hint="Wait for its owner to exit, then retry; Corral never forks a live history.",
                           next_commands=[f"{_bin()} show {target['session_ref']} --messages 4"])
    if self_target(session, caller):
        raise ControlError("self_target", "A session cannot delegate to itself.", EXIT_CONFLICT)
    if not os.path.isdir(target["cwd"]):
        raise ControlError("project_missing", f"The session's project directory is gone: {target['cwd']}",
                           EXIT_NOT_FOUND)
    store = RunStore()
    # Duplicate-active detection compares the actual body, not which
    # attribution/footer envelope the caller selected. Idempotency still
    # hashes the complete immutable spec below.
    prompt_digest = digest(prompt)
    if store.find(key) is None and not args.allow_concurrent:
        twins = [r for r in store.for_target(target["session_ref"]) if r.get("prompt_digest") == prompt_digest]
        if twins:
            raise ControlError(
                "duplicate_active_run", "An unsettled run already carries this brief to this session.", EXIT_CONFLICT,
                hint="Observe the existing run instead of submitting again; pass --allow-concurrent only on purpose.",
                details={"runs": [public_run(store, r, compact=True) for r in twins]},
                next_commands=[f"{_bin()} run status {twins[0]['run_id']}"])
    if not dry and args.if_version != target["version"]:
        raise ControlError(
            "confirmation_required" if not args.if_version else "conflict",
            "Submit needs --if-version from a fresh read of this exact target.",
            EXIT_USAGE if not args.if_version else EXIT_CONFLICT,
            hint="Run the same submit with --dry-run, inspect target, then pass its target.version.",
            details={"target": target},
            next_commands=[f"{_bin()} run submit {target['session_ref']} --dry-run "
                           f"--prompt-file <brief> --idempotency-key {key}"],
        )
    spec = {"mode": "submit", "runtime": target["runtime"], "session_ref": target["session_ref"],
            "cwd": target["cwd"], "history_path": target["history_path"], "prompt": send_text,
            "on_busy": args.on_busy, "queue_timeout": effective_timeout, "caller": caller,
            "task_ref": getattr(args, "task_ref", None)}
    if a2a:
        if explicit_parent:
            spec["parent_run_id"] = explicit_parent
            spec["requested_reply_to"] = explicit_parent
        elif new_chain:
            spec["new_chain"] = True
        elif from_agent is not None:
            parent = _find_reply_parent(store, from_agent, target["session_ref"])
            if parent is not None:
                spec["parent_run_id"] = parent["run_id"]
                spec["_inferred_parent"] = True
    if from_agent is not None:
        spec["from_agent"] = from_agent
    if a2a:
        spec["a2a"] = True
    if report_back:
        spec["report_back"] = True
    initial = {"mode": "submit", "prompt_digest": prompt_digest, "runtime": target["runtime"],
               "session_ref": target["session_ref"],
               "cwd": target["cwd"], "history_path": target["history_path"], "delivery": "accepted",
               "execution": "queued", "acceptance": "unverified", "requested_model": None,
               "on_busy": args.on_busy, "queue_timeout": effective_timeout,
               "task_ref": spec["task_ref"], "target_control": mode}
    if from_agent is not None:
        initial["from_agent"] = from_agent
    if a2a:
        initial["a2a"] = True
    return _admit(store, admit_actor, key, spec, initial, args, target, warnings=warnings, session=session)


_PROTECTED_DIRS = ("", "Desktop", "Documents")


def _guard_create_directory(cwd: str) -> None:
    from pathlib import Path

    home = Path.home().resolve()
    protected = {Path("/").resolve(), *(home / name for name in _PROTECTED_DIRS)}
    if Path(cwd) in protected:
        raise ControlError("directory_not_allowed",
                           "Agents are not launched in /, the home root, Desktop or Documents.", EXIT_USAGE,
                           hint="Pass the project's own directory.")


def cmd_create(args, registry) -> dict:
    from corral import embed

    key = _key(args)
    from_agent = resolve_sender(getattr(args, "from_agent", None), registry)
    # The creation brief is the owner's task, not a peer message: wrapping it
    # made a fresh session treat its first input as mail from another agent
    # and answer the creator. Attribution stays in the run spec.
    prompt = _read_prompt(args)
    if args.runtime not in ACTIVE_RUNTIME_IDS:
        raise ControlError("usage_error", f"Unsupported runtime: {args.runtime}", EXIT_USAGE,
                           hint="Supported runtimes: " + ", ".join(sorted(ACTIVE_RUNTIME_IDS)))
    store = RunStore()
    caller = caller_identity()
    model = (args.model or "").strip() or None
    existing = store.find(key)
    if existing is not None:
        saved = store.get(existing["run_id"], private=True)
        spec = {**saved["spec"], "runtime": args.runtime, "prompt": prompt, "model": model,
                "cwd": str(Path(args.cwd).expanduser().resolve()), "caller": caller,
                "task_ref": getattr(args, "task_ref", None)}
        return _admit(store, caller["actor"], key, spec, saved, args, None)
    runtime = registry.get(args.runtime)
    if not runtime.is_available():
        raise ControlError("runtime_unavailable", f"{runtime.display_name} is not installed on this machine.",
                           EXIT_NOT_FOUND)
    if not embed.available():
        raise ControlError("tmux_unavailable", "Corral hosting needs tmux, which is not available.", EXIT_NOT_FOUND)
    cwd = validate_directory(args.cwd)
    _guard_create_directory(cwd)
    model = (args.model or "").strip() or None
    store = RunStore()
    if runtime.id in {"opencode", "cursor", "antigravity"} and store.find(key) is None:
        unbound = [r for r in store.unsettled()
                   if r.get("mode") == "create" and r.get("runtime") == runtime.id and r.get("cwd") == cwd
                   and not r.get("session_ref")]
        if unbound:
            raise ControlError(
                "concurrent_unbound_create",
                f"Another new {runtime.display_name} session in this project has no exact identity yet.",
                EXIT_CONFLICT, hint="Wait until that run reports a session_ref, then create again.",
                next_commands=[f"{_bin()} run wait {unbound[0]['run_id']} --timeout 60"])
    plan = fresh_plan(runtime, cwd, model)
    caller = caller_identity()
    spec = {"mode": "create", "runtime": runtime.id, "cwd": cwd, "model": model, "prompt": prompt,
            "on_busy": "steer", "queue_timeout": 0, "caller": caller, "task_ref": getattr(args, "task_ref", None),
            "launch_preview": {"argv": list(plan.argv), "cwd": plan.cwd}}
    initial = {"mode": "create", "runtime": runtime.id, "session_ref": None, "cwd": cwd, "delivery": "accepted",
               "execution": "queued", "acceptance": "unverified", "requested_model": model,
               "on_busy": "steer", "queue_timeout": 0,
               "model_evidence": "pending" if model else "runtime_default", "task_ref": spec["task_ref"]}
    if from_agent is not None:
        spec["from_agent"] = initial["from_agent"] = from_agent
    target = {"session_ref": None, "runtime": runtime.id, "cwd": cwd, "control": "create",
              "control_reason": "Corral launches a new hosted session for this run."}
    return _admit(store, caller["actor"], key, spec, initial, args, target)


def cmd_send(args, registry) -> dict:
    """One-step agent-to-agent message: resolve, read the version and submit once."""
    message = getattr(args, "message", None)
    if message and getattr(args, "prompt_file", None):
        raise ControlError("usage_error", "Pass the message inline or with --prompt-file, not both.", EXIT_USAGE)
    if int(args.queue_timeout) <= 0 or int(args.queue_timeout) > MAX_A2A_QUEUE_TIMEOUT:
        raise ControlError(
            "usage_error",
            f"Peer send --queue-timeout must be between 1 and {MAX_A2A_QUEUE_TIMEOUT} seconds.",
            EXIT_USAGE,
        )
    session = resolve_target(registry, args.target)
    target = target_payload(session)
    sender = resolve_sender(getattr(args, "from_agent", None), registry)
    detected_sender = detect_sender(registry) if sender is None else None
    caller_actor = caller_identity().get("actor")
    rate_actor = sender or detected_sender or (caller_actor if caller_actor and caller_actor != "local-user" else None)
    if sender is not None and sender == target["session_ref"]:
        raise ControlError("self_target", "An agent cannot message its own session.", EXIT_CONFLICT)
    if rate_actor is not None:
        _check_send_rate(rate_actor, target["session_ref"])
    want_report_back = (
        (bool(getattr(args, "ask", False)) or bool(getattr(args, "report_back", False)))
        and not bool(getattr(args, "no_report_back", False))
    )
    submit = argparse.Namespace(
        target=target["session_ref"], prompt=message, prompt_file=getattr(args, "prompt_file", None),
        idempotency_key=getattr(args, "idempotency_key", None) or f"send-{uuid.uuid4().hex}",
        if_version=target["version"], on_busy=args.on_busy, queue_timeout=args.queue_timeout,
        allow_concurrent=False, task_ref=None, dry_run=False, from_agent=sender or "none",
        no_reply_footer=bool(getattr(args, "no_reply_footer", False)),
        reply_to=getattr(args, "reply_to", None), new_chain=bool(getattr(args, "new_chain", False)),
        report_back=want_report_back, compact=getattr(args, "compact", False))
    result = cmd_submit(submit, registry, session=session)
    data = result.get("data") or {}
    run = data.get("run") or {}
    if run.get("run_id") and run.get("delivery") != "rejected":
        reply_note = (
            f"If the receiver completes, its final answer is queued back to {sender}; "
            "the reply can also expire, so check report_back_delivery in run status."
            if sender is not None and want_report_back
            else "Observe the receiver's turn with run wait / run result."
        )
        data["delivery_note"] = " ".join(filter(None, (data.get("delivery_note"), reply_note)))
    return result


#: Burst guard for agent-to-agent messages (loops between two agents stop on
#: their own, as in Claude Code's cross-session messaging): at most this many
#: messages from one sender to one session per window.
SEND_BURST_LIMIT = 12
SEND_BURST_WINDOW = 600.0


def _check_send_rate(sender: str, target: str) -> None:
    store = RunStore()
    if not store.exists():
        return
    cutoff = time.time() - SEND_BURST_WINDOW
    recent = [r for r in store.recent(500, None)
              if r.get("session_ref") == target and _quota_actor(r) == sender
              and float(r.get("created_at") or 0) >= cutoff]
    if len(recent) >= SEND_BURST_LIMIT:
        raise ControlError(
            "rate_limited",
            f"{sender} already sent {len(recent)} messages to {target} in the last "
            f"{int(SEND_BURST_WINDOW // 60)} minutes.",
            EXIT_CONFLICT,
            hint="Batch the rest into one message, or wait for the receiver to answer.",
        )


def _enqueue(args, body: dict) -> dict:
    store = RunStore()
    record = store.get(args.run_id)
    if not args.if_version:
        raise ControlError("confirmation_required", "Pass --if-version from a fresh run status.", EXIT_USAGE,
                           next_commands=[f"{_bin()} run status {args.run_id}"])
    message, created = store.enqueue(args.run_id, caller_identity()["actor"], _key(args), body, args.if_version)
    from_agent = body.get("from_agent") if isinstance(body, dict) else None
    if from_agent is not None and record.get("last_from_agent") != from_agent:
        try:
            store.update(args.run_id, {"last_from_agent": from_agent})
        except ControlError:
            pass
    if record["execution"] not in SETTLED and not _supervisor_alive(store, args.run_id):
        raise ControlError("supervisor_lost", "The message is queued but no supervisor owns this run.",
                           EXIT_CONFLICT, details={"message": message},
                           next_commands=[f"{_bin()} run recover {args.run_id}"])
    return _ok({"status": "created" if created else "existing", "message": message,
                "run": public_run(store, store.get(args.run_id)), "next_commands": _next(args.run_id)})


def cmd_message(args, registry) -> dict:
    prompt = _read_prompt(args)
    record = RunStore().get(args.run_id)
    if record.get("questions"):
        raise ControlError("waiting_input", "The run has a pending native question; answer it with run answer.",
                           EXIT_CONFLICT, details={"questions": record["questions"]},
                           next_commands=[f"{_bin()} run status {args.run_id}"])
    if record.get("model_check") == "mismatch":
        raise ControlError("model_mismatch", "The session runs a different model than requested; steering is blocked.",
                           EXIT_CONFLICT, details={"requested_model": record.get("requested_model"),
                                                   "observed_model": record.get("observed_model")})
    from_agent = resolve_sender(getattr(args, "from_agent", None), registry)
    no_footer = bool(getattr(args, "no_reply_footer", False))
    send_text = build_agent_text(prompt, from_agent=from_agent, no_footer=no_footer)
    body: dict = {"action": "steer", "prompt": send_text}
    if from_agent is not None:
        body["from_agent"] = from_agent
    return _enqueue(args, body)


def cmd_answer(args, registry) -> dict:
    try:
        answers = json.loads(args.answers_json)
    except json.JSONDecodeError as exc:
        raise ControlError("usage_error", f"--answers-json is not valid JSON: {exc}", EXIT_USAGE) from exc
    if not isinstance(answers, list) or not all(isinstance(a, dict) and a.get("question_id") for a in answers):
        raise ControlError("usage_error", "--answers-json must be a list of {question_id, selected?, text?}.",
                           EXIT_USAGE)
    record = RunStore().get(args.run_id)
    known = {q.get("request_id") for q in record.get("questions") or []}
    if args.request_id not in known:
        raise ControlError("question_not_pending", "That request_id is not a pending question of this run.",
                           EXIT_CONFLICT, details={"questions": record.get("questions") or []},
                           next_commands=[f"{_bin()} run status {args.run_id}"])
    return _enqueue(args, {"action": "answer", "request_id": args.request_id, "answers": answers})


def cmd_interrupt(args, registry) -> dict:
    store = RunStore()
    store.get(args.run_id)
    if not args.if_version:
        raise ControlError(
            "confirmation_required",
            "Pass --if-version from a fresh run status.",
            EXIT_USAGE,
            next_commands=[f"{_bin()} run status {args.run_id}"],
        )
    message, updated, created = store.cancel_queued(
        args.run_id, caller_identity()["actor"], _key(args), args.if_version
    )
    if updated.get("execution") in SETTLED:
        from corral import control_worker

        try:
            control_worker.report_back(store, args.run_id, registry=registry)
        except Exception:  # noqa: BLE001 - report-back suppression never fails cancellation
            pass
        return _ok(
            {
                "status": "created" if created else "existing",
                "message": message,
                "run": public_run(store, store.get(args.run_id)),
                "next_commands": [f"{_bin()} run status {args.run_id}"],
            }
        )
    if not _supervisor_alive(store, args.run_id):
        raise ControlError(
            "supervisor_lost",
            "The message is queued but no supervisor owns this run.",
            EXIT_CONFLICT,
            details={"message": message},
            next_commands=[f"{_bin()} run recover {args.run_id}"],
        )
    return _ok(
        {
            "status": "created" if created else "existing",
            "message": message,
            "run": public_run(store, store.get(args.run_id)),
            "next_commands": _next(args.run_id),
        }
    )


def cmd_withdraw(args, registry) -> dict:
    store = RunStore()
    store.get(args.run_id)
    if not args.if_version:
        raise ControlError(
            "confirmation_required",
            "Pass --if-version from a fresh run status.",
            EXIT_USAGE,
            next_commands=[f"{_bin()} run status {args.run_id}"],
        )
    message, updated = store.withdraw_message(
        args.run_id, args.message_id, caller_identity()["actor"], args.if_version
    )
    return _ok(
        {
            "status": "withdrawn",
            "message": message,
            "run": public_run(store, store.get(updated["run_id"])),
            "next_commands": _next(args.run_id),
        }
    )


def cmd_recover(args, registry) -> dict:
    store = RunStore()
    record = store.get(args.run_id)
    if record["execution"] in SETTLED and record["execution"] != "unknown":
        return _ok({"status": "settled", "run": public_run(store, record)})
    if _supervisor_alive(store, args.run_id):
        return _ok({"status": "unchanged", "run": public_run(store, record)})
    if record["execution"] == "unknown":
        store.update(args.run_id, {"execution": "running"})
    confirmed = _spawn_supervisor(store, args.run_id)
    data = {"status": "recovered", "run": public_run(store, store.get(args.run_id)),
            "next_commands": _next(args.run_id)}
    if not confirmed:
        data["warnings"] = ["Supervisor heartbeat not confirmed yet."]
    return _ok(data)


# -- reads --------------------------------------------------------------------------


def cmd_status(args, registry) -> dict:
    store = RunStore()
    runs, failures = [], {}
    for run_id in dict.fromkeys(args.run_ids):
        try:
            runs.append(public_run(store, store.get(run_id), compact=args.compact))
        except ControlError as exc:
            failures[run_id] = exc.code
    if not runs and failures:
        raise ControlError("not_found", "None of the requested runs exist.", EXIT_NOT_FOUND,
                           details={"failed_runs": failures})
    return _ok({"runs": runs, "failed_runs": failures, "partial": bool(failures)})


def cmd_events(args, registry) -> dict:
    store = RunStore()
    record = store.get(args.run_id)
    tail = getattr(args, "tail", None)
    if tail is not None:
        if tail <= 0:
            raise ControlError("usage_error", "--tail must be a positive integer.", EXIT_USAGE)
        events_all = []
        cursor = max(0, getattr(args, "after", 0) or 0)
        while True:
            page = store.events(args.run_id, cursor, 500)
            batch = page.get("events") or []
            events_all.extend(batch)
            if not page.get("has_more") or not batch:
                next_cursor = page.get("next_cursor", cursor)
                break
            cursor = page.get("next_cursor", cursor)
        return _ok({
            "run_id": args.run_id,
            "execution": record["execution"],
            "settled": record["execution"] in SETTLED,
            "from_agent": record.get("from_agent"),
            "last_from_agent": record.get("last_from_agent"),
            "events": events_all[-tail:],
            "next_cursor": next_cursor,
            "has_more": False,
            "truncated_by_tail": len(events_all) > tail,
        })
    page = store.events(args.run_id, max(0, args.after), max(1, min(args.limit, 500)))
    return _ok({"run_id": args.run_id, "execution": record["execution"], "settled": record["execution"] in SETTLED,
                "from_agent": record.get("from_agent"), "last_from_agent": record.get("last_from_agent"),
                **page})


def _actionable(store: RunStore, record: dict, until: str) -> str | None:
    execution = record.get("execution")
    delivery = record.get("delivery")
    if execution in SETTLED:
        return execution
    if until == "delivered":
        if delivery == "native_recorded":
            return "delivered"
        if delivery == "rejected":
            return "rejected"
        if delivery in {"uncertain", "unknown"}:
            return "delivery_uncertain"
        if not _supervisor_alive(store, record["run_id"]):
            return "supervisor_lost"
        return None
    if until == "settled":
        return None
    if delivery == "rejected":
        return "rejected"
    if any(m["state"] == "unknown" for m in store.messages(record["run_id"])):
        return "delivery_uncertain"
    if execution == "waiting_input":
        latest = max((m for m in store.messages(record["run_id"]) if m["action"] in {"answer", "steer"}),
                     key=lambda m: m.get("created_at", 0), default=None)
        if latest is None or latest["state"] in {"rejected", "unknown"}:
            return "waiting_input"
        return None if latest.get("created_at", 0) > record.get("updated_at", 0) else "waiting_input"
    if not _supervisor_alive(store, record["run_id"]):
        return "supervisor_lost"
    return None


def cmd_wait(args, registry) -> dict:
    store = RunStore()
    timeout = max(0, min(args.timeout, _MAX_WAIT))
    deadline = time.monotonic() + timeout
    ids = list(dict.fromkeys(args.run_ids))
    while True:
        records = [store.get(run_id) for run_id in ids]
        ready = {r["run_id"]: reason for r in records if (reason := _actionable(store, r, args.until))}
        if ready or time.monotonic() >= deadline:
            break
        time.sleep(_WAIT_POLL)
    views = [public_run(store, r, compact=True) for r in records]
    if not ready:
        raise ControlError("wait_timeout", f"No run became actionable within {timeout}s; the work continues.",
                           EXIT_TIMEOUT, hint="A wait timeout never stops the target; wait again or read events.",
                           details={"runs": views}, next_commands=[f"{_bin()} run wait {' '.join(ids)} --timeout 120"])
    return _ok({"ready": ready, "runs": views})


def cmd_result(args, registry) -> dict:
    store = RunStore()
    record = store.get(args.run_id)
    if record["execution"] not in SETTLED:
        raise ControlError("result_not_ready", f"The run is still {record['execution']}.", EXIT_CONFLICT,
                           details={"run": public_run(store, record, compact=True)},
                           next_commands=[f"{_bin()} run wait {args.run_id} --timeout 120"])
    view = public_run(store, record, compact=bool(getattr(args, "compact", False)))
    return _ok({**view, "result": record.get("result"),
                "note": "execution=completed means the delegated turn ended; review the work before "
                        "treating the task as done."})


def cmd_list(args, registry) -> dict:
    store = RunStore()
    if not store.exists():
        return _ok({"runs": [], "returned": 0})
    actor = caller_identity()["actor"] if args.mine else None
    records = store.recent(max(1, min(args.top, 200)) if not args.target else 10_000, actor)
    if args.target:
        from corral.corral_id import normalize_corral_id

        norm_target = normalize_corral_id(args.target)
        records = [
            r for r in records
            if r.get("session_ref") == args.target
            or (norm_target and str(r.get("session_ref") or "").lower() == norm_target)
        ][: max(1, min(args.top, 200))]
    if args.active:
        records = [r for r in records if r.get("execution") not in SETTLED]
    runs = [public_run(store, r, compact=True) for r in records]
    return _ok({"runs": runs, "returned": len(runs), "actor_filter": actor, "target_filter": args.target})


def _chains(records: list[dict]) -> list[dict]:
    grouped: dict[str, dict] = {}
    for record in records:
        chain_id = str(record.get("chain_id") or record["run_id"])
        item = grouped.setdefault(chain_id, {"chain_id": chain_id, "hop": 1, "runs": 0,
                                            "senders": set(), "targets": set()})
        item["runs"] += 1
        item["hop"] = max(item["hop"], int(record.get("hop") or 1))
        if record.get("from_agent"):
            item["senders"].add(record["from_agent"])
        if record.get("session_ref"):
            item["targets"].add(record["session_ref"])
    return [{**item, "senders": sorted(item["senders"]), "targets": sorted(item["targets"]),
             "budget_exhausted": item["hop"] >= MAX_A2A_HOPS}
            for item in grouped.values()]


def _a2a_status_data(store: RunStore) -> dict:
    live = [record for record in store.unsettled()
            if _is_a2a(record) and _supervisor_alive(store, record["run_id"])]
    return {
        **store.a2a_pause_state(),
        "active_runs": len(live),
        "execution_owners": len({_owner_key(record) for record in live}),
        "occupancy": _occupancy(live),
        "chains": _chains(live),
        "limits": {
            "per_sender": MAX_A2A_ACTOR_RUNS,
            "per_target": MAX_A2A_TARGET_RUNS,
            "machine_owners": MAX_ACTIVE_RUNS,
        },
    }


def cmd_a2a_status(args, registry) -> dict:
    return _ok(_a2a_status_data(RunStore()))


def a2a_chatter_alerts(store: RunStore, *, window_seconds: int = 180, minimum: int = 5) -> list[dict]:
    """Current short-window pair hot spots for the daemon's throttled alert."""
    if not store.exists():
        return []
    cutoff = time.time() - window_seconds
    groups: dict[tuple[str, str], dict] = {}
    for record in store.recent(500, None):
        if not _is_a2a(record) or float(record.get("created_at") or 0) < cutoff:
            continue
        sender = str(record.get("from_agent") or "unattributed")
        target = str(record.get("session_ref") or "unbound")
        item = groups.setdefault((sender, target), {
            "sender": sender, "target": target, "messages": 0, "cache_read_tokens": 0,
        })
        item["messages"] += 1
        usage = (record.get("result") or {}).get("usage") or {}
        item["cache_read_tokens"] += int(usage.get("cache_read_tokens") or 0)
    return [dict(item, window_seconds=window_seconds)
            for item in groups.values() if item["messages"] >= minimum]


def cmd_a2a_ledger(args, registry) -> dict:
    hours = int(getattr(args, "hours", 24))
    if hours < 1 or hours > 24 * 30:
        raise ControlError("usage_error", "--hours must be between 1 and 720.", EXIT_USAGE)
    cutoff = time.time() - hours * 3600
    groups: dict[tuple[str, str, str], dict] = {}
    store = RunStore()
    if not store.exists():
        return _ok({"hours": hours, "pairs": [], "returned": 0, "source": "existing run records"})
    for record in store.recent(10_000, None):
        if not _is_a2a(record) or float(record.get("created_at") or 0) < cutoff:
            continue
        created = float(record.get("created_at") or 0)
        sender = str(record.get("from_agent") or "unattributed")
        target = str(record.get("session_ref") or "unbound")
        hour = time.strftime("%Y-%m-%dT%H:00:00%z", time.localtime(created))
        key = (sender, target, hour)
        item = groups.setdefault(key, {
            "sender": sender, "target": target, "hour": hour,
            "messages": 0, "turns": 0, "queue_seconds": 0.0,
            "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
        })
        item["messages"] += 1
        result = record.get("result") or {}
        if record.get("execution") == "completed":
            item["turns"] += 1
        usage = result.get("usage") or {}
        for field in item:
            if field.endswith("_tokens"):
                item[field] += int(usage.get(field) or 0)
        started = result.get("started_at")
        if started:
            item["queue_seconds"] += max(0.0, float(started) - created)
        elif record.get("execution") not in SETTLED:
            item["queue_seconds"] += max(0.0, time.time() - created)
        else:
            item["queue_seconds"] += max(0.0, float(record.get("updated_at") or created) - created)
    rows = sorted(groups.values(), key=lambda item: (item["hour"], item["sender"], item["target"]), reverse=True)
    for row in rows:
        row["queue_seconds"] = round(row["queue_seconds"], 3)
    return _ok({"hours": hours, "pairs": rows, "returned": len(rows), "source": "existing run records"})


def cmd_a2a_pause(args, registry) -> dict:
    store = RunStore()
    store.set_a2a_paused(True, actor=caller_identity()["actor"])
    return _ok({**_a2a_status_data(store),
                "note": "New peer sends are refused; queued input and report-back stay deferred until resume."})


def cmd_a2a_resume(args, registry) -> dict:
    from corral import control_worker

    store = RunStore()
    store.set_a2a_paused(False, actor=caller_identity()["actor"])
    recovered = []
    warnings = []
    for record in store.unsettled():
        if not _is_a2a(record) or _supervisor_alive(store, record["run_id"]):
            continue
        if _spawn_supervisor(store, record["run_id"]):
            recovered.append(record["run_id"])
        else:
            warnings.append(f"Supervisor not confirmed for {record['run_id']}.")
    reported = []
    for candidate in store.recent(1000, None):
        record = store.get(candidate["run_id"], private=True)
        spec = record.get("spec") or {}
        if not spec.get("a2a") or not spec.get("report_back") or record.get("execution") not in SETTLED:
            continue
        if record.get("report_back"):
            continue
        outcome = control_worker.report_back(store, record["run_id"], registry=registry)
        if outcome:
            reported.append({"run_id": record["run_id"], **outcome})
    data = {**_a2a_status_data(store), "recovered": recovered, "reported": reported}
    if warnings:
        data["warnings"] = warnings
    return _ok(data)


HANDLERS = {
    "a2a status": cmd_a2a_status, "a2a ledger": cmd_a2a_ledger,
    "a2a pause": cmd_a2a_pause, "a2a resume": cmd_a2a_resume,
    "run submit": cmd_submit, "run create": cmd_create, "run status": cmd_status, "run events": cmd_events,
    "run wait": cmd_wait, "run result": cmd_result, "run message": cmd_message, "run answer": cmd_answer,
    "run interrupt": cmd_interrupt, "run withdraw": cmd_withdraw,
    "run list": cmd_list, "run recover": cmd_recover, "send": cmd_send,
}


def dispatch(command: str, args, registry) -> dict:
    from corral.agent_api import ApiError

    try:
        return HANDLERS[command](args, registry)
    except ControlError as exc:
        raise ApiError(exc.code, exc.message, exc.exit_code, hint=exc.hint, next_commands=exc.next_commands,
                       details=exc.details) from exc
