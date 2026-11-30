"""External skill synchronization adapter for Corral plugins.

Corral does not maintain its own runtime skill-directory mapping for plugins.
Instead, plugin install/enable/disable/remove/doctor delegates cross-runtime
skill distribution to an external skill sync backend:

1. ``agentsync skill`` (standalone Go binary, zero Node.js dependency, covers
   26+ runtimes including Claude Code, Codex, OpenCode, Cursor, Pi, Antigravity)
2. ``skills`` binary (or opt-in ``CORRAL_SKILL_SYNC_BACKEND=npx-skills``)
3. Graceful skip with an install hint when no backend is installed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

OWNER_PREFIX = "corral-plugin:"
ENV_BACKEND = "CORRAL_SKILL_SYNC_BACKEND"

_VALID_BACKENDS = {"auto", "agentsync", "skills", "npx-skills", "none"}
_AGENTSYNC_SKILL_SUPPORT: dict[str, bool] = {}


def owner_for_plugin(plugin_name: str) -> str:
    return f"{OWNER_PREFIX}{plugin_name}"


def discover_skill_names(skills_dir: Path | str | None) -> list[str]:
    """Return valid skill folder names found under ``skills_dir``."""
    if not skills_dir:
        return []
    root = Path(skills_dir)
    if not root.is_dir():
        return []
    if (root / "SKILL.md").is_file():
        return [root.name]
    names: list[str] = []
    for entry in sorted(root.iterdir()):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        if (entry / "SKILL.md").is_file():
            names.append(entry.name)
    return names


def _agentsync_supports_skill(exe: str) -> bool:
    cached = _AGENTSYNC_SKILL_SUPPORT.get(exe)
    if cached is not None:
        return cached
    try:
        res = subprocess.run(
            [exe, "skill", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        ok = res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    _AGENTSYNC_SKILL_SUPPORT[exe] = ok
    return ok


def resolve_backend() -> tuple[str, list[str]]:
    """Select the configured or available external skill sync backend."""
    pref = os.environ.get(ENV_BACKEND, "auto").strip().lower() or "auto"
    if pref not in _VALID_BACKENDS:
        pref = "auto"

    if pref == "none":
        return ("none", [])

    if pref in {"auto", "agentsync"}:
        exe = shutil.which("agentsync")
        if exe and _agentsync_supports_skill(exe):
            return ("agentsync", [exe])
        if pref == "agentsync":
            return ("none", [])

    if pref in {"auto", "skills"}:
        exe = shutil.which("skills")
        if exe:
            return ("skills", [exe])
        if pref == "skills":
            return ("none", [])

    if pref == "npx-skills":
        npx = shutil.which("npx")
        if npx:
            return ("npx-skills", [npx, "--yes", "skills"])
        return ("none", [])

    return ("none", [])


def _missing_backend_result(action: str, names: list[str]) -> dict[str, Any]:
    return {
        "backend": "none",
        "action": action,
        "status": "skipped",
        "skills": names,
        "actions": [],
        "conflicts": [],
        "hint": (
            "Install agentsync (brew install --cask x0c/tap/agentsync) "
            "to auto-sync plugin skills across coding-agent runtimes."
        ),
    }


def _parse_json_stdout(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _run_agentsync(cmd: list[str], *, action: str, names: list[str]) -> dict[str, Any]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "backend": "agentsync",
            "action": action,
            "status": "error",
            "skills": names,
            "actions": [],
            "conflicts": [],
            "error": str(exc),
        }

    payload = _parse_json_stdout(proc.stdout)
    if payload is not None:
        conflicts = payload.get("conflicts") if isinstance(payload.get("conflicts"), list) else []
        ok = bool(payload.get("ok", proc.returncode == 0))
        status = "applied" if ok else ("conflict" if conflicts else "error")
        out: dict[str, Any] = {
            "backend": "agentsync",
            "action": action,
            "status": status,
            "mode": str(payload.get("mode") or ""),
            "skills": names,
            "actions": payload.get("actions") if isinstance(payload.get("actions"), list) else [],
            "conflicts": conflicts,
        }
        if not ok and proc.stderr.strip():
            out["error"] = proc.stderr.strip()
        return out

    return {
        "backend": "agentsync",
        "action": action,
        "status": "error" if proc.returncode != 0 else "applied",
        "skills": names,
        "actions": [],
        "conflicts": [],
        "error": (proc.stderr or proc.stdout).strip() or f"agentsync exited {proc.returncode}",
    }


def _run_skills_cli_add(
    base_cmd: list[str],
    backend: str,
    skills_dir: Path,
    names: list[str],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if dry_run:
        return {
            "backend": backend,
            "action": "install",
            "status": "planned",
            "skills": names,
            "actions": [],
            "conflicts": [],
        }
    cmd = [*base_cmd, "add", str(skills_dir), "--global", "--yes"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "backend": backend,
            "action": "install",
            "status": "error",
            "skills": names,
            "actions": [],
            "conflicts": [],
            "error": str(exc),
        }
    if proc.returncode != 0:
        return {
            "backend": backend,
            "action": "install",
            "status": "error",
            "skills": names,
            "actions": [],
            "conflicts": [],
            "error": (proc.stderr or proc.stdout).strip() or f"{backend} exited {proc.returncode}",
        }
    return {
        "backend": backend,
        "action": "install",
        "status": "applied",
        "skills": names,
        "actions": [{"skill": n, "action": "add", "state": "applied"} for n in names],
        "conflicts": [],
    }


def _run_skills_cli_remove(
    base_cmd: list[str],
    backend: str,
    names: list[str],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if not names:
        return {
            "backend": backend,
            "action": "remove",
            "status": "no_skills",
            "skills": [],
            "actions": [],
            "conflicts": [],
        }
    if dry_run:
        return {
            "backend": backend,
            "action": "remove",
            "status": "planned",
            "skills": names,
            "actions": [],
            "conflicts": [],
        }
    actions: list[dict[str, Any]] = []
    for name in names:
        cmd = [*base_cmd, "remove", name, "--global", "--yes"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "backend": backend,
                "action": "remove",
                "status": "error",
                "skills": names,
                "actions": actions,
                "conflicts": [],
                "error": str(exc),
            }
        if proc.returncode != 0:
            return {
                "backend": backend,
                "action": "remove",
                "status": "error",
                "skills": names,
                "actions": actions,
                "conflicts": [],
                "error": (proc.stderr or proc.stdout).strip() or f"{backend} exited {proc.returncode}",
            }
        actions.append({"skill": name, "action": "remove", "state": "removed"})
    return {
        "backend": backend,
        "action": "remove",
        "status": "applied",
        "skills": names,
        "actions": actions,
        "conflicts": [],
    }


def sync_plugin_skills(
    plugin_name: str,
    skills_dir: Path | str | None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install/update skills shipped by ``plugin_name`` via the external backend."""
    names = discover_skill_names(skills_dir)
    if not names:
        return {
            "backend": "none",
            "action": "install",
            "status": "no_skills",
            "skills": [],
            "actions": [],
            "conflicts": [],
        }

    backend, base_cmd = resolve_backend()
    if backend == "none":
        return _missing_backend_result("install", names)

    resolved_dir = Path(str(skills_dir))
    if backend == "agentsync":
        cmd = [*base_cmd, "skill", "install", str(resolved_dir), "--owner", owner_for_plugin(plugin_name), "--json"]
        if dry_run:
            cmd.append("--check")
        res = _run_agentsync(cmd, action="install", names=names)
        if dry_run and res.get("status") == "applied":
            res["status"] = "planned"
        return res

    return _run_skills_cli_add(base_cmd, backend, resolved_dir, names, dry_run=dry_run)


