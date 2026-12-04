"""Read-only composer completion helpers (skills, workspace files, session model)."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Directories skipped during fallback os.walk workspace indexing.
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "target",
        "build",
        "dist",
        ".build",
        ".swiftpm",
        ".corral-pastes",
    }
)
_SKIP_PREFIXES = (".derivedData",)
_MAX_INDEXED_FILES = 15_000
_FILE_CACHE_TTL_SEC = 5.0
_SKILL_CACHE_TTL_SEC = 10.0

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
_YAML_KV_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str


_file_cache_lock = threading.Lock()
_file_cache: dict[str, tuple[float, list[str]]] = {}

_skill_cache_lock = threading.Lock()
_skill_cache: dict[tuple[str, str], tuple[float, list[SkillEntry]]] = {}

_model_cache_lock = threading.Lock()
_model_cache: dict[tuple[str, str], tuple[tuple[int, int] | None, str | None, str | None]] = {}


def _parse_skill_md(path: Path, fallback_name: str) -> SkillEntry:
    name = fallback_name
    description = ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return SkillEntry(name=name, description="")
    match = _FRONTMATTER_RE.match(raw)
    if match:
        lines = match.group(1).splitlines()
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            kv = _YAML_KV_RE.match(line)
            if kv:
                key = kv.group(1).strip().lower()
                val = kv.group(2).strip()
                if val in (">", ">-", "|", "|-"):
                    folded: list[str] = []
                    idx += 1
                    while idx < len(lines) and (lines[idx].startswith(" ") or lines[idx].startswith("\t")):
                        folded.append(lines[idx].strip())
                        idx += 1
                    val = " ".join(part for part in folded if part)
                    idx -= 1
                else:
                    val = val.strip().strip('"').strip("'").strip()
                if key == "name" and val:
                    name = val
                elif key == "description" and val:
                    description = val
            idx += 1
    if description:
        # Keep concise single-line summary for compact completion rows.
        description = " ".join(description.split())
        if len(description) > 120:
            description = description[:119].rstrip() + "…"
    return SkillEntry(name=name, description=description)


def _skill_roots(runtime: str, cwd: str) -> list[Path]:
    home = Path.home()
    rt = (runtime or "").strip().lower()
    roots: list[Path] = []
    if cwd and os.path.isdir(cwd):
        base = Path(cwd)
        roots.extend(
            [
                base / ".agents" / "skills",
                base / ".claude" / "skills",
                base / ".codex" / "skills",
                base / ".opencode" / "skills",
                base / ".cursor" / "skills",
                base / ".pi" / "skills",
            ]
        )
    runtime_global: dict[str, list[Path]] = {
        "claude": [home / ".claude" / "skills", home / ".agents" / "skills"],
        "codex": [home / ".codex" / "skills", home / ".agents" / "skills"],
        "opencode": [
            home / ".config" / "opencode" / "skills",
            home / ".opencode" / "skills",
            home / ".agents" / "skills",
        ],
        "cursor": [home / ".cursor" / "skills", home / ".agents" / "skills"],
        "pi": [home / ".pi" / "agent" / "skills", home / ".pi" / "skills", home / ".agents" / "skills"],
        "antigravity": [
            home / ".gemini" / "antigravity-cli" / "skills",
            home / ".gemini" / "antigravity-cli" / "builtin" / "skills",
            home / ".gemini" / "config" / "skills",
            home / ".agents" / "skills",
        ],
    }
    roots.extend(runtime_global.get(rt, [home / ".agents" / "skills"]))
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def _scan_skills_uncached(runtime: str, cwd: str) -> list[SkillEntry]:
    by_name: dict[str, SkillEntry] = {}
    for root in _skill_roots(runtime, cwd):
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            entry = _parse_skill_md(skill_md, child.name)
            norm = entry.name.strip().lower()
            if not norm or norm in by_name:
                continue
            by_name[norm] = entry
    return sorted(by_name.values(), key=lambda e: e.name.lower())


def list_session_skills(
    runtime: str,
    cwd: str,
    *,
    query: str = "",
    limit: int = 50,
) -> list[dict[str, str]]:
    """Return runtime-visible skills filtered by ``query``."""
    cache_key = ((runtime or "").strip().lower(), cwd or "")
    now = time.monotonic()
    entries: list[SkillEntry] | None = None
    with _skill_cache_lock:
        hit = _skill_cache.get(cache_key)
        if hit is not None and (now - hit[0]) < _SKILL_CACHE_TTL_SEC:
            entries = hit[1]
    if entries is None:
        entries = _scan_skills_uncached(cache_key[0], cache_key[1])
        with _skill_cache_lock:
            _skill_cache[cache_key] = (now, entries)
    q = (query or "").strip().lstrip("/").lower()
    if q.startswith("skill:"):
        q = q[len("skill:"):]
    cap = max(1, min(int(limit or 50), 200))
    if not q:
        chosen = entries[:cap]
    else:
        prefix: list[SkillEntry] = []
        sub: list[SkillEntry] = []
        desc: list[SkillEntry] = []
        for entry in entries:
            nl = entry.name.lower()
            if nl.startswith(q):
                prefix.append(entry)
            elif q in nl:
                sub.append(entry)
            elif q in entry.description.lower():
                desc.append(entry)
        chosen = (prefix + sub + desc)[:cap]
    return [{"name": e.name, "description": e.description} for e in chosen]


def _list_workspace_files_uncached(cwd: str) -> list[str]:
    if not cwd or not os.path.isdir(cwd):
        return []
    # Fast path: git ls-files respects .gitignore and stays sub-10ms on large repos.
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=cwd,
            capture_output=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0:
            return [
                part.decode("utf-8", errors="replace")
                for part in proc.stdout.split(b"\x00")
                if part
            ][:_MAX_INDEXED_FILES]
    except (OSError, subprocess.SubprocessError):
        pass

    # Fallback: bounded os.walk.
    collected: list[str] = []
    for dirpath, dirnames, filenames in os.walk(cwd):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS and not any(d.startswith(pref) for pref in _SKIP_PREFIXES)
        ]
        rel_dir = os.path.relpath(dirpath, cwd)
        for fname in filenames:
            if fname.startswith(".DS_Store"):
                continue
            rel = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            collected.append(rel.replace(os.sep, "/"))
            if len(collected) >= _MAX_INDEXED_FILES:
                return collected
    return collected


def list_workspace_files(
    cwd: str,
    *,
    query: str = "",
    limit: int = 20,
) -> list[dict[str, str]]:
    """Return ranked workspace file matches under ``cwd``."""
    if not cwd or not os.path.isdir(cwd):
        return []
    now = time.monotonic()
    files: list[str] | None = None
    with _file_cache_lock:
        hit = _file_cache.get(cwd)
        if hit is not None and (now - hit[0]) < _FILE_CACHE_TTL_SEC:
            files = hit[1]
    if files is None:
        files = _list_workspace_files_uncached(cwd)
        with _file_cache_lock:
            _file_cache[cwd] = (now, files)

    q = (query or "").strip().lstrip("@").lower()
    cap = max(1, min(int(limit or 20), 100))
    if not q:
        ranked = files[:cap]
    else:
        name_prefix: list[str] = []
        name_sub: list[str] = []
        path_sub: list[str] = []
        for rel in files:
            low = rel.lower()
            base = low.rsplit("/", 1)[-1]
            if base.startswith(q):
                name_prefix.append(rel)
            elif q in base:
                name_sub.append(rel)
            elif q in low:
                path_sub.append(rel)
        name_prefix.sort(key=lambda p: (len(p.rsplit("/", 1)[-1]), len(p), p))
        name_sub.sort(key=lambda p: (len(p.rsplit("/", 1)[-1]), len(p), p))
        path_sub.sort(key=lambda p: (len(p), p))
        ranked = (name_prefix + name_sub + path_sub)[:cap]

    result: list[dict[str, str]] = []
    for rel in ranked:
        if "/" in rel:
            parent, name = rel.rsplit("/", 1)
        else:
            parent, name = "", rel
        result.append({"path": rel, "name": name, "dir": parent})
    return result


def _file_sig(path: str) -> tuple[int, int] | None:
    if not path:
        return None
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def resolve_session_model(
    raw_session: dict[str, Any] | None, *, include_override: bool = True,
) -> tuple[str | None, str | None]:
    """Cached native selection; optionally include a recent host-side override."""
    if not isinstance(raw_session, dict):
        return (None, None)
    from corral.remote.model_switch import get_switch_override

    if include_override:
        override = get_switch_override(raw_session)
        if override is not None:
            return override
    path = str(raw_session.get("path") or "")
    sid = str(raw_session.get("id") or "")
    cache_key = (str(raw_session.get("source") or ""), f"{path}#{sid}")
    sig = _file_sig(path)
    with _model_cache_lock:
        hit = _model_cache.get(cache_key)
        if hit is not None and hit[0] == sig and sig is not None:
            return (hit[1], hit[2])
    try:
        from sesskit import load_session_model
    except ImportError:
        return (None, None)
    info = load_session_model(raw_session)
    model = info.model
    effort = info.reasoning_level
    runtime = str(raw_session.get("source") or "").strip().lower()
    provider = getattr(info, "provider", None)
    if runtime == "pi" and model and provider:
        model = f"{provider}/{model}"
    if (
        runtime == "antigravity"
        and isinstance(model, str)
        and effort is None
    ):
        # Normalize `"Gemini 4 Neon (Medium)"` -> `("Gemini 4 Neon", "medium")`
        # so the composer footer and effort picker stay aligned across runtimes.
        m = re.match(r"^(.+?)\s*\((low|medium|high|xhigh|max)\)$", model.strip(), re.IGNORECASE)
        if m:
            model = m.group(1).strip()
            effort = m.group(2).lower()
    with _model_cache_lock:
        if len(_model_cache) > 512:
            _model_cache.clear()
        _model_cache[cache_key] = (sig, model, effort)
    return (model, effort)
