"""Delegated per-run supervision over Corral's hosted terminals.

One active queue owner per target (and one process per fresh create). The execution engine is the shared
:func:`agent_session_control.supervisor.run_supervisor`
(:class:`SupervisorRunner`); Corral supplies explicit host hooks built by
:func:`corral_hooks` from its own terminal/observer/identity machinery:

- terminals: ``SessionHub`` hosting, readiness, verified input, interrupt,
  question answers (``corral.remote.sessions`` + ``corral.embed``);
- observation: SessKit incremental readers + shared correlation with
  Corral's legacy marker namespace, native rebind/continuation, Corral
  attention phases and pending-question evidence;
- identity: managed Pi/Codex preparation, preassigned native ids, hosted
  binding (never newest-file/cwd guessing).

The runner owns run/target locks, admission queueing, exactly-once dispatch,
follow-up messages and settlement. Hook closures hold Corral's store handle
only to preserve Corral-exact terminal evidence (codes, messages and
delivery values) at binding/death/timeout edges the generic loop would
otherwise coarsen; every such write mirrors the historical outcome byte for
byte and yields control back to the shared loop.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from contextlib import ExitStack, contextmanager

from agent_session_control.supervisor import (
    CertainFailure,
    SupervisorHooks,
    SupervisorRunner,
    TargetError,
    UncertainDelivery,
    run_supervisor,
)
from agent_session_control.supervisor import (
    file_lock as _shared_file_lock,
)
from agent_session_control.supervisor import (
    lock_held as _shared_lock_held,
)

from corral.control import fresh_plan
from corral.control_store import SETTLED, ControlError, RunStore

_BUSY_POLL = 3.0
_BIND_REFRESH = 3.0
_SWEEP_INTERVAL = 5.0
# Corral-exact no-usable-history budget (default 150s). The shared runner
# receives a strictly larger budget (below) so the engine owns both the
# never-bound (native_binding_missing) and the bound-but-missing
# (native_history_missing) timeouts with exact evidence; Corral only settles
# unreadable history (native_history_unavailable), death/ownership and reset.
# Tests shrink the budget through CORRAL_HISTORY_WAIT_TIMEOUT.
_HISTORY_WAIT_TIMEOUT = 150.0
_RUNNER_HISTORY_WAIT_MARGIN = _BIND_REFRESH


def _a2a_spec(spec: dict) -> bool:
    return bool(spec.get("a2a") or (spec.get("mode") == "submit" and spec.get("from_agent")))


def _history_wait_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("CORRAL_HISTORY_WAIT_TIMEOUT") or _HISTORY_WAIT_TIMEOUT))
    except ValueError:
        return _HISTORY_WAIT_TIMEOUT


def _runner_history_wait() -> float:
    return _history_wait_timeout() + _RUNNER_HISTORY_WAIT_MARGIN


# Evidence-specific wording for the bounded no-usable-history outcome; the run
# itself stays recoverable and its delivery/host/session ownership untouched.
_HISTORY_WAIT_ERRORS = {
    "native_history_missing": (
        "No native history appeared within {seconds}s of the submitted brief. Its outcome is unknown "
        "and stays recoverable; the terminal was not judged dead and the brief was not resent."
    ),
    "native_history_unavailable": (
        "The session's native history stayed unreadable for {seconds}s. Its outcome is unknown and "
        "stays recoverable; nothing was resent or interrupted."
    ),
}


def _history_wait_error(code: str) -> dict:
    """Persisted evidence for the bounded no-usable-history outcome."""
    return {"code": code, "message": _HISTORY_WAIT_ERRORS[code].format(seconds=int(_history_wait_timeout()))}


@contextmanager
def file_lock(store: RunStore, identity: str, *, blocking: bool = False):
    """Cross-process lock shared with the runner (identical lock files)."""
    store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _shared_file_lock(str(store.root), identity, blocking=blocking) as owned:
        yield owned


def lock_held(store: RunStore, identity: str) -> bool:
    return _shared_lock_held(str(store.root), identity)


def _screen_hash(name: str | None) -> str | None:
    if not name:
        return None
    from corral import embed

    text = embed.capture(name, 0, 0)
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest() if text is not None else None


def _fresh_session_for_phase(session: dict) -> dict:
    """Refresh live Pi extension claim phase so admit() loops do not read a frozen dict."""
    if not isinstance(session, dict) or session.get("source") != "pi":
        return session
    sid = str(session.get("id") or "").strip()
    if not sid:
        return session
    try:
        from corral import pi_identity

        live = pi_identity.live_agent_phases()
    except Exception:  # noqa: BLE001 - best-effort live refresh only
        return session
    info = live.get(sid)
    if isinstance(info, dict):
        updated = dict(session)
        updated["agent_phase"] = info.get("phase")
        updated["agent_phase_event"] = info.get("event")
        updated["agent_phase_at"] = info.get("at")
        return updated
    if session.get("agent_phase_at") or session.get("agent_phase_event"):
        updated = dict(session)
        updated.pop("agent_phase", None)
        updated.pop("agent_phase_at", None)
        updated.pop("agent_phase_event", None)
        return updated
    return session


def _refresh_live_session(session: dict, *, check_pane: bool = False) -> dict:
    """Refresh live process/pane flags so admit() loops do not read a frozen dict."""
    if not isinstance(session, dict):
        return session
    updated = session
    if str(session.get("source") or "") == "antigravity":
        path = str(session.get("path") or "")
        if path:
            try:
                from corral import liveness

                root = liveness._antigravity_root_from_path(path)
                if root is not None and (root / "presence").is_dir():
                    updated = dict(session)
                    liveness.annotate_antigravity_sessions([updated], roots=[root], force_override=True)
            except Exception:  # noqa: BLE001 - best-effort live refresh only
                pass
    if check_pane:
        pane = updated.get("keepalive_name") or updated.get("pane")
        if pane:
            try:
                from corral import embed

                if embed.pane_liveness(str(pane)) == "dead":
                    if updated is session:
                        updated = dict(session)
                    updated["live"] = False
            except Exception:  # noqa: BLE001 - best-effort live refresh only
                pass
    return updated


def _evidence_for(session: dict):
    try:
        from corral.attention_signals import inspect_session

        return inspect_session(_fresh_session_for_phase(session))
    except Exception:  # noqa: BLE001 - a broken probe must not wedge supervision
        return None


def _phase(session: dict) -> str:
    """Corral's own working/waiting evidence; unknown never blocks settlement."""
    ev = _evidence_for(session)
    if ev is None:
        return "unknown"
    return str(getattr(ev, "phase", None) or "unknown")


def _is_background_only(session: dict) -> bool:
    """True when working phase reflects only background async work behind an open prompt."""
    ev = _evidence_for(session)
    return bool(getattr(ev, "background_only", False)) if ev is not None else False


