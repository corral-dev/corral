"""Per-runtime model & reasoning effort discovery, caching, and switching adapters.

Architecture inspired by T3 Code's per-provider capability model:
- Each active Corral runtime owns its own adapter (`discover`, `normalize_selection`,
  `build_switch_argv`, `apply_argv_to_plan`, `live_slash_commands`).
- Each model entry carries its own supported `efforts` (and optional `variant_ids`
  for runtimes like Antigravity whose CLI encodes `(model, effort)` as a variant slug).
- Catalogs are persisted to `~/.cache/corral/model_catalog.json` (stale-while-revalidate,
  never caching empty/failed probes) and warmed asynchronously when `corral remote` starts.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import select
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_CATALOG_TTL_SEC = 6 * 3600.0
_catalog_lock = threading.Lock()
_catalog_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_disk_loaded = False
_refreshing: set[str] = set()

# In-memory confirmed switch overrides keyed by (runtime, path#id) -> (file_sig, model, effort).
# Cleared automatically as soon as the session's native history file advances past file_sig.
_override_lock = threading.Lock()
_switch_overrides: dict[tuple[str, str], tuple[tuple[int, int] | None, str | None, str | None]] = {}

_EFFORT_ORDER = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_EFFORT_RANK = {name: idx for idx, name in enumerate(_EFFORT_ORDER)}

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,128}$")
_AGY_SLUG_EFFORT_RE = re.compile(r"^(.+?)-(low|medium|high|xhigh|max)$", re.IGNORECASE)
_AGY_LABEL_EFFORT_RE = re.compile(r"^(.+?)\s*\((low|medium|high|xhigh|max)\)$", re.IGNORECASE)


def _sort_efforts(efforts: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in efforts:
        lv = raw.strip().lower()
        if lv and lv not in seen:
            seen.add(lv)
            cleaned.append(lv)
    return sorted(cleaned, key=lambda lv: (_EFFORT_RANK.get(lv, 99), lv))


def _disk_cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "corral" / "model_catalog.json"


def _load_disk_cache_locked() -> None:
    global _disk_loaded
    if _disk_loaded:
        return
    _disk_loaded = True
    path = _disk_cache_path()
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        for rt, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get("updated_at")
            models = entry.get("models")
            if rt == "pi" and entry.get("native_efforts_version") != 1:
                continue
            if isinstance(ts, (int, float)) and isinstance(models, list) and models:
                _catalog_cache[str(rt)] = (float(ts), models)
    except Exception:  # noqa: BLE001 — corrupt cache must never break discovery
        pass


def _save_disk_cache_locked() -> None:
    path = _disk_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            rt: {"updated_at": ts, "models": models, **({"native_efforts_version": 1} if rt == "pi" else {})}
            for rt, (ts, models) in _catalog_cache.items()
            if models
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 — disk cache is best-effort
        pass


def validate_switch_value(value: str | None, *, field: str) -> str | None:
    """Validate an optional model or reasoning effort identifier."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.startswith("-") or not _SAFE_TOKEN_RE.fullmatch(cleaned):
        raise ValueError(f"invalid {field} identifier")
    return cleaned


def _file_sig(path: str) -> tuple[int, int] | None:
    if not path:
        return None
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def record_switch_override(
    raw_session: dict[str, Any],
    *,
    model: str | None,
    effort: str | None,
) -> None:
    key = (
        str(raw_session.get("source") or "").strip().lower(),
        f"{raw_session.get('path') or ''}#{raw_session.get('id') or ''}",
    )
    sig = _file_sig(str(raw_session.get("path") or ""))
    with _override_lock:
        if len(_switch_overrides) > 256:
            _switch_overrides.clear()
        _switch_overrides[key] = (sig, model, effort)


def get_switch_override(raw_session: dict[str, Any]) -> tuple[str | None, str | None] | None:
    key = (
        str(raw_session.get("source") or "").strip().lower(),
        f"{raw_session.get('path') or ''}#{raw_session.get('id') or ''}",
    )
    sig = _file_sig(str(raw_session.get("path") or ""))
    with _override_lock:
        hit = _switch_overrides.get(key)
        if hit is None:
            return None
        saved_sig, model, effort = hit
        if saved_sig is not None and sig is not None and sig != saved_sig:
            _switch_overrides.pop(key, None)
            return None
        return (model, effort)