def unsync_plugin_skills(
    plugin_name: str,
    skills_dir: Path | str | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove unchanged owned skills belonging to ``plugin_name`` via backend."""
    names = discover_skill_names(skills_dir)
    backend, base_cmd = resolve_backend()
    if backend == "none":
        return _missing_backend_result("remove", names)

    if backend == "agentsync":
        cmd = [*base_cmd, "skill", "remove", "--owner", owner_for_plugin(plugin_name), "--json"]
        if dry_run:
            cmd.append("--check")
        res = _run_agentsync(cmd, action="remove", names=names)
        if dry_run and res.get("status") == "applied":
            res["status"] = "planned"
        return res

    return _run_skills_cli_remove(base_cmd, backend, names, dry_run=dry_run)


def plugin_skills_status(
    plugin_name: str,
    skills_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of delegated skill status for ``plugin_name``."""
    names = discover_skill_names(skills_dir)
    backend, base_cmd = resolve_backend()
    if backend == "none":
        return _missing_backend_result("status", names)

    if backend == "agentsync":
        cmd = [*base_cmd, "skill", "status", "--owner", owner_for_plugin(plugin_name), "--json"]
        res = _run_agentsync(cmd, action="status", names=names)
        if res.get("status") == "applied":
            res["status"] = "current"
        return res

    return {
        "backend": backend,
        "action": "status",
        "status": "unmanaged",
        "skills": names,
        "actions": [],
        "conflicts": [],
    }