def _target_busy(session: dict, *, check_pane: bool = False) -> bool:
    """Use the same fresh foreground-busy evidence at admission and dispatch."""
    live_session = _refresh_live_session(session, check_pane=check_pane)
    return (
        bool(live_session.get("live"))
        and _phase(live_session) == "working"
        and not _is_background_only(live_session)
    )


_COMPOSER_CHROME = set("›❯┃│─━╭╮╰╯┌┐└┘→>-|+ \t")


def _composer_region_text(runtime, name: str | None) -> str | None:
    """Post-filter composer region text from non-dim cells; None when unreadable.

    Shared pipeline behind :func:`composer_state` and
    :func:`composer_occupant_excerpt` so the guard verdict and the rejection
    evidence always describe the same screen read. Never edits the composer.
    """
    import re

    from corral import embed
    from corral.textutil import text_width

    styled = embed.capture(name, 0, 0) if name else None
    if not styled:
        return None
    ansi = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
    rows = []
    for line in styled.splitlines():
        width = max(1, text_width(ansi.sub("", line)))
        cells = embed.parse_screen(line, width, 1)[0]
        rows.append("".join(" " if cell.dim else (cell.ch or "") for cell in cells))
    region = runtime.composer_region("\n".join(rows))
    if region is None:
        return None
    if runtime.id == "cursor":
        region = region.splitlines()[0] if region else ""
    if runtime.id == "opencode":
        # Idle hint with a rotating suggestion (`Ask anything… "<suggestion>"`,
        # v2.2.5, non-dim) is chrome, not a draft. The trailing status line
        # (`Build [auto] · …`) is already excluded by the adapter's
        # composer_region; only the hint line is filtered here so a real
        # draft on the input lines above still counts.
        region = "\n".join(line for line in region.splitlines() if "Ask anything" not in line)
    return region


def composer_state(runtime, name: str | None) -> str:
    """``empty`` / ``draft`` / ``unknown`` from non-dim composer cells; never edits it."""
    region = _composer_region_text(runtime, name)
    if region is None:
        return "unknown"
    content = "".join(ch for ch in region if ch not in _COMPOSER_CHROME)
    for placeholder in _PLACEHOLDERS:
        content = content.replace(placeholder.replace(" ", ""), "")
    return "draft" if any(ch.isalnum() for ch in content) else "empty"


#: Occupant excerpt budget for the composer_not_empty rejection evidence. The
#: coordinator passes through ``error.message[:240]``, so the excerpt is
#: capped well inside that window; single-line collapsed for log safety.
_COMPOSER_EXCERPT_LIMIT = 120


def composer_occupant_excerpt(runtime, name: str | None, limit: int = _COMPOSER_EXCERPT_LIMIT) -> str:
    """Single-line occupant summary for composer_not_empty evidence; ``""`` when none.

    Uses the same post-filter region as :func:`composer_state`, so the text
    shown is the draft that blocked dispatch — not the idle hint or the
    status line the filters already removed. Never edits the composer.
    """
    try:
        region = _composer_region_text(runtime, name)
    except Exception:  # noqa: BLE001 - evidence must never break the guard
        return ""
    if not region:
        return ""
    return " ".join(region.split())[: max(0, limit)]


# Idle composer hints some runtimes draw without the dim attribute.
_PLACEHOLDERS = ("Ask anything", "Add a follow-up", "Plan, search, build anything")


# Startup workspace-trust dialogs of freshly launched agents: the caller chose
# this directory for this run, and Corral's product default skips permission
# prompts. Only the exact affirmative option is ever confirmed.
_TRUST_OPTIONS = {
    "claude": "Yes, I trust this folder",
    "antigravity": "Yes, I trust this folder",
}
_LOGIN_PROMPT = re.compile(
    r"(?i)\b(?:press any key to log ?in|please log ?in|not logged in|sign in to|authentication required)\b"
)
_CONFIRM_FOOTER = re.compile(r"\benter\s+(?:to\s+)?confirm\b", re.IGNORECASE)
_STARTUP_WAIT = 45.0


