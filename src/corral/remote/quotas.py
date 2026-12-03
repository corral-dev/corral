"""Read-only host quota hub backed by local `subswap` CLI."""

from __future__ import annotations

import copy
import json
import subprocess
import threading
import time
from collections.abc import Callable

from corral.external_dependencies import check_dependency, ensure_dependency
from corral.remote import protocol

_POLL_INTERVAL_SECONDS = 15.0
_FAST_TTL_SECONDS = 2.0
_REFRESH_COOLDOWN_SECONDS = 15.0
_DEFAULT_TIMEOUT_SECONDS = 25.0


def find_subswap_binary() -> str | None:
    """Resolve the locally verified executable, including a managed repair."""
    result = check_dependency("subswap")
    return str(result["path"]) if result.get("ok") and result.get("path") else None


def _is_unknown_refresh_flag(stderr: str) -> bool:
    lowered = stderr.lower()
    return "--refresh" in lowered and (
        "unexpected argument" in lowered
        or "unknown" in lowered
        or "unrecognized" in lowered
        or "invalid option" in lowered
    )


def _error_text(proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    if detail:
        return detail.splitlines()[0][:240]
    return f"subswap exited with status {proc.returncode}"


def fetch_subswap_quotas(
    *,
    refresh: bool = False,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Execute `subswap status --json --no-metrics [--refresh]` cleanly.

    Account data is read-only. An incompatible dependency is repaired only
    on the background refresh path; the fast path returns a pending snapshot.
    Older CLIs that reject `--refresh` fall back once to cached status.
    """
    binary = find_subswap_binary()
    if binary is None:
        if not refresh:
            return {
                "available": False,
                "pending": True,
                "reason": "dependency_repairing",
                "fetched_at": time.time(),
            }
        result = ensure_dependency("subswap")
        binary = str(result["path"]) if result.get("ok") and result.get("path") else None
        if binary is None:
            return {
                "available": False,
                "reason": "error",
                "error": str(result.get("issue") or "Unable to automatically update subswap."),
                "fetched_at": time.time(),
            }

    args = [binary, "status", "--json", "--no-metrics"]
    if refresh:
        args.append("--refresh")

    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if refresh and proc.returncode != 0 and _is_unknown_refresh_flag(proc.stderr or ""):
            proc = subprocess.run(
                [binary, "status", "--json", "--no-metrics"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return {
            "available": False,
            "reason": "error",
            "error": "subswap status timed out.",
            "fetched_at": time.time(),
        }
    except OSError as exc:
        return {
            "available": False,
            "reason": "error",
            "error": str(exc),
            "fetched_at": time.time(),
        }

    if proc.returncode != 0:
        return {
            "available": False,
            "reason": "error",
            "error": _error_text(proc),
            "fetched_at": time.time(),
        }

    try:
        snapshot = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {
            "available": False,
            "reason": "error",
            "error": f"Invalid subswap JSON output: {exc.msg}",
            "fetched_at": time.time(),
        }

    if not isinstance(snapshot, dict) or "accounts" not in snapshot:
        return {
            "available": False,
            "reason": "error",
            "error": "Unexpected subswap JSON structure.",
            "fetched_at": time.time(),
        }

    return {
        "available": True,
        "snapshot": snapshot,
        "fetched_at": time.time(),
    }


def _payload_signature(payload: dict) -> str:
    """Content signature ignoring volatile packaging timestamps so idle polls don't broadcast."""
    normalized: dict = {
        "available": bool(payload.get("available")),
        "reason": payload.get("reason"),
        "error": payload.get("error"),
    }
    snap = payload.get("snapshot")
    if isinstance(snap, dict):
        filtered = {k: v for k, v in snap.items() if k != "generated_at"}
        normalized["snapshot"] = filtered
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False)


class _InflightCall:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict | None = None
        self.error: BaseException | None = None


class QuotaHub:
    """Thread-safe, read-only quota aggregator with in-flight coalescing and watch polling."""

    def __init__(
        self,
        *,
        on_event: Callable[[str, dict], None] | None = None,
        poll_interval: float = _POLL_INTERVAL_SECONDS,
        fast_ttl: float = _FAST_TTL_SECONDS,
        refresh_cooldown: float = _REFRESH_COOLDOWN_SECONDS,
        fetcher: Callable[[bool], dict] | None = None,
    ) -> None:
        self._on_event = on_event
        self._poll_interval = max(0.05, float(poll_interval))
        self._fast_ttl = max(0.0, float(fast_ttl))
        self._refresh_cooldown = max(0.0, float(refresh_cooldown))
        self._fetcher = fetcher or (lambda refresh: fetch_subswap_quotas(refresh=refresh))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._watchers = 0
        self._stop = False
        self._suspended = False
        self._poll_thread: threading.Thread | None = None
        self._last_payload: dict | None = None
        self._last_signature: str | None = None
        self._last_fast_at: float = 0.0
        self._last_refresh_at: float = 0.0
        self._inflight: dict[bool, _InflightCall] = {}
        self._background_refresh_running = False
        self._refresh_pending = False

    def fast_snapshot(self) -> dict:
        """Return a fresh-enough cached payload in 0 ms, else do a fast local `subswap status` read."""
        now = time.monotonic()
        with self._lock:
            if self._background_refresh_running and self._last_payload is not None:
                return copy.deepcopy(self._last_payload)
            if (
                self._last_payload is not None
                and bool(self._last_payload.get("available"))
                and self._last_fast_at > 0.0
                and (now - self._last_fast_at) < self._fast_ttl
            ):
                return copy.deepcopy(self._last_payload)
        payload = self.snapshot(refresh=False)
        if payload.get("pending"):
            self.trigger_background_refresh(prev_payload=payload)
        return payload

    def snapshot(self, *, refresh: bool = False) -> dict:
        """Return the current quota payload, coalescing concurrent runs."""
        want_refresh = bool(refresh)
        with self._lock:
            call = self._inflight.get(want_refresh)
            if call is None and not want_refresh:
                call = self._inflight.get(True)
                if call is not None:
                    want_refresh = True
            if call is None:
                call = _InflightCall()
                self._inflight[want_refresh] = call
                owner = True
            else:
                owner = False

        if not owner:
            call.event.wait()
            if call.error is not None:
                raise call.error
            return copy.deepcopy(call.result or {})

        try:
            payload = self._fetcher(want_refresh)
            sig = _payload_signature(payload)
            now = time.monotonic()
            with self._lock:
                self._last_payload = copy.deepcopy(payload)
                self._last_signature = sig
                self._last_fast_at = now
                if want_refresh and bool(payload.get("available")):
                    self._last_refresh_at = now
                call.result = payload
            return copy.deepcopy(payload)
        except BaseException as exc:
            call.error = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(want_refresh, None)
                call.event.set()

    def watch_subscribe(self) -> tuple[bool, dict | None]:
        """Increment watcher count synchronously, returning (needs_live_refresh, fresh_cached)."""
        now = time.monotonic()
        with self._lock:
            self._watchers += 1
            cached: dict | None = None
            if (
                self._last_payload is not None
                and bool(self._last_payload.get("available"))
                and self._last_fast_at > 0.0
                and (now - self._last_fast_at) < self._fast_ttl
            ):
                cached = copy.deepcopy(self._last_payload)
            needs_refresh = (
                self._last_refresh_at == 0.0
                or (now - self._last_refresh_at) >= self._refresh_cooldown
            )
            self._ensure_poll_thread_locked()
            return needs_refresh, cached

    def watch(self) -> dict:
        """Subscribe a quota watcher and return fast local state immediately."""
        _needs_refresh, cached = self.watch_subscribe()
        if cached is not None:
            return cached
        return self.fast_snapshot()

    def trigger_background_refresh(self, *, prev_payload: dict | None = None) -> None:
        """Run one live refresh off-thread and push CH_QUOTAS when state changes."""
        prev_sig = _payload_signature(prev_payload) if prev_payload is not None else None
        with self._lock:
            if self._stop or self._suspended:
                return
            if self._background_refresh_running:
                # Never lose the request behind an in-flight run: the run's
                # finally starts exactly one follow-up refresh.
                self._refresh_pending = True
                return
            self._background_refresh_running = True

        def _run() -> None:
            retry = False
            try:
                payload = self.snapshot(refresh=True)
                if not (self._stop or self._suspended):
                    sig = _payload_signature(payload)
                    if (prev_sig is None or sig != prev_sig) and self._on_event is not None:
                        self._on_event(protocol.CH_QUOTAS, payload)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._background_refresh_running = False
                    if self._refresh_pending:
                        self._refresh_pending = False
                        retry = not (self._stop or self._suspended)
            if retry:
                self.trigger_background_refresh(prev_payload=None)

        try:
            threading.Thread(
                target=_run,
                daemon=True,
                name="corral-quota-refresh",
            ).start()
        except RuntimeError:
            with self._lock:
                self._background_refresh_running = False

    def unwatch(self) -> None:
        """Release a quota watcher; stops polling once watcher count reaches zero."""
        with self._cond:
            self._watchers = max(0, self._watchers - 1)
            self._cond.notify_all()

    def suspend(self) -> None:
        """Pause background polling for a capability toggle without shutting down.

        Watcher accounting and the clients' channel subscriptions survive, so
        re-enabling resumes the same poll thread and pushes fresh state without
        a re-watch. ``stop()`` remains the only terminal shutdown.
        """
        with self._cond:
            if self._stop or self._suspended:
                return
            self._suspended = True
            self._cond.notify_all()

    def resume(self) -> bool:
        """Resume polling after a capability toggle; True when it re-enabled."""
        with self._cond:
            if self._stop or not self._suspended:
                return False
            self._suspended = False
            self._cond.notify_all()
            polling = self._watchers > 0
            if polling:
                self._ensure_poll_thread_locked()
        if polling:
            # Clients kept their subscription through the pause and may have
            # received a disabled payload; push one current snapshot without
            # waiting a full poll interval (and regardless of signature).
            self.trigger_background_refresh(prev_payload=None)
        return True

    def stop(self) -> None:
        """Stop background polling cleanly on daemon shutdown."""
        with self._cond:
            self._stop = True
            self._suspended = False
            self._watchers = 0
            self._refresh_pending = False
            thread = self._poll_thread
            self._cond.notify_all()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _ensure_poll_thread_locked(self) -> None:
        if self._stop or self._suspended:
            return
        if self._poll_thread is None or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                daemon=True,
                name="corral-quota-watch",
            )
            self._poll_thread.start()

    def _poll_loop(self) -> None:
        while True:
            with self._cond:
                if self._stop or self._watchers <= 0:
                    return
                if self._suspended:
                    # Parked, not leaked: suspend()/resume() reuses this thread.
                    self._cond.wait()
                    continue
                self._cond.wait(timeout=self._poll_interval)
                if self._stop or self._suspended or self._watchers <= 0:
                    continue
                prev_sig = self._last_signature

            try:
                payload = self.snapshot(refresh=False)
            except Exception:
                continue

            if self._suspended:
                # A toggle landed while the fetch was in flight; resume()
                # triggers the refresh that is allowed to push.
                continue
            if payload.get("pending"):
                self.trigger_background_refresh(prev_payload=payload)
                continue
            sig = _payload_signature(payload)
            if sig != prev_sig and self._on_event is not None:
                self._on_event(protocol.CH_QUOTAS, payload)