@dataclass(frozen=True)
class RuntimeModelAdapter:
    runtime_id: str
    executable: str
    supports_model_switch: bool = False
    supports_effort_switch: bool = False
    use_disk_cache: bool = True

    def discover(self) -> list[dict[str, Any]]:
        return []

    def normalize_selection(
        self,
        model: str | None,
        effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str | None, str | None]:
        clean_m = model.strip() if isinstance(model, str) and model.strip() else None
        clean_e = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
        return (clean_m, clean_e)

    def live_slash_commands(
        self,
        *,
        model: str | None,
        effort: str | None,
    ) -> list[str] | None:
        return None

    def build_switch_argv(
        self,
        *,
        target_model: str | None,
        target_effort: str | None,
        changed_model: str | None,
        changed_effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str, ...]:
        return ()

    def apply_argv_to_plan(
        self,
        argv: tuple[str, ...],
        extra_argv: tuple[str, ...],
    ) -> tuple[str, ...]:
        if not extra_argv:
            return argv
        return (*argv, *extra_argv)


class _AntigravityModelAdapter(RuntimeModelAdapter):
    def __init__(self) -> None:
        super().__init__(
            runtime_id="antigravity",
            executable="agy",
            supports_model_switch=True,
            supports_effort_switch=True,
            use_disk_cache=True,
        )

    def discover(self) -> list[dict[str, Any]]:
        exe = shutil.which(self.executable)
        if not exe:
            return []
        try:
            proc = subprocess.run(
                [exe, "models"],
                capture_output=True,
                text=True,
                timeout=25.0,
                check=False,
            )
            if proc.returncode != 0:
                return []
        except (OSError, subprocess.SubprocessError):
            return []

        groups: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            slug = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else slug
            if not slug:
                continue
            slug_match = _AGY_SLUG_EFFORT_RE.match(slug)
            label_match = _AGY_LABEL_EFFORT_RE.match(label)
            if slug_match:
                base_id = slug_match.group(1)
                effort = slug_match.group(2).lower()
                base_label = label_match.group(1).strip() if label_match else base_id
                entry = groups.get(base_id)
                if entry is None:
                    entry = {
                        "id": base_id,
                        "label": base_label,
                        "efforts": [],
                        "variant_ids": {},
                    }
                    groups[base_id] = entry
                    order.append(base_id)
                entry["variant_ids"][effort] = slug
                entry["efforts"].append(effort)
            else:
                if slug not in groups:
                    groups[slug] = {
                        "id": slug,
                        "label": label,
                        "efforts": [],
                        "variant_ids": {},
                    }
                    order.append(slug)

        result: list[dict[str, Any]] = []
        for key in order:
            entry = groups[key]
            efforts = _sort_efforts(entry["efforts"])
            default_effort = (
                "medium"
                if "medium" in efforts
                else ("high" if "high" in efforts else (efforts[0] if efforts else None))
            )
            item: dict[str, Any] = {
                "id": entry["id"],
                "label": entry["label"],
                "efforts": efforts,
            }
            if default_effort:
                item["default_effort"] = default_effort
            if entry["variant_ids"]:
                item["variant_ids"] = entry["variant_ids"]
            result.append(item)
        return result

    def normalize_selection(
        self,
        model: str | None,
        effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str | None, str | None]:
        clean_m = model.strip() if isinstance(model, str) and model.strip() else None
        clean_e = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
        if not clean_m:
            return (None, clean_e)

        # Split `"Gemini 4 Neon (Medium)"` -> `("Gemini 4 Neon", "medium")`
        m_label = _AGY_LABEL_EFFORT_RE.match(clean_m)
        if m_label:
            clean_m = m_label.group(1).strip()
            if clean_e is None:
                clean_e = m_label.group(2).lower()
        else:
            # Split `"gemini-4-neon-medium"` -> `("gemini-4-neon", "medium")`
            m_slug = _AGY_SLUG_EFFORT_RE.match(clean_m)
            if m_slug:
                clean_m = m_slug.group(1).strip()
                if clean_e is None:
                    clean_e = m_slug.group(2).lower()

        low = clean_m.lower()
        for entry in catalog:
            eid = str(entry.get("id") or "")
            elabel = str(entry.get("label") or "")
            if low == eid.lower() or low == elabel.lower():
                return (eid, clean_e)
            variants = entry.get("variant_ids")
            if isinstance(variants, dict):
                for v_effort, v_slug in variants.items():
                    if low == str(v_slug).lower():
                        return (eid, clean_e or str(v_effort).lower())
        return (clean_m, clean_e)

    def build_switch_argv(
        self,
        *,
        target_model: str | None,
        target_effort: str | None,
        changed_model: str | None,
        changed_effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str, ...]:
        norm_model, norm_effort = self.normalize_selection(target_model, target_effort, catalog)
        if not norm_model:
            return ()
        matched = next(
            (e for e in catalog if str(e.get("id") or "").lower() == norm_model.lower()),
            None,
        )
        if matched is not None:
            variants = matched.get("variant_ids")
            if isinstance(variants, dict) and variants:
                eff = norm_effort or str(matched.get("default_effort") or "")
                slug = variants.get(eff)
                if not slug:
                    # Clamp to default or first available effort for this model.
                    default_eff = str(matched.get("default_effort") or "")
                    slug = variants.get(default_eff) or next(iter(variants.values()))
                return ("--model", str(slug))
            return ("--model", str(matched["id"]))
        # Fallback if catalog was empty: pass raw model (+ optional effort).
        args: list[str] = ["--model", norm_model]
        if norm_effort:
            args.extend(["--effort", norm_effort])
        return tuple(args)