def _plain(name: str) -> str:
    import re

    from corral import embed

    raw = embed.capture(name, 0, 0) or ""
    return re.sub(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", raw)


def accept_startup_trust(runtime_id: str, name: str) -> bool:
    """Confirm a fresh pane's workspace-trust dialog; True when one was accepted."""
    from corral import embed

    option = _TRUST_OPTIONS.get(runtime_id)
    deadline = time.monotonic() + _STARTUP_WAIT
    while option and time.monotonic() < deadline:
        screen = _plain(name)
        if option not in screen:
            if not _CONFIRM_FOOTER.search(screen) and screen.strip():
                return False  # no dialog: the composer is up
            time.sleep(0.5)
            continue
        for _ in range(4):
            selected = [
                line for line in screen.splitlines()
                if line.lstrip().startswith(("❯", "›", ">", "●", "▸"))
            ]
            if selected and option in selected[-1]:
                embed.send_key(name, "Enter")
                time.sleep(1.0)
                return option not in _plain(name)
            embed.send_key(name, "Down")
            time.sleep(0.3)
            screen = _plain(name)
        return False
    return False


def expired(spec: dict, record: dict) -> bool:
    limit = int(spec.get("queue_timeout") or 0)
    return bool(limit) and record.get("delivery") == "accepted" and time.time() - record["created_at"] > limit


def model_check(requested: str | None, observed: list[str]) -> str | None:
    if not requested:
        return None
    if not observed:
        return "unobserved"
    wanted = requested.lower().split("/")[-1].split(":")[0]
    if all(m.lower().split("/")[-1] == wanted for m in observed):
        return "match"
    if all(wanted in m.lower() for m in observed):
        return "alias_match"
    return "mismatch"


def _blocking_run(store: RunStore, run_id: str, target: str) -> dict | None:
    """Oldest unsettled run on this session when it is not us; None when free."""
    if target.startswith("run:"):
        return None
    pending = store.for_target(target)
    if not pending or pending[0]["run_id"] == run_id:
        return None
    return pending[0]


def _earlier_runs(store: RunStore, run_id: str, target: str) -> bool:
    """Runs on one session dispatch in submit order: wait while an older one is unsettled."""
    return _blocking_run(store, run_id, target) is not None


def _sweep_queued_on_target(store: RunStore, target: str, head_run_id: str) -> None:
    """Maintain downstream queued runs while the head supervisor owns ``target``.

    Keeps ``queue_reason`` / ``queued_behind`` visible, expires runs whose
    ``queue_timeout`` has elapsed, and fails fast behind ``waiting_input`` or
    for runs declaring ``on_busy="reject"``.
    """
    if not target or target.startswith("run:"):
        return
    try:
        head = store.get(head_run_id, private=True)
        pending = store.for_target(target)
    except Exception:  # noqa: BLE001 - best-effort maintenance behind active head
        return
    if head.get("execution") in SETTLED:
        return
    head_waiting = head.get("execution") == "waiting_input"
    for item in pending:
        rid = item.get("run_id")
        if not rid or rid == head_run_id:
            continue
        try:
            rec = store.get(rid, private=True)
        except ControlError:
            continue
        if rec.get("delivery") != "accepted" or rec.get("execution") in SETTLED:
            continue
        spec = rec.get("spec") or {}
        paused = _a2a_spec(spec) and store.a2a_paused()
        settled_now = False
        if not paused:
            if expired(spec, rec):
                try:
                    store.update(
                        rid,
                        {
                            "delivery": "rejected",
                            "execution": "failed",
                            "queue_reason": "earlier_run_on_session",
                            "queued_behind": head_run_id,
                            "error": {
                                "code": "queue_expired",
                                "message": "the target stayed busy past the queue timeout; nothing was sent",
                            },
                        },
                    )
                    settled_now = True
                except ControlError:
                    pass
            elif spec.get("on_busy") == "reject":
                try:
                    store.update(
                        rid,
                        {
                            "delivery": "rejected",
                            "execution": "failed",
                            "error": {
                                "code": "target_busy",
                                "message": f"another run ({head_run_id}) is already active on this session",
                            },
                        },
                    )
                    settled_now = True
                except ControlError:
                    pass
            elif head_waiting:
                try:
                    store.update(
                        rid,
                        {
                            "delivery": "rejected",
                            "execution": "failed",
                            "queue_reason": "earlier_run_on_session",
                            "queued_behind": head_run_id,
                            "error": {
                                "code": "target_waiting_input",
                                "message": f"an earlier run ({head_run_id}) waits on input; answer it first",
                            },
                        },
                    )
                    settled_now = True
                except ControlError:
                    pass
        if settled_now:
            try:
                report_back(store, rid)
            except Exception:  # noqa: BLE001 - report suppression must never affect head run
                pass
            continue
        if (
            rec.get("queue_reason") != "earlier_run_on_session"
            or rec.get("queued_behind") != head_run_id
            or rec.get("execution") != "queued"
        ):
            try:
                store.update(
                    rid,
                    {
                        "execution": "queued",
                        "queue_reason": "earlier_run_on_session",
                        "queued_behind": head_run_id,
                    },
                )
            except ControlError:
                pass


def _settle_crash(store: RunStore, run_id: str, exc: BaseException) -> None:
    current = store.get(run_id)
    if current["execution"] in SETTLED:
        return
    code = getattr(exc, "code", "supervisor_error")
    message = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
    before_input = current["delivery"] == "accepted"
    store.update(
        run_id,
        {
            "delivery": "rejected" if before_input else current["delivery"],
            "execution": "failed" if before_input else "unknown",
            "error": {"code": code, "message": message},
        },
    )


def _seed_hub(hub, session: dict) -> None:
    """Give this process's hub the exact session without a full rescan."""
    store = hub.store
    runtime_id = str(session["source"])
    with store.lock:
        bucket = [s for s in store.sessions.get(runtime_id, []) if s.get("id") != session.get("id")]
        store.sessions[runtime_id] = [session, *bucket]
        if session.get("keepalive_name"):
            from corral.models import session_key

            store.hosted[session_key(session)] = session["keepalive_name"]


def _settle_unknown(store: RunStore, run_id: str, code: str, message: str) -> None:
    """Corral-exact recoverable-unknown evidence, then yield to the shared loop.

    The shared loop exits on its next settled-state read without overwriting
    this evidence (it only writes on timeout/death transitions, neither of
    which fires before that read). Delivery is preserved, never reset.
    """
    try:
        store.update(run_id, {"execution": "unknown", "error": {"code": code, "message": message}})
    except ControlError:
        pass  # someone settled first; our evidence is redundant


def _lock_target(state: dict, store: RunStore, key: str) -> bool:
    """Hold the cross-process target lock for a rebound native key."""
    if not key or key in state["locked_targets"]:
        return True
    owned = state["locks"].enter_context(_shared_file_lock(str(store.root), "target:" + key))
    if not owned:
        return False
    state["locked_targets"].add(key)
    return True


def _bind_native(state: dict, store: RunStore, run_id: str, hub, runtime) -> bool | str:
    """Bind a fresh session to its native history; ``"locked"`` on contention.

    A fresh session gets its native history only after its first turn.
    Preassigned ids (Claude ``--session-id``, Pi ident) bind exactly; the
    others use the store's hosted-identity machinery (Codex claims).
    Returns True when bound (store session_ref/history_path updated).
    """
    from corral.corral_id import corral_id_for_session
    from corral.models import session_key

    record = store.get(run_id)
    binding = state["binding"]
    native_id = record.get("native_id")
    if native_id:
        found = [s for s in runtime.scan_sessions(20, keep_ids={native_id}) if s.get("id") == native_id]
        if not found or not found[0].get("path"):
            return False
        session = found[0]
        session["keepalive_name"] = binding.get("pane") or record.get("host")
        _seed_hub(hub, session)
        hub_key = session_key(session)
        ref = corral_id_for_session(session) or hub_key
        if not _lock_target(state, store, ref):
            return "locked"
        binding.update(
            session_ref=ref,
            hub_key=hub_key,
            native_id=session.get("id"),
            pane=session["keepalive_name"],
            history_path=str(session["path"]),
        )
        store.update(
            run_id, {"session_ref": ref, "history_path": str(session["path"]), "identity_evidence": "preassigned"}
        )
        return True
    hub.store.refresh()
    hub_key = hub.resolve_session_key(binding.get("hub_key") or binding.get("session_ref") or "")
    session = hub.store.find_session(hub_key)
    if not session or session.get("provisional") or not session.get("path"):
        return False
    ref = corral_id_for_session(session) or hub_key
    if not _lock_target(state, store, ref):
        return "locked"
    binding.update(
        session_ref=ref,
        hub_key=hub_key,
        native_id=session.get("id"),
        pane=session.get("keepalive_name"),
        history_path=str(session["path"]),
    )
    store.update(
        run_id, {"session_ref": ref, "history_path": str(session["path"]), "identity_evidence": "hosted_binding"}
    )
    return True


def _follow_continuation(state: dict, store: RunStore, run_id: str, hub, runtime, spec: dict) -> bool | str:
    """Resume may continue in a new native history (Claude ``superseded_by``).

    Only the exact original id or a session whose ``continued_from`` chain
    names it qualifies; the run marker then proves which file holds the run.
    """
    from corral.corral_id import corral_id_for_session
    from corral.models import session_key

    binding = state["binding"]
    original = str(binding.get("native_id") or "")
    if not original:
        raw_ref = str(binding.get("hub_key") or spec.get("session_ref") or binding.get("session_ref") or "")
        runtime_id, _, original = raw_ref.partition(":")
        if runtime_id != runtime.id:
            return False
    if not original:
        return False
    sessions = runtime.scan_sessions(50, keep_ids={original})
    chain = [s for s in sessions if s.get("id") == original or original in (s.get("continued_from") or [])]
    if not chain:
        return False
    latest = max(chain, key=lambda s: float(s.get("mtime") or 0))
    if str(latest.get("path") or "") in {"", str(binding.get("history_path") or "")}:
        return False
    latest["keepalive_name"] = binding.get("pane")
    _seed_hub(hub, latest)
    hub_key = session_key(latest)
    ref = corral_id_for_session(latest) or hub_key
    if not _lock_target(state, store, ref):
        return "locked"
    binding.update(
        session_ref=ref,
        hub_key=hub_key,
        native_id=latest.get("id"),
        history_path=str(latest["path"]),
    )
    store.update(run_id, {"session_ref": ref, "history_path": str(latest["path"])})
    obs = state["obs"]
    obs["reader"], obs["events"], obs["base"] = None, {}, -1
    return True


def _hub_session(hub, key: str) -> dict:
    try:
        return hub.store.find_session(key) or {}
    except Exception:  # noqa: BLE001 - store probes must not wedge supervision
        return {}


def _pane_of(state: dict, record_host: str | None = None) -> str | None:
    return state["binding"].get("pane") or record_host


def corral_hooks(store: RunStore, run_id: str, hub) -> tuple[SupervisorHooks, dict]:
    """Explicit Corral host hooks for the shared runner plus their mutable state.

    ``hub`` is Corral's ``SessionHub`` (hosted terminals). Every side effect
    stays in Corral-owned machinery; the shared runner only orchestrates.
    """
    record = store.get(run_id, private=True)
    spec = record["spec"]
    runtime = hub.registry.get(spec["runtime"])
    state: dict = {
        "binding": {},
        "locks": ExitStack(),
        "locked_targets": {spec.get("session_ref")},
        "startup_dialog": None,
        "obs": {
            "reader": None,
            "events": {},
            "base": None,
            "unavailable_since": None,
            "last_bind": 0.0,
            "last_follow": time.monotonic(),
            "started": time.monotonic(),
        },
        "last_sweep": 0.0,
        "initial_pane_alive": False,
        "baseline_async": None,
        # Only a pane that existed before this run can hold residue or a human draft.
        "composer_guard": spec.get("mode") != "create" and record.get("target_control") == "hosted",
    }

    def _capture_baseline_async(session: dict | None) -> frozenset[str]:
        if not isinstance(session, dict) or str(session.get("source") or "") != "antigravity":
            return frozenset()
        try:
            from corral.attention_signals import antigravity_pending_async

            tokens = antigravity_pending_async(session)
        except Exception:  # noqa: BLE001 - best-effort async baseline only
            return frozenset()
        state["baseline_async"] = tokens
        try:
            store.update(run_id, {"baseline_async": sorted(tokens)})
        except Exception:  # noqa: BLE001 - best-effort persistence for supervisor recovery
            pass
        return tokens

    def _maybe_sweep_target() -> None:
        if spec.get("mode") != "submit":
            return
        now = time.monotonic()
        if now - state["last_sweep"] < _SWEEP_INTERVAL:
            return
        state["last_sweep"] = now
        target_ref = state["binding"].get("session_ref") or spec.get("session_ref") or ""
        _sweep_queued_on_target(store, target_ref, run_id)

    def resolve_target(session_ref: str) -> dict:
        from corral import embed
        from corral.control import resolve_target as _host_resolve
        from corral.corral_id import corral_id_for_session
        from corral.models import session_key

        try:
            session = _host_resolve(hub.registry, session_ref)
        except ControlError as exc:
            raise TargetError(exc.code, exc.message) from exc
        _seed_hub(hub, session)
        mapping = dict(session)
        mapping["pane"] = session.get("keepalive_name")
        try:
            state["initial_pane_alive"] = bool(mapping["pane"] and embed.pane_liveness(mapping["pane"]) == "alive")
        except Exception:  # noqa: BLE001 - best-effort probe only
            state["initial_pane_alive"] = False
        hub_key = session_key(session)
        ref = corral_id_for_session(session) or session_ref
        state["binding"] = {
            "session_ref": ref,
            "hub_key": hub_key,
            "native_id": session.get("id"),
            "pane": mapping["pane"],
            "history_path": session.get("path"),
        }
        return mapping

    def target_busy(session: dict) -> bool:
        _maybe_sweep_target()
        return _target_busy(session, check_pane=bool(state["initial_pane_alive"]))

    # waiting_input semantics (coordinator contract; verified against the
    # shared AgentSessionControl supervisor admit()/observation_changes()).
    # Pre-dispatch, a session already waiting on an earlier native question is
    # rejected here as delivery=rejected/code=target_waiting_input ("answer it
    # first"); the brief is never injected on top of someone else's question.
    # Post-dispatch, execution=waiting_input means THIS run's own delivered
    # turn drew a pending native question (SessKit pending_interaction inside
    # the run's correlated range, or session phase==waiting, or
    # outcome==awaiting_input). Delivery proof (delivery=native_recorded)
    # already stands by then; the callback did its job and the question is
    # target business, not a delivery failure — so there is no auto-settle,
    # no re-queue and no handoff: the run waits for an explicit answer.
    # A coordinator that stops polling after its own budget (e.g. five
    # reconciles) and treats its side as terminal is correct policy, provided
    # it does not expect Corral to settle. To unblock instead, self-check:
    # `corral run status <run_id>` (execution + questions[] request_id),
    # `corral run events <run_id> --after 0` (evidence chain), then
    # `corral run answer <run_id> --request-id <rid> --answers-json
    # '[{"question_id":...}]'`, or `corral run interrupt <run_id>`.
    # `run message` stays blocked while a question is pending, by design.
    def target_waiting(session: dict) -> bool:
        live_session = _refresh_live_session(session, check_pane=bool(state["initial_pane_alive"]))
        return _phase(live_session) == "waiting"

    def host_fresh(fresh_spec: dict, ident: str) -> dict:
        import uuid

        plan = fresh_plan(runtime, fresh_spec["cwd"], fresh_spec.get("model"))
        stored = store.get(run_id, private=True)
        native_id = stored.get("native_id")
        if runtime.id == "pi":
            native_id = ident  # Pi pins --session-id to the hosted ident
        elif native_id is None and runtime.session_id_flag:
            native_id = str(uuid.uuid4())
        if native_id and runtime.id != "pi":
            plan = runtime.with_session_id(plan, native_id) or plan
        title = " ".join(fresh_spec["prompt"].split())[:48] or "Delegated task"
        payload = hub.host_planned_session(plan, runtime.id, title, fresh_spec["cwd"], ident=ident)
        key = payload["key"]
        session = hub.require_session(key)
        name = session.get("keepalive_name")
        store.update(run_id, {"host": name})
        if name and accept_startup_trust(runtime.id, name):
            state["startup_dialog"] = "workspace_trust_accepted"
        state["binding"] = {
            "session_ref": key,
            "hub_key": key,
            "pane": name,
            "native_id": native_id,
            "history_path": None,
        }
        return dict(state["binding"])

    def _hub_key(fallback_ref: str = "") -> str:
        binding = state["binding"]
        return str(binding.get("hub_key") or binding.get("session_ref") or fallback_ref)

    def prepare(session_ref: str, deadline: float):
        from corral.remote.sessions import ActionError

        if _a2a_spec(spec):
            # Pause is a delivery gate, not a failed turn: an in-flight target
            # lock may have been acquired already, but no peer input is typed
            # until the owner resumes the channel.
            last_hb = 0.0
            while store.a2a_paused():
                now_mono = time.monotonic()
                if now_mono - last_hb >= 5.0:
                    last_hb = now_mono
                    try:
                        store.heartbeat(run_id)
                    except Exception:  # noqa: BLE001 - pause heartbeat best effort
                        pass
                try:
                    for item in store.pending_messages(run_id):
                        if (item.get("body") or {}).get("action") == "interrupt":
                            store.message_state(item["id"], "applied", "cancelled while A2A was paused")
                            raise CertainFailure("cancelled", "Interrupted before dispatch while A2A was paused.")
                except CertainFailure:
                    raise
                except Exception:  # noqa: BLE001 - pause message probe best effort
                    pass
                time.sleep(0.2)
        key = _hub_key(session_ref)
        try:
            baseline = hub.prepare_text_delivery(key, deadline)
        except ActionError as exc:
            name = (_hub_session(hub, key)).get("keepalive_name")
            if name and _LOGIN_PROMPT.search(_plain(name)):
                raise CertainFailure(
                    "runtime_login_required",
                    f"{runtime.display_name} is not logged in on this machine; "
                    "log in once in its own terminal, then submit again.",
                ) from exc
            raise CertainFailure("target_unavailable", exc.message) from exc
        session = hub.require_session(key)
        name = session.get("keepalive_name")
        if name:
            store.update(run_id, {"host": name})
            state["binding"]["pane"] = name
        if state["composer_guard"]:
            check = composer_state(runtime, name)
            store.update(run_id, {"composer_check": check})
            if check == "draft":
                # Occupant evidence for the coordinator: error.message is
                # passed through (truncated to [:240] downstream), so the
                # draft excerpt rides in the message itself and is visible in
                # `corral run status <run_id>` under .data.runs[0].error.
                excerpt = composer_occupant_excerpt(runtime, name)
                detail = f" Occupant ({runtime.id}): {excerpt!r}." if excerpt else ""
                raise CertainFailure(
                    "composer_not_empty", "The session's input box already holds text; it was left untouched." + detail
                )
        _capture_baseline_async(session)
        return baseline

    def _send_text(key: str, text: str) -> None:
        """Composite paste→Enter under the pane's shared cross-process lock.

        `hub.send_text` owns Corral's product policy (runtime composer checks,
        opencode API steer, dead-binding recovery) and performs the injection
        through the shared verified terminal implementation. This outer lock
        is the same lock file every Corral process uses, so two runs, the TUI
        and a phone send can never interleave into one composer.
        """
        from corral import embed
        from corral.remote.sessions import ActionError, PartialInjectionError

        name = _pane_of(state)
        try:
            with embed.input_transaction(name, require_process_lock=True):
                hub.send_text(key, text)
        except ActionError as exc:
            raise CertainFailure("input_rejected", exc.message) from exc
        except PartialInjectionError as exc:
            raise UncertainDelivery(exc.message) from exc

    def submit(session_ref: str, text: str) -> None:
        _send_text(_hub_key(session_ref), text)

    def verify(session_ref: str, baseline) -> None:
        # Uncaught hub errors settle exactly like the historical supervisor:
        # delivery preserved, execution unknown, hub error code kept.
        hub.verify_text_injected(_hub_key(session_ref), baseline)

    def interrupt(session_ref: str) -> None:
        from corral.remote.sessions import ActionError, PartialInjectionError

        key = _hub_key(session_ref)
        profile_keys = tuple(getattr(runtime, "interrupt_keys", ("Escape",)) or ("Escape",))
        _ = profile_keys  # interrupt keys stay adapter-owned; the hub sends them.
        try:
            hub.interrupt_session(key)
        except ActionError as exc:
            raise CertainFailure(exc.code or "interrupt_failed", exc.message) from exc
        except PartialInjectionError as exc:
            raise UncertainDelivery(exc.message) from exc

    def answer(session_ref: str, request_id: str, answers) -> dict:
        outcome = hub.answer_question(_hub_key(session_ref), request_id, answers)
        return {"status": (outcome or {}).get("status"), "detail": (outcome or {}).get("detail")}

    def steer(session_ref: str, wire_text: str) -> None:
        _send_text(_hub_key(session_ref), wire_text)

    def _lookup_session() -> dict:
        return _hub_session(hub, _hub_key(spec.get("session_ref") or ""))

    def _ensure_reader(session: dict):
        import sesskit

        obs = state["obs"]
        if obs["reader"] is None:
            obs["reader"] = sesskit.open_activity_reader(dict(session))
        return obs["reader"]

    def open_observation(binding: dict):
        state["obs"] = {
            "reader": None,
            "events": {},
            "base": None,
            "unavailable_since": None,
            "last_bind": 0.0,
            "last_follow": time.monotonic(),
            "started": time.monotonic(),
        }
        return "corral-obs"

    def poll_observation(handle: str, poll_run_id: str, base_seq: int):
        import sesskit
        from agent_session_control.correlation import correlate as _correlate
        from sesskit.models import ActivitySnapshot

        obs = state["obs"]
        if obs["base"] is None:
            obs["base"] = base_seq
        session = _lookup_session()
        if not session.get("path") or session.get("provisional"):
            now = time.monotonic()
            if now - obs["last_bind"] >= _BIND_REFRESH:
                obs["last_bind"] = now
                bound = _bind_native(state, store, run_id, hub, runtime)
                if bound == "locked":
                    _settle_unknown(
                        store, run_id, "target_locked", "Another supervisor owns this native session; control stopped."
                    )
                    return ({"recorded": False}, False, "ready")
                if bound:
                    session = _lookup_session()
            if not session.get("path") or session.get("provisional"):
                if _pane_dead(state, store, run_id):
                    _settle_unknown(
                        store, run_id, "terminal_exited", "The hosted terminal exited before native history appeared."
                    )
                    return ({"recorded": False}, False, "ready")
                # Bound-then-lost has one deterministic owner: the shared
                # observation gate settles native_history_missing. Corral only
                # retries the exact rebind here and otherwise reports
                # unavailable so the engine's budget/message stays exact.
                return ({"recorded": False}, False, "unavailable")
        try:
            reader = _ensure_reader(session)
            poll = reader.poll()
        except Exception:
            obs["unavailable_since"] = obs["unavailable_since"] or time.monotonic()
            if time.monotonic() - obs["unavailable_since"] >= _history_wait_timeout():
                error = _history_wait_error("native_history_unavailable")
                _settle_unknown(store, run_id, error["code"], error["message"])
                return ({"recorded": False}, False, "ready")
            return ({"recorded": False}, False, "unavailable")
        if poll.reset and obs["events"]:
            _settle_unknown(store, run_id, "history_reset", "The native history was replaced; attribution is unknown.")
            return ({"recorded": False}, False, "ready")
        for event in poll.events:
            obs["events"][event.seq] = event
        ordered = [obs["events"][key] for key in sorted(obs["events"])]
        snapshot = ActivitySnapshot(
            state=poll.state,
            events=tuple(ordered),
            outcome=poll.outcome,
            cursor=poll.cursor,
            generation=poll.generation,
        )
        observation = _correlate(
            ordered,
            list(sesskit.derive_turns(snapshot, runtime=runtime.id)),
            poll_run_id,
            obs["base"],
            namespace="Corral",
        )
        now = time.monotonic()
        if not observation.get("recorded") and _pane_dead(state, store, run_id):
            _settle_unknown(store, run_id, "terminal_exited", "The terminal exited before the brief was recorded.")
            return ({"recorded": False}, False, "ready")
        if (
            spec.get("mode") == "submit"
            and not observation.get("recorded")
            and now - obs["started"] > 4.0
            and now - obs["last_follow"] >= _BIND_REFRESH
        ):
            obs["last_follow"] = now
            followed = _follow_continuation(state, store, run_id, hub, runtime, spec)
            if followed == "locked":
                _settle_unknown(
                    store, run_id, "target_locked", "Another supervisor owns this native session; control stopped."
                )
            elif followed:
                obs["unavailable_since"] = None
        if not observation.get("recorded") and poll.state == "unavailable" and not obs["events"]:
            if obs["unavailable_since"] is None:
                obs["unavailable_since"] = now
            if now - obs["unavailable_since"] >= _history_wait_timeout():
                error = _history_wait_error("native_history_unavailable")
                _settle_unknown(store, run_id, error["code"], error["message"])
                return ({"recorded": False}, False, "ready")
        elif observation.get("recorded"):
            obs["unavailable_since"] = None
        _maybe_sweep_target()
        return (observation, False, "ready")

    def close_observation(handle: str) -> None:
        try:
            reader = state["obs"].get("reader")
            close = getattr(reader, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001 - teardown must not fail settlement
            pass
        try:
            state["locks"].close()
        except Exception:  # noqa: BLE001 - teardown must not fail settlement
            pass

    def baseline_of(binding: dict) -> int:
        import sesskit

        session = _lookup_session()
        if state["baseline_async"] is None:
            _capture_baseline_async(session)
        if not session.get("path"):
            return -1
        try:
            snapshot = sesskit.load_activity(dict(session))
        except Exception:  # noqa: BLE001 - unreadable history means unknown baseline
            return -1
        return max((event.seq for event in snapshot.events), default=-1)

    def bind_native(binding: dict):
        """Shared-port native binding: exact preassigned id or hosted claim.

        Called by the runner's await-binding gate while the run has no native
        history. Returns the updated binding once bound, else None. Bounded
        death/ownership outcomes settle here with Corral's exact evidence
        (the runner sees the settled state and stops without overwriting
        it); transient absence simply retries on the next gate pass. The
        never-bound timeout itself belongs to the shared runner
        (``native_binding_missing``); Corral does not settle it here so the
        exact-native-binding failure stays distinct from a bound session
        whose history is missing/unreadable. Never guesses from recency,
        cwd or PID; never parses native history (SessKit owns that).
        """
        state["binding"] = dict(binding)
        if _pane_dead(state, store, run_id):
            _settle_unknown(
                store, run_id, "terminal_exited", "The hosted terminal exited before native history appeared."
            )
            return None
        bound = _bind_native(state, store, run_id, hub, runtime)
        if bound == "locked":
            _settle_unknown(
                store, run_id, "target_locked", "Another supervisor owns this native session; control stopped."
            )
            return None
        if bound:
            return dict(state["binding"])
        return None

    def is_alive(session_ref: str) -> str:
        from corral import embed

        name = _pane_of(state, store.get(run_id).get("host"))
        if not name:
            return "unknown"
        try:
            return embed.pane_liveness(name)
        except Exception:  # noqa: BLE001 - a broken probe reports unknown, never dead
            return "unknown"

    def screen_hash(session_ref: str):
        return _screen_hash(_pane_of(state))

    def phase(session_ref: str) -> str:
        session = _lookup_session()
        if not session:
            return "unknown"
        current_phase = _phase(session)
        if current_phase == "working" and _is_background_only(session):
            if str(session.get("source") or "") == "antigravity":
                from corral.attention_signals import antigravity_pending_async

                baseline_tokens = state.get("baseline_async")
                if baseline_tokens is None:
                    try:
                        raw_saved = store.get(run_id, private=True).get("baseline_async")
                        baseline_tokens = frozenset(raw_saved) if isinstance(raw_saved, list) else frozenset()
                    except Exception:  # noqa: BLE001 - best-effort recovery read
                        baseline_tokens = frozenset()
                    state["baseline_async"] = baseline_tokens
                if antigravity_pending_async(session) - baseline_tokens:
                    return "working"
            return "idle"
        return current_phase

    def list_questions(session_ref: str) -> list:
        try:
            prompts = hub.prompts(_hub_key(session_ref))
        except Exception:  # noqa: BLE001 - questions are evidence, never a crash
            return []
        keep = (
            "request_id",
            "question_id",
            "prompt",
            "header",
            "options",
            "option_details",
            "multi_select",
            "allow_custom",
            "custom_needs_choice",
        )
        return [{key: item.get(key) for key in keep if key in item} for item in prompts]

    hooks = SupervisorHooks(
        resolve_target=resolve_target,
        target_busy=target_busy,
        target_waiting=target_waiting,
        host_fresh=host_fresh,
        prepare=prepare,
        submit=submit,
        verify=verify,
        interrupt=interrupt,
        answer=answer,
        steer=steer,
        open_observation=open_observation,
        poll_observation=poll_observation,
        close_observation=close_observation,
        baseline_of=baseline_of,
        bind_native=bind_native,
        is_alive=is_alive,
        screen_hash=screen_hash,
        phase=phase,
        list_questions=list_questions,
    )
    return hooks, state


def _pane_dead(state: dict, store: RunStore, run_id: str) -> bool:
    from corral import embed

    name = _pane_of(state, store.get(run_id).get("host"))
    try:
        return bool(name) and embed.pane_liveness(name) == "dead"
    except Exception:  # noqa: BLE001 - a broken probe never reports death
        return False


def finalize_run(store: RunStore, run_id: str, state: dict) -> None:
    """Host-owned settle metadata the generic runner does not compute.

    Model compliance and the startup-dialog receipt are Corral product
    evidence; they are patched once, after the shared runner settles, so the
    executor itself stays generic. No-ops when another writer settled first.
    """
    try:
        record = store.get(run_id, private=True)
    except ControlError:
        return
    if record.get("execution") not in SETTLED or record.get("result") is None:
        return
    changes: dict = {}
    if "model_check" not in record:
        observed = record["result"].get("observed_models") or []
        changes["model_check"] = model_check(record.get("spec", {}).get("model"), observed)
    if state.get("startup_dialog") and "startup_dialog" not in record:
        changes["startup_dialog"] = state["startup_dialog"]
    if not changes:
        return
    try:
        store.update(run_id, changes, allow_settled=True)
    except ControlError:
        pass  # settled concurrently; metadata patch is redundant


class Supervisor:
    """Backward-compatible supervisor: shared runner plus Corral host hooks.

    New code should prefer :func:`run_supervisor` with :func:`corral_hooks`
    directly; this facade preserves the historical constructor for existing
    callers. No execution logic lives here.
    """

    def __init__(self, store: RunStore, run_id: str, hub):
        self.store, self.run_id, self.hub = store, run_id, hub
        record = store.get(run_id, private=True)
        self.spec = record["spec"]
        self.runtime = hub.registry.get(self.spec["runtime"])
        self.hooks, self.hook_state = corral_hooks(store, run_id, hub)

    def record(self) -> dict:
        return self.store.get(self.run_id)

    def run(self) -> int:
        rc = run_supervisor(
            self.store, self.run_id, self.hooks, marker_namespace="Corral", history_wait=_runner_history_wait()
        )
        finalize_run(self.store, self.run_id, self.hook_state)
        return rc


#: Caller identity a supervisor inherits from whoever submitted the run.
_INHERITED_IDENTITY = (
    "CORRAL_RUNTIME", "CORRAL_SESSION_ID", "PICKUP_RUNTIME", "PICKUP_SESSION_ID", "SC_RUNTIME", "SC_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID", "PI_SESSION_ID",
)

#: Longest final answer carried back to the sender; the rest stays in run result.
REPORT_BACK_MAX_CHARS = 6000

#: Settled outcomes that are never turned into a message to the sender.
#: ``interrupted`` is normally the owner's own stop, ``unknown`` means the
#: turn could not be attributed, and an answer-less ``completed`` carries no
#: information — waking the sender for any of them is pure echo (the lab
#: measured 21% of agent messages as this class, and each one costs a full
#: context turn on the sender). They stay visible on the run record.
REPORT_BACK_SUPPRESSED = {"interrupted", "unknown"}


def report_back_suppression(record: dict, *, store: RunStore | None = None) -> str | None:
    """Why this settled run must not wake its sender, or None when it should."""
    if record.get("delivery") == "rejected":
        return str((record.get("error") or {}).get("code") or "rejected")
    execution = record.get("execution")
    if execution in REPORT_BACK_SUPPRESSED:
        return execution
    if execution == "completed":
        answer = str(((record.get("result") or {}).get("final_response")) or "").strip()
        if not answer:
            return "empty_answer"
    if execution == "failed" and (record.get("error") or {}).get("code") == "queue_expired":
        return "queue_expired"
    if record.get("reply_consumed"):
        return "manual_reply_sent"
    spec = record.get("spec") or {}
    sender = spec.get("from_agent") or record.get("from_agent")
    receiver = record.get("session_ref") or spec.get("session_ref")
    created_at = float(record.get("created_at") or 0)
    run_id = record.get("run_id")
    if store is not None and sender and receiver and store.exists():
        for other in store.recent(50, None):
            if other.get("run_id") == run_id or other.get("mode") != "submit":
                continue
            if other.get("session_ref") != sender or other.get("from_agent") != receiver:
                continue
            if other.get("delivery") == "rejected":
                continue
            if float(other.get("created_at") or 0) < created_at:
                continue
            parent = other.get("parent_run_id")
            chain = str(other.get("chain_id") or "")
            if parent == run_id or not chain.startswith("report-"):
                return "manual_reply_sent"
    return None


def report_back_text(record: dict) -> str:
    """The notice delivered to the sender when the receiver's turn settles."""
    receiver = record.get("session_ref") or "the receiving agent"
    run_id = record.get("run_id")
    execution = record.get("execution")
    result = record.get("result") or {}
    answer = str(result.get("final_response") or "").strip()
    if execution == "completed" and answer:
        if len(answer) > REPORT_BACK_MAX_CHARS:
            answer = answer[:REPORT_BACK_MAX_CHARS].rstrip() + f"\n… (truncated; corral run result {run_id})"
        return f"[Corral] {receiver} answered your message (run {run_id}):\n\n{answer}"
    error = record.get("error") or {}
    reason = error.get("message") or error.get("code") or "no final answer was recorded"
    return f"[Corral] Your message to {receiver} ended as {execution} (run {run_id}): {reason}"

def report_back(store: RunStore, run_id: str, registry=None) -> dict | None:
    """Deliver a settled message run's outcome to its sending agent, once.

    Agent-to-agent `send --ask` opts into this callback. The notice is an
    ordinary attributed send from the receiver with no footer and no report
    back of its own, so it can never start a loop. Only a completed answer and
    a failed run reach the sender; interrupted, unknown and answer-less turns
    are recorded as ``suppressed`` and never wake it. Failures are recorded on
    the run and never change its outcome.
    """
    try:
        record = store.get(run_id, private=True)
    except ControlError:
        return None
    spec = record.get("spec") or {}
    sender = spec.get("from_agent")
    if not sender or not spec.get("report_back") or record.get("execution") not in SETTLED:
        return None
    if _a2a_spec(spec) and store.a2a_paused():
        # Do not persist an outcome: resume will reconsider this deferred
        # report instead of turning a temporary kill-switch into a failure.
        return {"state": "deferred", "reason": "a2a_paused"}
    if record.get("report_back"):
        return record["report_back"]
    with file_lock(store, "report:" + run_id) as owned:
        if not owned:
            return None
        record = store.get(run_id, private=True)
        if record.get("report_back"):
            return record["report_back"]
        suppressed = report_back_suppression(record, store=store)
        if suppressed:
            outcome = {"state": "suppressed", "reason": suppressed}
            try:
                store.update(run_id, {"report_back": outcome}, allow_settled=True)
            except ControlError:
                pass
            return outcome
        import argparse

        from corral import control_cli
        from corral.runtime.registry import default_registry

        receiver = record.get("session_ref") or spec.get("session_ref")
        # This supervisor inherited the *sender's* environment (its pane
        # identity included); the notice is the receiver speaking, so drop the
        # inherited identity or the sender's own session looks like a self-send.
        for name in _INHERITED_IDENTITY:
            os.environ.pop(name, None)
        os.environ["CORRAL_ACTOR"] = receiver or "corral-report-back"
        args = argparse.Namespace(
            target=sender, message=report_back_text(record), prompt_file=None,
            from_agent=receiver or "none", no_reply_footer=True, no_report_back=True,
            reply_to=run_id, new_chain=False,
            on_busy="queue", queue_timeout=120, idempotency_key=f"report-{run_id}", compact=True)
        try:
            data = control_cli.cmd_send(args, registry or default_registry())["data"]
            outcome = {"state": "sent", "run_id": data["run"]["run_id"]}
        except ControlError as exc:
            if exc.code in {"chain_budget_exhausted", "reply_already_consumed", "invalid_reply_parent"}:
                outcome = {"state": "suppressed", "reason": exc.code}
            else:
                outcome = {"state": "failed", "code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001 - the delivered run's outcome stays intact
            outcome = {"state": "failed", "code": "internal_error", "message": str(exc)}
        try:
            store.update(run_id, {"report_back": outcome}, allow_settled=True)
        except ControlError:
            pass
        return outcome


def _run_and_report(run_id: str) -> int:
    rc = _supervise(run_id)
    try:
        report_back(RunStore(), run_id)
    except Exception:  # noqa: BLE001 - reporting never changes the supervisor's exit
        pass
    return rc


def _next_target_run(store: RunStore, target: str) -> dict | None:
    """Oldest currently unowned run on this target, in durable submit order."""
    for record in store.for_target(target):
        if not lock_held(store, "run:" + record["run_id"]):
            return store.get(record["run_id"], private=True)
    return None


def main(run_id: str, *, target_queue: bool = False) -> int:
    if not target_queue:
        return _run_and_report(run_id)
    store = RunStore()
    record = store.get(run_id, private=True)
    target = (record.get("spec") or {}).get("session_ref")
    if not target:
        return _run_and_report(run_id)
    # Every submit may spawn a contender, but only one target queue owner
    # drains work. Losers return immediately; the winner sees their durable
    # records. A final submit racing shutdown either joins this loop or starts
    # the next owner, so accepted work is never replayed or abandoned.
    with file_lock(store, "target-supervisor:" + target) as owned:
        if not owned:
            return 0
        while True:
            # New intent is inserted under this same handoff lock. Checking
            # here closes the last-read versus lock-release orphan race.
            with file_lock(store, "target-admission:" + target, blocking=True):
                current = _next_target_run(store, target)
                if current is None:
                    return 0
                spec = current.get("spec") or {}
                if _a2a_spec(spec) and store.a2a_paused():
                    return 0
            _run_and_report(current["run_id"])


def _supervise(run_id: str) -> int:
    import corral

    # Import everything up front: a package upgrade during a long run must not
    # mix module versions inside this process.
    from corral import attention_signals, embed, liveness  # noqa: F401
    from corral.remote.sessions import SessionHub

    store = RunStore()
    # Phase 1 (singleton-guarded): heartbeat, version stamp, host hooks and
    # the submit-order gate. Cancellation queued before any input settles here
    # without needing target ownership, mirroring the runner's own entry.
    with file_lock(store, "run:" + run_id) as owned:
        if not owned:
            return 0
        store.heartbeat(run_id, started=True)
        record = store.get(run_id, private=True)
        if record["execution"] in SETTLED:
            return 0
        store.update(run_id, {"supervisor_version": corral.__version__})
        spec = record["spec"]
        if _a2a_spec(spec) and store.a2a_paused():
            return 0
        target = spec.get("session_ref") or ("run:" + run_id)
        hub = SessionHub()
        hooks, state = corral_hooks(store, run_id, hub)
        try:
            if store.get(run_id)["delivery"] == "accepted":
                SupervisorRunner(store, run_id, hooks, marker_namespace="Corral").process_messages(None)
        except Exception:  # noqa: BLE001 - the runner entry re-validates below
            pass
        try:
            # Serialize independent runs per session in submit order; the
            # shared runner re-verifies under its own target lock.
            while True:
                current = store.get(run_id)
                if current["execution"] in SETTLED:
                    return 0
                if current.get("delivery") == "accepted" and expired(spec, current):
                    raise ControlError("queue_expired", "An earlier run kept the session past --queue-timeout.")
                blocker = _blocking_run(store, run_id, target)
                if blocker is None:
                    _sweep_queued_on_target(store, target, run_id)
                    break
                store.heartbeat(run_id)
                try:
                    if store.get(run_id).get("delivery") == "accepted":
                        SupervisorRunner(store, run_id, hooks, marker_namespace="Corral").process_messages(None)
                except Exception:  # noqa: BLE001 - best-effort message processing while queued
                    pass
                current = store.get(run_id)
                if current["execution"] in SETTLED:
                    return 0
                if (
                    blocker.get("execution") == "waiting_input"
                    and current.get("delivery") == "accepted"
                ):
                    # Mirrors the shared runner's admission gate (target_waiting):
                    # a question blocks new input, so fail fast instead of
                    # parking behind it until --queue-timeout. Nothing was sent.
                    raise ControlError(
                        "target_waiting_input",
                        f"The session waits on an earlier question "
                        f"(blocking run {blocker['run_id']}); answer it first.",
                    )
                if spec.get("on_busy") == "reject" and current.get("delivery") == "accepted":
                    raise ControlError(
                        "target_busy",
                        f"The session already has an active or earlier run ({blocker['run_id']}).",
                    )
                store.update(
                    run_id,
                    {"queue_reason": "earlier_run_on_session", "queued_behind": blocker["run_id"]},
                )
                time.sleep(_BUSY_POLL)
        except Exception as exc:  # noqa: BLE001 - every exit leaves an honest terminal state
            _settle_crash(store, run_id, exc)
            return 1
    # Phase 2: the shared entry owns the run lock exclusively from here on.
    # Releasing first is REQUIRED, not optional: the lock is non-reentrant,
    # so calling run_supervisor while holding it returns 0 without executing
    # accepted work. Splitting is race-safe: a competing supervisor that wins
    # the lock executes exactly once (target lock plus settled re-checks), and
    # the loser returns 0 under the pre-existing singleton semantic. There is
    # exactly one execution loop: the shared runner's.
    if _a2a_spec(spec) and store.a2a_paused():
        state["locks"].close()
        return 0
    try:
        rc = run_supervisor(store, run_id, hooks, marker_namespace="Corral", history_wait=_runner_history_wait())
        finalize_run(store, run_id, state)
        return rc
    except Exception as exc:  # noqa: BLE001 - every exit leaves an honest terminal state
        _settle_crash(store, run_id, exc)
        return 1
    finally:
        try:
            state["locks"].close()
        except Exception:  # noqa: BLE001 - teardown must not fail settlement
            pass


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or not sys.argv[1].startswith("run_"):
        raise SystemExit(2)
    if len(sys.argv) == 3 and sys.argv[2] != "--target-queue":
        raise SystemExit(2)
    os.environ.setdefault("CORRAL_CONTROL_SUPERVISOR", "1")
    raise SystemExit(main(sys.argv[1], target_queue=len(sys.argv) == 3))