class _CodexModelAdapter(RuntimeModelAdapter):
    _DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh", "max"]

    def __init__(self) -> None:
        super().__init__(
            runtime_id="codex",
            executable="codex",
            supports_model_switch=True,
            supports_effort_switch=True,
            use_disk_cache=False,  # `~/.codex/models_cache.json` is already local & <2ms
        )

    def discover(self) -> list[dict[str, Any]]:
        cache_path = Path.home() / ".codex" / "models_cache.json"
        if not cache_path.is_file():
            return []
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
            rows = data.get("models") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                return []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                visibility = item.get("visibility")
                if visibility is not None and visibility != "list":
                    continue
                slug = str(item.get("slug") or item.get("id") or "").strip()
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                label = str(item.get("display_name") or slug).strip()
                raw_levels = item.get("supported_reasoning_levels") or []
                levels = _sort_efforts([
                    str(lv.get("effort") or "")
                    for lv in raw_levels
                    if isinstance(lv, dict) and str(lv.get("effort") or "").strip()
                ])
                if not levels:
                    levels = list(self._DEFAULT_EFFORTS)
                entry: dict[str, Any] = {"id": slug, "label": label, "efforts": levels}
                default_lv = str(item.get("default_reasoning_level") or "").strip().lower()
                if default_lv:
                    entry["default_effort"] = default_lv
                models.append(entry)
        except Exception:  # noqa: BLE001
            return []
        return models

    def build_switch_argv(
        self,
        *,
        target_model: str | None,
        target_effort: str | None,
        changed_model: str | None,
        changed_effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str, ...]:
        args: list[str] = []
        if target_model:
            args.extend(["-m", target_model])
        if target_effort:
            args.extend(["-c", f'model_reasoning_effort="{target_effort}"'])
        return tuple(args)

    def apply_argv_to_plan(
        self,
        argv: tuple[str, ...],
        extra_argv: tuple[str, ...],
    ) -> tuple[str, ...]:
        if not extra_argv:
            return argv
        # `codex resume [OPTIONS] [SESSION_ID]` requires flags before `<SESSION_ID>`.
        if len(argv) >= 3 and argv[1] == "resume":
            return (*argv[:-1], *extra_argv, argv[-1])
        return (*argv, *extra_argv)


def _pi_native_efforts(executable: str) -> dict[str, list[str]] | None:
    """Ask a separate non-persistent Pi process for each model's native levels."""
    # Pi's configured extensions may register providers; suppressing them
    # drops those models. The process is ephemeral and must not inherit the
    # host's managed-session identity.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CORRAL_", "SC_"))}
    try:
        proc = subprocess.Popen(
            [executable, "--mode", "rpc", "--no-session", "--no-mcp", "--no-skills",
             "--no-context-files", "--no-prompt-templates", "--no-themes"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, env=env,
        )
    except OSError:
        return None
    deadline = time.monotonic() + 15.0
    counter = 0
    pending = b""

    def request(kind: str, **params: str) -> dict[str, Any]:
        nonlocal counter, pending
        counter += 1
        request_id = str(counter)
        if proc.stdin is None or proc.stdout is None:
            raise OSError("Pi RPC pipes are unavailable")
        proc.stdin.write((json.dumps({"id": request_id, "type": kind, **params}) + "\n").encode())
        while True:
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict) and value.get("id") == request_id:
                    return value
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                raise TimeoutError("Pi model capability probe timed out")
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise OSError("Pi RPC exited")
            pending += chunk
            if len(pending) > 16 * 1024 * 1024:
                raise ValueError("Pi model capability response exceeds the read limit")

    try:
        response = request("get_available_models")
        data = response.get("data")
        models = data.get("models") if isinstance(data, dict) else None
        if not response.get("success") or not isinstance(models, list):
            return None
        results: dict[str, list[str]] = {}
        for model in models:
            if not isinstance(model, dict):
                continue
            provider = model.get("provider")
            model_id = model.get("id")
            if not isinstance(provider, str) or not isinstance(model_id, str) or not provider or not model_id:
                continue
            if not model.get("reasoning"):
                results[f"{provider}/{model_id}"] = []
                continue
            switched = request("set_model", provider=provider, modelId=model_id)
            if not switched.get("success"):
                continue
            levels = request("get_available_thinking_levels")
            level_data = levels.get("data")
            values = level_data.get("levels") if isinstance(level_data, dict) else None
            if levels.get("success") and isinstance(values, list) and all(isinstance(x, str) for x in values):
                results[f"{provider}/{model_id}"] = _sort_efforts(values)
        return results
    except (OSError, ValueError, TimeoutError):
        return None
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()


class _PiModelAdapter(RuntimeModelAdapter):
    def __init__(self) -> None:
        super().__init__(
            runtime_id="pi",
            executable="pi",
            supports_model_switch=True,
            supports_effort_switch=True,
            use_disk_cache=True,
        )

    def discover(self) -> list[dict[str, Any]]:
        exe = shutil.which(self.executable)
        if not exe:
            return []
        try:
            proc = subprocess.run(
                [exe, "--list-models"],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if proc.returncode != 0:
                return []
        except (OSError, subprocess.SubprocessError):
            return []

        native_efforts = _pi_native_efforts(exe)
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("provider "):
                continue
            cols = line.split()
            if len(cols) < 5:
                continue
            provider, model_id = cols[0], cols[1]
            thinking = cols[4].lower() == "yes"
            full_id = f"{provider}/{model_id}"
            if full_id in seen:
                continue
            seen.add(full_id)
            models.append({
                "id": full_id,
                "label": model_id,
                "provider": provider,
                "efforts": (native_efforts or {}).get(full_id, []) if thinking else [],
                "_cacheable": native_efforts is not None,
            })
        return models

    def normalize_selection(
        self,
        model: str | None,
        effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str | None, str | None]:
        clean_m = model.strip() if isinstance(model, str) and model.strip() else None
        clean_e = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
        if not clean_m:
            return (None, clean_e)
        low = clean_m.lower()
        for entry in catalog:
            eid = str(entry.get("id") or "")
            if low == eid.lower():
                return (eid, clean_e)
        if "/" not in clean_m:
            suffix = f"/{low}"
            matches = [str(entry.get("id") or "") for entry in catalog
                       if str(entry.get("id") or "").lower().endswith(suffix)]
            if len(matches) == 1:
                return (matches[0], clean_e)
        return (clean_m, clean_e)

    def live_slash_commands(
        self,
        *,
        model: str | None,
        effort: str | None,
    ) -> list[str] | None:
        commands: list[str] = []
        if model:
            commands.append(f"/model {model}")
        if effort:
            commands.append(f"/thinking {effort}")
        return commands or None

    def build_switch_argv(
        self,
        *,
        target_model: str | None,
        target_effort: str | None,
        changed_model: str | None,
        changed_effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str, ...]:
        norm_model, norm_effort = self.normalize_selection(target_model, target_effort, catalog)
        args: list[str] = []
        if norm_model:
            args.extend(["--model", norm_model])
        if norm_effort:
            args.extend(["--thinking", norm_effort])
        return tuple(args)


class _ClaudeModelAdapter(RuntimeModelAdapter):
    _BUNDLED_MODELS: list[dict[str, Any]] = [
        {"id": "claude-opus-5-5", "label": "Opus 5.5", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "efforts": ["low", "medium", "high"]},
        {"id": "claude-fable-5-2", "label": "Fable 5.2", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"id": "claude-opus-4-6", "label": "Opus 4.6", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"id": "claude-sonnet-4-6", "label": "Sonnet 4.6", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"id": "claude-haiku-4-5", "label": "Haiku 4.5", "efforts": ["low", "medium", "high"]},
    ]

    def __init__(self) -> None:
        super().__init__(
            runtime_id="claude",
            executable="claude",
            # SessionHub uses Claude's native session-only picker, not argv or
            # the direct slash-command setters which can save user-wide defaults.
            supports_model_switch=True,
            supports_effort_switch=True,
            use_disk_cache=False,
        )

    def discover(self) -> list[dict[str, Any]]:
        models = [dict(m) for m in self._BUNDLED_MODELS]
        seen = {m["id"].lower() for m in models}
        settings_path = Path.home() / ".claude" / "settings.json"
        if settings_path.is_file():
            try:
                data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
                configured = str(data.get("model") or "").strip()
                if (
                    configured
                    and configured.lower() not in {"opus", "sonnet", "haiku", "default"}
                    and configured.lower() not in seen
                ):
                    models.insert(0, {
                        "id": configured,
                        "label": configured,
                        "efforts": ["low", "medium", "high", "xhigh", "max"],
                    })
            except Exception:  # noqa: BLE001
                pass
        return models

    def build_switch_argv(
        self,
        *,
        target_model: str | None,
        target_effort: str | None,
        changed_model: str | None,
        changed_effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str, ...]:
        args: list[str] = []
        if target_model:
            args.extend(["--model", target_model])
        if target_effort:
            args.extend(["--effort", target_effort])
        return tuple(args)


class _OpenCodeModelAdapter(RuntimeModelAdapter):
    """OpenCode interactive TUI (`opencode -s <id>`) has no `--model` CLI flag."""

    def __init__(self) -> None:
        super().__init__(
            runtime_id="opencode",
            executable="opencode",
            supports_model_switch=False,
            supports_effort_switch=False,
            use_disk_cache=False,
        )


class _CursorModelAdapter(RuntimeModelAdapter):
    def __init__(self) -> None:
        super().__init__(
            runtime_id="cursor",
            executable="agent",
            supports_model_switch=True,
            supports_effort_switch=False,
            use_disk_cache=True,
        )

    def discover(self) -> list[dict[str, Any]]:
        exe = shutil.which(self.executable)
        if not exe:
            return []
        try:
            proc = subprocess.run(
                [exe, "models"],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            if proc.returncode != 0:
                return []
        except (OSError, subprocess.SubprocessError):
            return []
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("Error:") or line.startswith("Usage:"):
                continue
            mid = line.split()[0]
            if mid and mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "label": mid, "efforts": []})
        return models

    def build_switch_argv(
        self,
        *,
        target_model: str | None,
        target_effort: str | None,
        changed_model: str | None,
        changed_effort: str | None,
        catalog: list[dict[str, Any]],
    ) -> tuple[str, ...]:
        if target_model:
            return ("--model", target_model)
        return ()


_ADAPTERS: dict[str, RuntimeModelAdapter] = {
    "antigravity": _AntigravityModelAdapter(),
    "codex": _CodexModelAdapter(),
    "pi": _PiModelAdapter(),
    "claude": _ClaudeModelAdapter(),
    "opencode": _OpenCodeModelAdapter(),
    "cursor": _CursorModelAdapter(),
}


def get_adapter(runtime_id: str) -> RuntimeModelAdapter | None:
    return _ADAPTERS.get((runtime_id or "").strip().lower())


def _cacheable_catalog(models: list[dict[str, Any]]) -> bool:
    return bool(models) and all(item.get("_cacheable", True) for item in models)


def _refresh_runtime_async(rt: str, adapter: RuntimeModelAdapter) -> None:
    with _catalog_lock:
        if rt in _refreshing:
            return
        _refreshing.add(rt)

    def _worker() -> None:
        try:
            models = adapter.discover()
            if _cacheable_catalog(models):
                with _catalog_lock:
                    _catalog_cache[rt] = (time.time(), models)
                    if adapter.use_disk_cache:
                        _save_disk_cache_locked()
        finally:
            with _catalog_lock:
                _refreshing.discard(rt)

    threading.Thread(target=_worker, name=f"corral-models-{rt}", daemon=True).start()


def _get_catalog(runtime_id: str, *, allow_blocking: bool = True) -> list[dict[str, Any]]:
    rt = (runtime_id or "").strip().lower()
    adapter = _ADAPTERS.get(rt)
    if adapter is None or (not adapter.supports_model_switch and not adapter.supports_effort_switch):
        return []

    now = time.time()
    cached_models: list[dict[str, Any]] | None = None
    needs_refresh = False
    with _catalog_lock:
        if adapter.use_disk_cache:
            _load_disk_cache_locked()
        hit = _catalog_cache.get(rt)
        if hit is not None and hit[1]:
            cached_models = list(hit[1])
            needs_refresh = (now - hit[0]) >= _CATALOG_TTL_SEC

    if cached_models is not None:
        if needs_refresh:
            _refresh_runtime_async(rt, adapter)
        return cached_models

    # For fast local adapters (codex JSON, claude static), inline read is <2ms.
    # For subprocess adapters (agy, pi, cursor), non-blocking callers kick off async warm.
    if not allow_blocking and adapter.use_disk_cache:
        _refresh_runtime_async(rt, adapter)
        return []

    # Cold miss: run live discovery once. Never cache empty/failed results.
    models = adapter.discover()
    if _cacheable_catalog(models):
        with _catalog_lock:
            _catalog_cache[rt] = (time.time(), models)
            if adapter.use_disk_cache:
                _save_disk_cache_locked()
    return list(models)


def warm_model_catalogs() -> None:
    """Warm installed runtimes' model catalogs asynchronously on host startup."""

    def _run() -> None:
        now = time.time()
        to_warm: list[tuple[str, RuntimeModelAdapter]] = []
        with _catalog_lock:
            _load_disk_cache_locked()
            for rt, adapter in _ADAPTERS.items():
                if not adapter.supports_model_switch and not adapter.supports_effort_switch:
                    continue
                if not adapter.use_disk_cache:
                    continue
                if not shutil.which(adapter.executable):
                    continue
                hit = _catalog_cache.get(rt)
                if hit is not None and hit[1] and (now - hit[0]) < _CATALOG_TTL_SEC:
                    continue
                to_warm.append((rt, adapter))
        if not to_warm:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(to_warm))) as pool:
            futs = {pool.submit(adapter.discover): (rt, adapter) for rt, adapter in to_warm}
            for fut in concurrent.futures.as_completed(futs):
                rt, adapter = futs[fut]
                try:
                    models = fut.result()
                except Exception:  # noqa: BLE001
                    models = []
                if _cacheable_catalog(models):
                    with _catalog_lock:
                        _catalog_cache[rt] = (time.time(), models)
                        _save_disk_cache_locked()

    threading.Thread(target=_run, name="corral-models-warm", daemon=True).start()


def normalize_runtime_selection(
    runtime_id: str,
    model: str | None,
    effort: str | None,
) -> tuple[str | None, str | None]:
    adapter = get_adapter(runtime_id)
    if adapter is None:
        return (model, effort)
    catalog = _get_catalog(runtime_id) if (model and runtime_id.strip().lower() in {"antigravity", "pi"}) else []
    return adapter.normalize_selection(model, effort, catalog)


def discover_runtime_models(
    runtime_id: str,
    *,
    current_model: str | None = None,
    current_effort: str | None = None,
    allow_blocking: bool = True,
) -> dict[str, Any]:
    """Return available models, per-model reasoning efforts, and switch capabilities."""
    rt = (runtime_id or "").strip().lower()
    adapter = _ADAPTERS.get(rt)
    if adapter is None:
        return {
            "runtime": rt,
            "models": [],
            "efforts": [],
            "can_switch_model": False,
            "can_switch_effort": False,
            "current_model": current_model,
            "current_effort": current_effort,
        }

    catalog = _get_catalog(rt, allow_blocking=allow_blocking)
    norm_model, norm_effort = adapter.normalize_selection(current_model, current_effort, catalog)

    # Strip internal `variant_ids` from wire payload while keeping clean id/label/efforts/provider.
    models: list[dict[str, Any]] = []
    matched_entry: dict[str, Any] | None = None
    efforts_union: list[str] = []
    for entry in catalog:
        eid = str(entry.get("id") or "")
        entry_efforts = list(entry.get("efforts") or [])
        wire: dict[str, Any] = {
            "id": eid,
            "label": str(entry.get("label") or eid),
            "efforts": entry_efforts,
        }
        if entry.get("provider"):
            wire["provider"] = str(entry["provider"])
        if entry.get("default_effort"):
            wire["default_effort"] = str(entry["default_effort"])
        models.append(wire)
        if norm_model and eid.lower() == norm_model.lower():
            matched_entry = wire
        for lv in entry_efforts:
            if lv not in efforts_union:
                efforts_union.append(lv)

    # Ensure the session's current model appears in the list when other options exist.
    if norm_model and matched_entry is None and models:
        models.insert(0, {"id": norm_model, "label": norm_model, "efforts": list(efforts_union)})

    active_efforts = (
        list(matched_entry["efforts"])
        if matched_entry is not None
        else list(efforts_union)
    )
    can_switch_model = adapter.supports_model_switch and len(models) > 1
    can_switch_effort = adapter.supports_effort_switch and len(active_efforts) > 1

    return {
        "runtime": rt,
        "models": models if can_switch_model else [],
        "efforts": active_efforts if can_switch_effort else [],
        "can_switch_model": can_switch_model,
        "can_switch_effort": can_switch_effort,
        "current_model": norm_model,
        "current_effort": norm_effort,
    }


def build_live_slash_commands(
    runtime_id: str,
    *,
    model: str | None,
    effort: str | None,
) -> list[str] | None:
    adapter = get_adapter(runtime_id)
    if adapter is None:
        return None
    return adapter.live_slash_commands(model=model, effort=effort)


def build_resume_extra_argv(
    runtime_id: str,
    *,
    model: str | None,
    effort: str | None,
    changed_model: str | None = None,
    changed_effort: str | None = None,
) -> tuple[str, ...]:
    adapter = get_adapter(runtime_id)
    if adapter is None:
        return ()
    catalog = _get_catalog(runtime_id)
    return adapter.build_switch_argv(
        target_model=model,
        target_effort=effort,
        changed_model=changed_model,
        changed_effort=changed_effort,
        catalog=catalog,
    )


def apply_switch_argv(
    runtime_id: str,
    argv: tuple[str, ...],
    extra_argv: tuple[str, ...],
) -> tuple[str, ...]:
    adapter = get_adapter(runtime_id)
    if adapter is None:
        return (*argv, *extra_argv) if extra_argv else argv
    return adapter.apply_argv_to_plan(argv, extra_argv)


def clear_catalog_cache() -> None:
    """Test helper to reset in-memory catalog cache."""
    global _disk_loaded
    with _catalog_lock:
        _catalog_cache.clear()
        _disk_loaded = False
