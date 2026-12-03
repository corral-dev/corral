"""Stdlib-only external executable plugin runtime and ``corral plugin`` CLI.

Design authority: ``docs/design/PLUGIN_ARCHITECTURE_DESIGN.md``.
Plugins live under ``$XDG_CONFIG_HOME/corral/plugins/<name>/`` so upgrades to
Core via Homebrew, ``install.sh``, or ``uv`` never wipe user-installed plugins.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from corral.cli_contract import (
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_USAGE,
    config_home,
    corral_bin,
    error_envelope,
    ok_envelope,
    plugins_dir,
    state_dir,
    tsv_cell,
)
from corral.skill_sync import plugin_skills_status, sync_plugin_skills, unsync_plugin_skills
from corral.state_contracts import (
    acquire_host_lease,
    list_hidden_sessions,
    list_host_leases,
    register_hidden_session,
    release_host_lease,
    unregister_hidden_session,
)

SCHEMA_VERSION = 1
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_CMD_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

ACTIVE_RUNTIMES_CSV = "claude,codex,opencode,cursor,pi,antigravity"

RESERVED_COMMANDS: frozenset[str] = frozenset(
    {
        "list",
        "search",
        "show",
        "export",
        "share",
        "context",
        "plan",
        "describe",
        "diagnose",
        "cache",
        "remote",
        "login",
        "logout",
        "whoami",
        "shim",
        "observer",
        "tcc",
        "update",
        "skills",
        "plugin",
        "internal",
        "flex",
        "claude",
        "codex",
        "opencode",
        "cursor",
        "pi",
        "antigravity",
        "kimi",
    }
)

OFFICIAL_PLUGINS: dict[str, dict[str, Any]] = {
    "workflow": {
        "commands": ("workflow", "wf"),
        "description": "Multi-stage Python workflow orchestration, capability routing, and playbooks.",
        "repo_subdir": "plugins/workflow",
        "default_repo": "corral-dev/corral-tui",
    },
    "a2a": {
        "commands": ("a2a", "send"),
        "description": "Agent-to-agent peer messaging, capacity guards, kill-switch, and audit controls.",
        "repo_subdir": "plugins/a2a",
        "default_repo": "corral-dev/corral-tui",
    },
    "subswap": {
        "commands": ("quotas",),
        "description": "Read-only Subswap quota monitoring for Mac, iPhone, and CLI.",
        "repo_subdir": "plugins/subswap",
        "default_repo": "corral-dev/corral-tui",
    },
}


#: External executables Core may verify and repair from a reviewed distribution.
#: A manifest may only name these; any other name is rejected so an untrusted
#: plugin can never steer Core toward a new download source.
TRUSTED_EXTERNAL_DEPENDENCIES: frozenset[str] = frozenset({"subswap"})
_EXTERNAL_DEPENDENCY_KEYS: frozenset[str] = frozenset({"name", "minimum_version"})
_VERSION_RE = re.compile(r"^v?\d{1,4}(?:\.\d{1,4}){0,3}(?:[-+][0-9A-Za-z][0-9A-Za-z.-]{0,31})?$")
_DEPENDENCY_HELP_TOKENS: frozenset[str] = frozenset({"-h", "--help"})
_DEPENDENCY_CHECK_TTL_SECONDS = 5.0


class PluginError(Exception):
    """Structured plugin error rendered as an agent-friendly JSON envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = EXIT_ERROR,
        *,
        hint: str | None = None,
        next_commands: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.hint = hint
        self.next_commands = list(next_commands or [])


def _core_version() -> str:
    try:
        from corral import __version__

        return str(__version__)
    except Exception:
        return "0.0.0"


def _atomic_write_text(dest: Path, text: str, *, mode: int = 0o600) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(dest.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def _atomic_write_json(dest: Path, payload: Any, *, mode: int = 0o600) -> None:
    _atomic_write_text(dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=mode)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_inside(plugin_dir: Path, rel_path: str, *, field_name: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
        raise PluginError("invalid_manifest", f"Invalid {field_name!r} in plugin manifest.", EXIT_USAGE)
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise PluginError("invalid_manifest", f"{field_name!r} must be a relative path inside plugin dir.", EXIT_USAGE)
    plugin_resolved = plugin_dir.resolve()
    resolved = (plugin_resolved / candidate).resolve()
    try:
        resolved.relative_to(plugin_resolved)
    except ValueError as exc:
        raise PluginError(
            "invalid_manifest",
            f"Path traversal rejected for {field_name!r}: {rel_path}",
            EXIT_USAGE,
        ) from exc
    return resolved


def _validated_plugin_name(name: Any) -> str:
    """Validate a caller-supplied plugin name before any filesystem access."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise PluginError(
            "invalid_name",
            f"Invalid plugin name {name!r}; expected {_NAME_RE.pattern}.",
            EXIT_USAGE,
            hint="Pass an installed plugin name such as 'workflow'.",
        )
    return name


def _contained_plugin_dir(root: Path, name: Any) -> Path:
    """Resolve ``<plugins root>/<name>`` and require direct, symlink-free containment.

    Lifecycle mutations only ever operate on the real directory the installer
    created; a traversing name or a symlinked plugin directory is rejected
    before anything is read, written, or removed.
    """
    validated = _validated_plugin_name(name)
    resolved_root = root.expanduser().resolve()
    candidate = resolved_root / validated
    if candidate.is_symlink():
        raise PluginError(
            "unsafe_plugin_path",
            f"Refusing to manage symlinked plugin directory: {candidate}",
            EXIT_CONFLICT,
            hint="Remove the symlink manually, then reinstall the plugin.",
        )
    resolved = candidate.resolve()
    if resolved.parent != resolved_root:
        raise PluginError(
            "unsafe_plugin_path",
            f"Plugin directory resolves outside {resolved_root}: {candidate}",
            EXIT_CONFLICT,
        )
    return resolved


def _is_executable_safe(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_mode & stat.S_IWOTH:
        return False
    return bool(st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))


def _version_key(value: str) -> tuple[tuple[int, ...], int] | None:
    """Parse ``1.16.5`` / ``v1.16.5-rc1`` into a comparable key (pre-release sorts lower)."""
    text = str(value or "").strip().lower()
    if text.startswith("v"):
        text = text[1:]
    text = text.split("+", 1)[0]
    release, _, prerelease = text.partition("-")
    try:
        numbers = tuple(int(part) for part in release.split("."))
    except ValueError:
        return None
    return numbers, 0 if prerelease else 1


def _version_is_newer(candidate: str, current: str) -> bool:
    cand = _version_key(candidate)
    cur = _version_key(current)
    if cand is None or cur is None:
        return False
    return cand > cur


def _validate_core_api(requirement: str) -> None:
    """Enforce the comma-separated comparison range declared by a plugin."""
    if not requirement:
        return
    host_text = _core_version()
    host = _version_key(host_text)
    if host is None:
        raise PluginError("incompatible_core_api", f"Cannot determine Corral Core version {host_text!r}.")

    def comparable(version: tuple[tuple[int, ...], int]) -> tuple[tuple[int, ...], int]:
        numbers, stable = version
        return numbers + (0,) * max(0, 4 - len(numbers)), stable

    for raw in requirement.split(","):
        term = raw.strip()
        match = re.fullmatch(r"(>=|<=|==|!=|>|<)\s*(v?\d+(?:\.\d+){0,3}(?:[-+][0-9A-Za-z.-]+)?)", term)
        if not match:
            raise PluginError("invalid_manifest", f"Invalid core_api requirement {requirement!r}.", EXIT_USAGE)
        required = _version_key(match.group(2))
        if required is None:
            raise PluginError("invalid_manifest", f"Invalid core_api requirement {requirement!r}.", EXIT_USAGE)
        left, right = comparable(host), comparable(required)
        satisfies = {
            ">=": left >= right,
            "<=": left <= right,
            "==": left == right,
            "!=": left != right,
            ">": left > right,
            "<": left < right,
        }[match.group(1)]
        if not satisfies:
            raise PluginError(
                "incompatible_core_api",
                f"Plugin requires Corral Core {requirement}; installed version is {host_text}.",
                EXIT_ERROR,
            )


def _minimum_version_issue(name: str, version: str | None, minimum: str) -> str | None:
    """Return why ``version`` cannot satisfy ``minimum``; ``None`` means satisfied."""
    if not minimum:
        return None
    need = _version_key(minimum)
    if need is None:
        return f"invalid minimum_version {minimum!r} for {name}"
    have = _version_key(version or "")
    if have is None:
        return f"cannot verify {name} version; requires >= {minimum}"
    if have < need:
        return f"{name} {version} is older than required {minimum}"
    return None


def _normalize_external_dependencies(raw: Any, *, strict: bool) -> list[dict[str, str]]:
    """Validate declared external dependencies; ``strict`` raises, lenient skips."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise PluginError("invalid_manifest", "external_dependencies must be a list.", EXIT_USAGE)
        return []
    supported = ", ".join(sorted(TRUSTED_EXTERNAL_DEPENDENCIES))
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            if strict:
                raise PluginError(
                    "invalid_manifest",
                    "Each external_dependencies entry must be an object with name and minimum_version.",
                    EXIT_USAGE,
                )
            continue
        unknown = sorted(set(item) - _EXTERNAL_DEPENDENCY_KEYS)
        if unknown:
            if strict:
                raise PluginError(
                    "invalid_manifest",
                    f"Unsupported external_dependencies field(s): {', '.join(unknown)}.",
                    EXIT_USAGE,
                )
            continue
        dep_name = item.get("name")
        if not isinstance(dep_name, str) or not _CMD_RE.match(dep_name):
            if strict:
                raise PluginError(
                    "invalid_manifest", f"Invalid external dependency name {dep_name!r}.", EXIT_USAGE
                )
            continue
        if dep_name not in TRUSTED_EXTERNAL_DEPENDENCIES:
            if strict:
                raise PluginError(
                    "untrusted_external_dependency",
                    f"External dependency {dep_name!r} is not trusted by Corral (supported: {supported}).",
                    EXIT_USAGE,
                    hint="Corral only verifies and repairs dependencies with a reviewed official source.",
                )
            continue
        minimum = item.get("minimum_version", "")
        if minimum is None:
            minimum = ""
        if not isinstance(minimum, str):
            if strict:
                raise PluginError(
                    "invalid_manifest",
                    f"minimum_version for {dep_name!r} must be a string.",
                    EXIT_USAGE,
                )
            continue
        minimum = minimum.strip()
        if minimum and not _VERSION_RE.match(minimum):
            if strict:
                raise PluginError(
                    "invalid_manifest",
                    f"Invalid minimum_version {minimum!r} for external dependency {dep_name!r}.",
                    EXIT_USAGE,
                )
            continue
        if dep_name in seen:
            if strict:
                raise PluginError(
                    "invalid_manifest", f"Duplicate external dependency {dep_name!r}.", EXIT_USAGE
                )
            continue
        seen.add(dep_name)
        out.append({"name": dep_name, "minimum_version": minimum})
    return out


def validate_manifest(data: Any, plugin_dir: Path, *, require_entrypoint: bool = True) -> dict[str, Any]:
    """Validate a ``plugin.json`` manifest and resolve safe paths."""
    if not isinstance(data, dict):
        raise PluginError("invalid_manifest", "plugin.json must be a JSON object.", EXIT_USAGE)
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PluginError(
            "invalid_manifest",
            f"Unsupported plugin schema_version {data.get('schema_version')!r}; expected {SCHEMA_VERSION}.",
            EXIT_USAGE,
        )
    name = data.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise PluginError("invalid_manifest", f"Invalid plugin name {name!r}.", EXIT_USAGE)
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise PluginError("invalid_manifest", "Plugin version must be a non-empty string.", EXIT_USAGE)
    core_api = data.get("core_api", "")
    if not isinstance(core_api, str):
        raise PluginError("invalid_manifest", "core_api must be a version range string.", EXIT_USAGE)
    _validate_core_api(core_api.strip())

    raw_cmds = data.get("commands")
    if not isinstance(raw_cmds, list) or not raw_cmds:
        raise PluginError("invalid_manifest", "Plugin commands must be a non-empty list.", EXIT_USAGE)
    commands: list[str] = []
    seen_cmds: set[str] = set()
    for cmd in raw_cmds:
        if not isinstance(cmd, str) or not _CMD_RE.match(cmd):
            raise PluginError("invalid_manifest", f"Invalid plugin command token {cmd!r}.", EXIT_USAGE)
        if cmd in RESERVED_COMMANDS:
            raise PluginError(
                "reserved_command",
                f"Plugin {name!r} cannot shadow reserved Core command {cmd!r}.",
                EXIT_CONFLICT,
            )
        if cmd not in seen_cmds:
            seen_cmds.add(cmd)
            commands.append(cmd)

    entrypoint_rel = data.get("entrypoint")
    entrypoint_path = _resolve_inside(plugin_dir, str(entrypoint_rel or ""), field_name="entrypoint")
    if require_entrypoint and not _is_executable_safe(entrypoint_path):
        raise PluginError(
            "invalid_entrypoint",
            f"Plugin {name!r} entrypoint missing, not executable, or world-writable: {entrypoint_path}",
            EXIT_ERROR,
        )

    describe_path: Path | None = None
    if data.get("describe_file"):
        describe_path = _resolve_inside(plugin_dir, str(data["describe_file"]), field_name="describe_file")

    skills_path: Path | None = None
    if data.get("skills_dir"):
        skills_path = _resolve_inside(plugin_dir, str(data["skills_dir"]), field_name="skills_dir")

    hide_prefixes = [
        p for p in (data.get("session_hide_prefixes") or []) if isinstance(p, str) and p
    ]
    remote_ns = [
        ns for ns in (data.get("remote_namespaces") or []) if isinstance(ns, str) and ns
    ]
    rpc_args = [
        str(a) for a in (data.get("rpc_args") or []) if isinstance(a, str) and a
    ]
    external_dependencies = _normalize_external_dependencies(
        data.get("external_dependencies"), strict=True
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "version": version.strip(),
        "description": str(data.get("description") or "").strip(),
        "core_api": core_api.strip(),
        "runtime": str(data.get("runtime") or "executable").strip(),
        "commands": commands,
        "entrypoint_rel": str(entrypoint_rel),
        "entrypoint": str(entrypoint_path),
        "rpc_args": rpc_args,
        "describe_file": str(describe_path) if describe_path is not None else None,
        "skills_dir": str(skills_path) if skills_path is not None else None,
        "session_hide_prefixes": hide_prefixes,
        "remote_namespaces": remote_ns,
        "external_dependencies": external_dependencies,
        "enabled": bool(data.get("enabled", True)),
        "plugin_dir": str(plugin_dir.resolve()),
        "source": data.get("source") if isinstance(data.get("source"), dict) else {},
    }


def _scan_installed_manifests(root: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """Validate installed manifests, isolating corrupt and duplicate entries.

    A directory whose name matches its manifest name is the layout the
    installer creates (``plugins/<name>/``) and wins over any other directory
    declaring the same name, so a dropped sibling can never take over an
    installed plugin's entrypoint, commands, or capabilities.
    """
    loaded: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    if not root.is_dir():
        return loaded, errors
    candidates: dict[str, list[tuple[bool, Path, dict[str, Any]]]] = {}
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest_path = entry / "plugin.json"
        if not manifest_path.is_file():
            continue
        try:
            raw = _read_json(manifest_path)
            validated = validate_manifest(raw, entry, require_entrypoint=False)
        except (OSError, ValueError, PluginError) as exc:
            errors.append({"dir": str(entry), "error": str(exc)})
            continue
        candidates.setdefault(validated["name"], []).append((entry.name == validated["name"], entry, validated))
    for name in sorted(candidates):
        group = candidates[name]
        chosen = next((spec for preferred, _, spec in group if preferred), group[0][2])
        loaded[name] = chosen
        for _, entry, spec in group:
            if spec is chosen:
                continue
            errors.append(
                {
                    "dir": str(entry),
                    "reason": "duplicate_name",
                    "error": f"Duplicate plugin name {name!r}; already provided by {chosen['plugin_dir']}.",
                }
            )
    return loaded, errors


def _previous_index(p_root: Path) -> dict[str, Any] | None:
    """Read the published index as ownership evidence before it is rewritten."""
    path = p_root / "index.json"
    if not path.is_file():
        return None
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        return None
    return data


def _previous_command_owners(previous: dict[str, Any] | None) -> dict[str, str]:
    raw = (previous or {}).get("commands")
    if not isinstance(raw, dict):
        return {}
    return {cmd: owner for cmd, owner in raw.items() if isinstance(cmd, str) and isinstance(owner, str)}


def _previous_plugin_names(previous: dict[str, Any] | None) -> set[str]:
    plugins = (previous or {}).get("plugins")
    if not isinstance(plugins, dict):
        return set()
    return {name for name in plugins if isinstance(name, str)}


def _previous_conflicts(previous: dict[str, Any] | None) -> dict[str, dict[str, str]]:
    """Return plugins the previous index isolated over a command conflict."""
    invalid = (previous or {}).get("invalid")
    out: dict[str, dict[str, str]] = {}
    if not isinstance(invalid, list):
        return out
    for entry in invalid:
        if not isinstance(entry, dict) or entry.get("reason") != "command_conflict":
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            out[name] = {
                "command": str(entry.get("command") or ""),
                "owner": str(entry.get("owner") or ""),
                "state": str(entry.get("state") or ""),
            }
    return out


def _compile_index(
    manifests: dict[str, dict[str, Any]],
    *,
    errors: list[dict[str, str]] | None = None,
    previous: dict[str, Any] | None = None,
    approve: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Compile manifests into the index without failing on conflicting claims.

    Every top-level command has exactly one owner; any other enabled claimant
    is isolated and reported under ``invalid``. The previous index decides
    which installed plugin already owned a contested command, and an isolated
    plugin stays isolated until ``approve`` names it through an explicit
    ``install``/``enable``. With no ownership evidence every claimant of the
    contested command is isolated so Core fails closed instead of letting a
    dropped directory take the command.
    """
    approved = set(approve)
    prior_owners = _previous_command_owners(previous)
    prior_conflicts = _previous_conflicts(previous)
    prior_plugins = _previous_plugin_names(previous)
    claimants: dict[str, list[str]] = {}
    isolated: dict[str, dict[str, str]] = {}
    for name in sorted(manifests):
        spec = manifests[name]
        if not spec.get("enabled", True):
            continue
        recorded = prior_conflicts.get(name)
        if recorded is not None and name not in approved:
            isolated[name] = dict(recorded)
            continue
        for cmd in spec["commands"]:
            claimants.setdefault(cmd, []).append(name)

    commands_map: dict[str, str] = {}
    for cmd in sorted(claimants):
        names = claimants[cmd]
        prior_owner = prior_owners.get(cmd)
        if prior_owner in names:
            owner = prior_owner
        elif len(names) == 1:
            candidate = names[0]
            if (
                prior_owner is not None
                and prior_owner != candidate
                and candidate not in prior_plugins
                and candidate not in approved
            ):
                # The command was published for another plugin that no longer
                # provides it. A directory that never appeared in the index
                # must not inherit it without an explicit install/enable.
                isolated.setdefault(
                    candidate, {"command": cmd, "owner": prior_owner, "state": "vacated"}
                )
                continue
            owner = candidate
        else:
            for name in names:
                isolated.setdefault(name, {"command": cmd, "owner": "", "state": "unresolved"})
            continue
        commands_map[cmd] = owner
        for name in names:
            if name != owner:
                isolated.setdefault(name, {"command": cmd, "owner": owner, "state": "conflict"})

    # A plugin isolated by a later claim (e.g. one of several commands it owns)
    # never keeps routing for its other commands either.
    for cmd, owner in list(commands_map.items()):
        if owner in isolated:
            del commands_map[cmd]

    hide_prefixes: list[str] = []
    hide_seen: set[str] = set()
    remote_namespaces: dict[str, str] = {}
    plugins_entries: dict[str, dict[str, Any]] = {}

    for name in sorted(manifests):
        spec = manifests[name]
        enabled = bool(spec.get("enabled", True))
        if enabled and name not in isolated:
            for prefix in spec.get("session_hide_prefixes") or []:
                if prefix not in hide_seen:
                    hide_seen.add(prefix)
                    hide_prefixes.append(prefix)
            for ns in spec.get("remote_namespaces") or []:
                remote_namespaces[ns] = name

        plugins_entries[name] = {
            "version": spec["version"],
            "description": spec["description"],
            "core_api": spec["core_api"],
            "runtime": spec["runtime"],
            "commands": list(spec["commands"]),
            "entrypoint": spec["entrypoint"],
            "rpc_args": list(spec["rpc_args"]),
            "describe_file": spec["describe_file"],
            "skills_dir": spec["skills_dir"],
            "session_hide_prefixes": list(spec["session_hide_prefixes"]),
            "remote_namespaces": list(spec["remote_namespaces"]),
            "external_dependencies": [dict(dep) for dep in spec.get("external_dependencies") or []],
            "plugin_dir": spec["plugin_dir"],
            "enabled": enabled,
            "source": spec.get("source") or {},
        }

    invalid: list[dict[str, str]] = [{str(k): str(v) for k, v in err.items()} for err in errors or []]
    for name in sorted(isolated):
        conflict = isolated[name]
        cmd = conflict.get("command") or ""
        owner = conflict.get("owner") or ""
        state = conflict.get("state") or "conflict"
        enable_cmd = f"{corral_bin()} plugin enable {name}"
        if not cmd:
            error = (
                "A previous index publication isolated this plugin over a command conflict; "
                f"run '{enable_cmd}' to approve its claims."
            )
        elif state == "unresolved":
            error = (
                f"Command {cmd!r} has conflicting claimants and no recorded owner; "
                f"run '{enable_cmd}' to approve this plugin's claims."
            )
        elif state == "vacated":
            error = (
                f"Command {cmd!r} was published for plugin {owner!r}, which no longer provides it; "
                f"this plugin stays isolated until its claims are approved with '{enable_cmd}' or a reinstall."
            )
        else:
            error = (
                f"Command {cmd!r} is also claimed by enabled plugin {owner!r}; "
                "this plugin stays isolated until the conflict is resolved."
            )
        invalid.append(
            {
                "dir": manifests[name]["plugin_dir"],
                "name": name,
                "reason": "command_conflict",
                "command": cmd,
                "owner": owner,
                "state": state,
                "error": error,
            }
        )

    index: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "commands": commands_map,
        "session_hide_prefixes": hide_prefixes,
        "remote_namespaces": remote_namespaces,
        "plugins": plugins_entries,
    }
    if invalid:
        index["invalid"] = invalid
    return index


def rebuild_index(
    root: Path | str | None = None,
    *,
    approve: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Scan installed manifests, isolate conflicting claims, and write ``index.json``.

    A corrupt, duplicate, or command-conflicting sibling is isolated instead of
    aborting an unrelated lifecycle operation: valid plugins are still
    published while the offending directories are recorded under ``invalid`` so
    ``plugin list``, the remote snapshot and ``plugin doctor`` report them as
    unhealthy. ``approve`` names a plugin whose claims an explicit
    ``install``/``enable`` has just authorized.
    """
    p_root = plugins_dir(root)
    previous = _previous_index(p_root)
    manifests, errors = _scan_installed_manifests(p_root)
    index = _compile_index(manifests, errors=errors, previous=previous, approve=approve)
    if manifests or index.get("invalid") or (p_root / "index.json").exists():
        _atomic_write_json(p_root / "index.json", index, mode=0o600)
    return index


def _isolated_plugin_names(index: dict[str, Any]) -> set[str]:
    """Names the published index isolated over a command conflict."""
    out: set[str] = set()
    for entry in index.get("invalid") or []:
        if not isinstance(entry, dict) or entry.get("reason") != "command_conflict":
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            out.add(name)
    return out


def _empty_index() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": "",
        "commands": {},
        "session_hide_prefixes": [],
        "remote_namespaces": {},
        "plugins": {},
    }


def load_index(root: Path | str | None = None) -> dict[str, Any]:
    """Fast-path read of ``plugins/index.json`` with fail-safe manifest rebuild."""
    p_root = plugins_dir(root)
    index_path = p_root / "index.json"
    if index_path.is_file():
        try:
            data = _read_json(index_path)
            if (
                isinstance(data, dict)
                and data.get("schema_version") == SCHEMA_VERSION
                and isinstance(data.get("commands"), dict)
                and isinstance(data.get("plugins"), dict)
            ):
                return data
        except (OSError, ValueError):
            pass

    if not p_root.is_dir():
        return _empty_index()
    has_plugins = any(
        entry.is_dir() and not entry.name.startswith(".") and (entry / "plugin.json").is_file()
        for entry in p_root.iterdir()
    )
    if not has_plugins:
        return _empty_index()
    try:
        from corral import observe

        observe.event("plugin_index_fallback", path=str(index_path))
    except Exception:
        pass
    manifests, errors = _scan_installed_manifests(p_root)
    try:
        return _compile_index(manifests, errors=errors)
    except PluginError:
        return _empty_index()


def resolve_command(cmd: str, *, root: Path | str | None = None) -> dict[str, Any] | None:
    """Resolve an enabled installed plugin descriptor for top-level command ``cmd``.

    A stale bundled official plugin is upgraded in place before it runs, so a
    host upgraded with an older plugin install never keeps executing the old
    bundled contract. Failures leave the previous install untouched.
    """
    if not cmd or cmd in RESERVED_COMMANDS:
        return None
    index = load_index(root)
    plugin_name = index.get("commands", {}).get(cmd)
    if not isinstance(plugin_name, str) or not plugin_name:
        return None
    entry = index.get("plugins", {}).get(plugin_name)
    if not isinstance(entry, dict) or not entry.get("enabled", True):
        return None
    upgraded = _auto_upgrade_official_plugin(plugin_name, entry, root=root)
    if upgraded is not None and upgraded.get("removed"):
        return None
    if upgraded is not None and isinstance(upgraded.get("entry"), dict):
        entry = upgraded["entry"]
    if not entry.get("enabled", True):
        return None
    result = dict(entry)
    result["name"] = plugin_name
    return result


def resolve_disabled_command(cmd: str, *, root: Path | str | None = None) -> dict[str, Any] | None:
    """Resolve an installed-but-disabled plugin claiming top-level command ``cmd``."""
    if not cmd or cmd in RESERVED_COMMANDS:
        return None
    index = load_index(root)
    for plugin_name, entry in sorted((index.get("plugins") or {}).items()):
        if not isinstance(entry, dict) or entry.get("enabled", True):
            continue
        if cmd in (entry.get("commands") or []):
            result = dict(entry)
            result["name"] = plugin_name
            return result
    return None


def resolve_conflicting_command(cmd: str, *, root: Path | str | None = None) -> dict[str, Any] | None:
    """Resolve a command only an isolated (conflict) plugin claims.

    Gives dispatch a precise ``plugin_conflict`` error instead of reporting an
    installed-but-isolated plugin command as unknown.
    """
    if not cmd or cmd in RESERVED_COMMANDS:
        return None
    index = load_index(root)
    plugins_map = index.get("plugins") if isinstance(index.get("plugins"), dict) else {}
    conflicts: dict[str, dict[str, Any]] = {}
    for entry in index.get("invalid") or []:
        if not isinstance(entry, dict) or entry.get("reason") != "command_conflict":
            continue
        plugin_dir = str(entry.get("dir") or "")
        name = str(entry.get("name") or "") or Path(plugin_dir).name
        if name:
            conflicts[name] = entry
    for name in sorted(conflicts):
        entry = conflicts[name]
        spec = plugins_map.get(name) if isinstance(plugins_map.get(name), dict) else {}
        claims = list(spec.get("commands") or [])
        if cmd != entry.get("command") and cmd not in claims:
            continue
        return {
            "name": name,
            "command": cmd,
            "owner": str(entry.get("owner") or ""),
            "dir": str(entry.get("dir") or ""),
            "issue": str(entry.get("error") or ""),
        }
    return None


def resolve_path_plugin(cmd: str) -> str | None:
    """Resolve a standalone ``corral-<cmd>`` binary on ``PATH`` (e.g. external tools)."""
    if not cmd or cmd in RESERVED_COMMANDS or not _CMD_RE.match(cmd):
        return None
    return shutil.which(f"corral-{cmd}")


def official_hint_for_command(cmd: str) -> str | None:
    """Return official plugin name if ``cmd`` is a known uninstalled plugin command."""
    for name, info in OFFICIAL_PLUGINS.items():
        if cmd == name or cmd in info["commands"]:
            return name
    return None


def remote_capabilities(root: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Return ``hello.capabilities.plugins`` summary for enabled remote-aware plugins."""
    try:
        index = load_index(root)
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    isolated = _isolated_plugin_names(index)
    for name, entry in sorted((index.get("plugins") or {}).items()):
        if not isinstance(entry, dict) or not entry.get("enabled", True) or name in isolated:
            continue
        namespaces = [ns for ns in (entry.get("remote_namespaces") or []) if isinstance(ns, str) and ns]
        if namespaces:
            out[name] = {
                "version": str(entry.get("version") or ""),
                "namespaces": namespaces,
            }
    return out


def _format_describe_entry(spec: dict[str, Any], *, full: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": spec["name"],
        "help": spec.get("help", ""),
        "risk": spec.get("risk", "read"),
        "args": [],
    }
    for arg in spec.get("args", []) or []:
        if not isinstance(arg, dict):
            continue
        arg_entry: dict[str, Any] = {"flags": arg.get("flags", [])}
        kwargs = arg.get("kwargs") if isinstance(arg.get("kwargs"), dict) else {}
        for key in ("help", "default", "choices", "required", "nargs"):
            if key in kwargs:
                arg_entry[key] = kwargs[key]
        if "type" in arg_entry:
            pass
        elif "type" in arg:
            arg_entry["type"] = arg["type"]
        elif isinstance(kwargs.get("type"), type):
            arg_entry["type"] = kwargs["type"].__name__
        elif isinstance(kwargs.get("type"), str):
            arg_entry["type"] = kwargs["type"]
        entry["args"].append(arg_entry)
    if spec.get("examples") and full:
        entry["examples"] = list(spec["examples"])
    if full:
        entry["fields"] = spec.get("fields", {})
    return entry


def _read_plugin_commands(entry: dict[str, Any]) -> list[dict[str, Any]]:
    desc_file = entry.get("describe_file")
    if isinstance(desc_file, str) and desc_file and Path(desc_file).is_file():
        try:
            raw = _read_json(Path(desc_file))
            if isinstance(raw, dict) and isinstance(raw.get("commands"), list):
                return [c for c in raw["commands"] if isinstance(c, dict) and c.get("name")]
            if isinstance(raw, list):
                return [c for c in raw if isinstance(c, dict) and c.get("name")]
        except (OSError, ValueError):
            pass
    return []


def describe_plugin_commands(target: str, *, root: Path | str | None = None) -> tuple[str, Any] | None:
    """Inspect installed plugin ``describe.json`` for ``corral describe <target>``.

    Returns ``("group", list_of_entries)`` when ``target`` matches a plugin name or
    top-level command alias (e.g. ``workflow`` / ``wf``), or ``("command", entry)``
    when it matches an exact leaf command (e.g. ``workflow run``).
    """
    index = load_index(root)
    plugins_map = index.get("plugins") or {}
    isolated = _isolated_plugin_names(index)

    # 1. Exact plugin name or top-level command alias -> list plugin subcommands
    matched_plugin_name: str | None = None
    if target in plugins_map and plugins_map[target].get("enabled", True) and target not in isolated:
        matched_plugin_name = target
    elif target in (index.get("commands") or {}):
        matched_plugin_name = index["commands"][target]
    if matched_plugin_name and matched_plugin_name in plugins_map:
        entry = plugins_map[matched_plugin_name]
        if entry.get("enabled", True) and matched_plugin_name not in isolated:
            cmds = _read_plugin_commands(entry)
            return ("group", [_format_describe_entry(spec, full=False) for spec in cmds])

    # 2. Exact leaf command across enabled plugins (also map alias prefix e.g. "wf run" -> "workflow run")
    parts = target.split(None, 1)
    alias_owner = (index.get("commands") or {}).get(parts[0]) if parts else None
    for pname, entry in sorted(plugins_map.items()):
        if not isinstance(entry, dict) or not entry.get("enabled", True) or pname in isolated:
            continue
        cmds = _read_plugin_commands(entry)
        for spec in cmds:
            if spec["name"] == target:
                return ("command", _format_describe_entry(spec, full=True))
            if alias_owner == pname and len(parts) == 2:
                spec_parts = spec["name"].split(None, 1)
                if len(spec_parts) == 2 and spec_parts[1] == parts[1]:
                    return ("command", _format_describe_entry(spec, full=True))
    return None


def build_plugin_env(plugin: dict[str, Any], *, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build deterministic environment variables injected into a plugin subprocess."""
    env = dict(base_env if base_env is not None else os.environ)
    cfg = config_home()
    st_dir = state_dir()
    cache = os.environ.get("CORRAL_CACHE_DIR", "").strip()
    if not cache:
        try:
            from corral.legacy_names import cache_dir

            cache = str(cache_dir())
        except Exception:
            cache = str(Path.home() / ".cache" / "corral")
    env["CORRAL_BIN"] = corral_bin()
    env["CORRAL_CORE_VERSION"] = _core_version()
    env["CORRAL_PLUGIN_NAME"] = str(plugin.get("name") or "")
    env["CORRAL_PLUGIN_DIR"] = str(plugin.get("plugin_dir") or "")
    env["CORRAL_CONFIG_DIR"] = str(cfg)
    env["CORRAL_STATE_DIR"] = str(st_dir)
    env["CORRAL_CACHE_DIR"] = cache
    env["CORRAL_ACTIVE_RUNTIMES"] = ACTIVE_RUNTIMES_CSV
    env["CORRAL_REMOTE_SOCKET"] = str(st_dir / "remote-events.sock")
    return env


def _dependency_helper() -> Any | None:
    """Import the optional dependency runtime lazily.

    The module is developed independently and may be absent from a given
    build; callers must treat ``None`` as "dependency checks unavailable"
    instead of failing plugin management outright.
    """
    try:
        from corral import external_dependencies
    except Exception:
        return None
    return external_dependencies


_DEPENDENCY_CHECK_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _reset_dependency_cache(name: str | None = None) -> None:
    """Drop memoized probe results (used after repairs and by tests)."""
    if name is None:
        _DEPENDENCY_CHECK_CACHE.clear()
        return
    for key in [k for k in _DEPENDENCY_CHECK_CACHE if f"|{name}|" in k]:
        _DEPENDENCY_CHECK_CACHE.pop(key, None)


def _short_issue(text: Any, *, limit: int = 240) -> str:
    collapsed = " ".join(str(text or "").split()) or "external dependency is unavailable"
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 3] + "..."


def _declared_dependencies(plugin: dict[str, Any]) -> list[dict[str, str]]:
    """Return trusted dependency declarations for ``plugin``.

    Older ``index.json`` files predate the field, so fall back to the installed
    ``plugin.json`` once per execution/listing instead of requiring an index
    rebuild before an upgraded host can repair its dependencies.
    """
    if not isinstance(plugin, dict):
        return []
    raw = plugin.get("external_dependencies")
    if isinstance(raw, list):
        return _normalize_external_dependencies(raw, strict=False)
    plugin_dir = plugin.get("plugin_dir")
    if not isinstance(plugin_dir, str) or not plugin_dir:
        return []
    try:
        manifest = _read_json(Path(plugin_dir) / "plugin.json")
    except (OSError, ValueError):
        return []
    if not isinstance(manifest, dict):
        return []
    return _normalize_external_dependencies(manifest.get("external_dependencies"), strict=False)


def _dependency_result(
    dep: dict[str, str],
    *,
    ok: bool = False,
    path: str | None = None,
    version: str | None = None,
    issue: Any = None,
    repaired: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "name": dep["name"],
        "ok": bool(ok),
        "path": path,
        "version": version,
        "issue": None if ok else _short_issue(issue),
        "repaired": bool(repaired),
    }
    if dep.get("minimum_version"):
        result["minimum_version"] = dep["minimum_version"]
    return result


def _normalize_dependency_result(dep: dict[str, str], raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _dependency_result(dep, issue="dependency runtime returned a non-object result")
    ok = bool(raw.get("ok"))
    path = raw.get("path") if isinstance(raw.get("path"), str) and raw.get("path") else None
    version = raw.get("version") if isinstance(raw.get("version"), str) else None
    issue = raw.get("issue") if isinstance(raw.get("issue"), str) and raw.get("issue", "").strip() else None
    repaired = bool(raw.get("repaired"))
    if ok and not path:
        ok = False
        issue = issue or f"{dep['name']} resolution returned no executable path"
    if ok:
        version_issue = _minimum_version_issue(dep["name"], version, dep.get("minimum_version") or "")
        if version_issue:
            ok = False
            issue = version_issue
    return _dependency_result(
        dep, ok=ok, path=path, version=version, issue=issue, repaired=repaired
    )


def _dependency_probe(dep: dict[str, str], *, action: str) -> dict[str, Any]:
    """Run one read-only check or one repair attempt for a trusted dependency."""
    name = dep["name"]
    minimum = dep.get("minimum_version") or ""
    cache_key = f"{action}|{name}|{minimum}"
    now = time.monotonic()
    if action == "check":
        cached = _DEPENDENCY_CHECK_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _DEPENDENCY_CHECK_TTL_SECONDS:
            return dict(cached[1])
    helper = _dependency_helper()
    if helper is None:
        result = _dependency_result(
            dep, issue="external dependency runtime is unavailable in this Corral build"
        )
    else:
        func = getattr(helper, "ensure_dependency" if action == "ensure" else "check_dependency", None)
        if not callable(func):
            result = _dependency_result(
                dep, issue=f"external dependency runtime lacks {action}_dependency()"
            )
        else:
            try:
                raw = func(name, minimum_version=minimum or None)
            except Exception as exc:  # noqa: BLE001 - a broken helper must not break Core
                result = _dependency_result(dep, issue=exc)
            else:
                result = _normalize_dependency_result(dep, raw)
    if action == "check":
        _DEPENDENCY_CHECK_CACHE[cache_key] = (now, dict(result))
    else:
        _reset_dependency_cache(name)
    return result


def plugin_dependency_status(plugin: dict[str, Any], *, repair: bool = False) -> list[dict[str, Any]]:
    """Check (default, read-only) or repair a plugin's declared external dependencies."""
    deps = _declared_dependencies(plugin)
    if not deps:
        return []
    return [_dependency_probe(dep, action="ensure" if repair else "check") for dep in deps]


def check_plugin_dependencies(plugin: dict[str, Any]) -> list[dict[str, Any]]:
    """Pure read-only dependency probe used by ``plugin list`` / ``plugin doctor``."""
    return plugin_dependency_status(plugin, repair=False)


def ensure_plugin_dependencies(plugin: dict[str, Any]) -> list[dict[str, Any]]:
    """Best-effort automatic repair used by install/upgrade, exec and ``doctor --fix``."""
    return plugin_dependency_status(plugin, repair=True)


def _dependency_issue_summary(results: list[dict[str, Any]]) -> str | None:
    issues: list[str] = []
    for result in results:
        if result.get("ok"):
            continue
        issue = str(result.get("issue") or f"{result.get('name')} is unavailable")
        if issue not in issues:
            issues.append(issue)
    return "; ".join(issues) or None


def dependency_exec_env(plugin: dict[str, Any], argv: list[str]) -> dict[str, str | None]:
    """Resolve declared dependencies right before execution.

    ``None`` values remove an inherited variable so a stale parent value can
    never mask the freshly verified executable. ``--help``/``-h`` stay offline.
    """
    deps = _declared_dependencies(plugin)
    if not deps or any(str(tok) in _DEPENDENCY_HELP_TOKENS for tok in argv):
        return {}
    overrides: dict[str, str | None] = {}
    for dep in deps:
        var = "CORRAL_DEPENDENCY_" + dep["name"].upper().replace("-", "_")
        result = _dependency_probe(dep, action="ensure")
        if result.get("ok") and result.get("path"):
            overrides[var] = str(result["path"])
            overrides[var + "_ERROR"] = None
        else:
            overrides[var] = None
            overrides[var + "_ERROR"] = _short_issue(result.get("issue"))
    return overrides


def verify_plugin_entrypoint(plugin: dict[str, Any]) -> Path:
    """Return an entrypoint path after shared containment and executable checks."""
    entrypoint = Path(str(plugin.get("entrypoint") or ""))
    plugin_dir = str(plugin.get("plugin_dir") or "")
    if plugin_dir:
        try:
            entrypoint.resolve().relative_to(Path(plugin_dir).resolve())
        except ValueError as exc:
            raise PluginError(
                "invalid_entrypoint",
                f"Plugin entrypoint escapes its plugin directory: {entrypoint}",
                EXIT_ERROR,
            ) from exc
    if not _is_executable_safe(entrypoint):
        raise PluginError(
            "invalid_entrypoint",
            f"Plugin entrypoint is missing or not executable: {entrypoint}",
            EXIT_ERROR,
            hint=f"Run '{corral_bin()} plugin doctor --fix'",
            next_commands=[f"{corral_bin()} plugin doctor --fix"],
        )
    return entrypoint


def exec_plugin(plugin: dict[str, Any], argv: list[str]) -> int:
    """Execute an installed plugin entrypoint with injected Corral context."""
    entrypoint = verify_plugin_entrypoint(plugin)
    env = build_plugin_env(plugin)
    try:
        dependency_env = dependency_exec_env(plugin, argv)
    except Exception:  # noqa: BLE001 - dependency recovery must never block the plugin
        dependency_env = {}
    for key, value in dependency_env.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    cmd = [str(entrypoint), *argv]
    if os.name != "nt" and os.environ.get("CORRAL_PLUGIN_NO_EXEC") != "1":
        try:
            os.execve(str(entrypoint), cmd, env)
        except OSError as exc:
            raise PluginError(
                "exec_failed",
                f"Failed to execute plugin {plugin.get('name')}: {exc}",
                EXIT_ERROR,
            ) from exc
    try:
        return subprocess.call(cmd, env=env)
    except OSError as exc:
        raise PluginError("exec_failed", f"Failed to execute plugin {plugin.get('name')}: {exc}", EXIT_ERROR) from exc


def exec_path_plugin(executable: str, argv: list[str]) -> int:
    """Execute a ``corral-<cmd>`` binary found on ``PATH``."""
    plugin = {"name": Path(executable).name.removeprefix("corral-"), "plugin_dir": ""}
    env = build_plugin_env(plugin)
    cmd = [executable, *argv]
    if os.name != "nt" and os.environ.get("CORRAL_PLUGIN_NO_EXEC") != "1":
        os.execve(executable, cmd, env)
    return subprocess.call(cmd, env=env)


def _find_official_source(name: str) -> Path | None:
    info = OFFICIAL_PLUGINS.get(name)
    if not info:
        return None
    override = os.environ.get("CORRAL_PLUGIN_SOURCE_DIR", "").strip()
    if override:
        cand = Path(override).expanduser() / name
        if (cand / "plugin.json").is_file():
            return cand.resolve()
    try:
        import corral

        pkg_file = Path(corral.__file__ or "").resolve()
        # Wheels install sources next to the package. Editable checkouts keep
        # them one level above the src/ directory.
        package_root = pkg_file.parent.parent
        roots = [package_root]
        if package_root.name == "src" and (package_root.parent / "pyproject.toml").is_file():
            roots.append(package_root.parent)
        for root in roots:
            cand = root / info["repo_subdir"]
            if (cand / "plugin.json").is_file():
                return cand.resolve()
    except Exception:
        pass
    return None


#: One automatic upgrade attempt per process/version pair: a failed upgrade is
#: retried on the next Corral invocation, never in a loop inside one process.
_AUTO_UPGRADE_ATTEMPTED: dict[str, float] = {}
_AUTO_UPGRADE_THREAD_LOCK = threading.Lock()


@contextmanager
def _official_upgrade_lock(root: Path, name: str):
    """Serialize automatic replacement of one official plugin across processes."""
    import fcntl

    if not _AUTO_UPGRADE_THREAD_LOCK.acquire(timeout=10):
        yield False
        return
    fd: int | None = None
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(root / f".upgrade-{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        if fd is not None:
            os.close(fd)
        _AUTO_UPGRADE_THREAD_LOCK.release()


def _bundled_official_version(name: str) -> tuple[str | None, Path | None]:
    src = _find_official_source(name)
    if src is None:
        return None, None
    try:
        raw = _read_json(src / "plugin.json")
    except (OSError, ValueError):
        return None, src
    if not isinstance(raw, dict):
        return None, src
    version = str(raw.get("version") or "").strip()
    return (version or None), src


def _official_install_source(entry: dict[str, Any], name: str) -> dict[str, Any] | None:
    """Return the recorded source only for a genuinely official, non-editable install."""
    if name not in OFFICIAL_PLUGINS:
        return None
    source = entry.get("source")
    if not isinstance(source, dict) or source.get("official_name") != name:
        return None
    if source.get("type") == "editable":
        return None
    return source


def _auto_upgrade_official_plugin(
    name: str,
    entry: dict[str, Any],
    *,
    root: Path | str | None = None,
    sync_skills: bool = False,
) -> dict[str, Any] | None:
    """Upgrade a stale bundled official plugin in place, preserving enabled state.

    Returns ``{"entry": ..., "error": ...}`` when an upgrade was attempted and
    ``None`` when nothing needed to happen (third-party, editable, disabled,
    current, newer-than-bundled or recently attempted).
    """
    if os.environ.get("CORRAL_PLUGIN_AUTO_UPGRADE") == "0":
        return None
    source = _official_install_source(entry, name)
    if source is None or not entry.get("enabled", True):
        return None
    installed_version = str(entry.get("version") or "").strip()
    bundled_version, _src = _bundled_official_version(name)
    if not bundled_version or not _version_is_newer(bundled_version, installed_version):
        return None
    p_root = plugins_dir(root)
    attempt_key = f"{p_root}|{name}|{installed_version}->{bundled_version}"
    now = time.monotonic()
    if now - _AUTO_UPGRADE_ATTEMPTED.get(attempt_key, float("-inf")) < 60:
        return None
    _AUTO_UPGRADE_ATTEMPTED[attempt_key] = now
    try:
        with _official_upgrade_lock(p_root, name) as acquired:
            if not acquired:
                return {"entry": None, "error": f"another process is upgrading {name!r}"}
            latest = load_index(p_root).get("plugins", {}).get(name)
            if not isinstance(latest, dict):
                return {"entry": None, "removed": True, "error": None}
            if not latest.get("enabled", True) or _official_install_source(latest, name) is None:
                return {"entry": latest, "error": None}
            if not _version_is_newer(bundled_version, str(latest.get("version") or "")):
                return {"entry": latest, "error": None}
            install_plugin(
                name,
                python_exe=source.get("python") if isinstance(source.get("python"), str) else None,
                sync_skills=sync_skills,
                ensure_dependencies=False,
                root=p_root,
            )
    except Exception as exc:  # noqa: BLE001 - a failed upgrade must never break Core
        try:
            from corral import observe

            observe.event("plugin_auto_upgrade_failed", plugin=name, error=str(exc)[:200])
        except Exception:
            pass
        return {"entry": None, "error": str(exc) or exc.__class__.__name__}
    fresh = load_index(p_root).get("plugins", {}).get(name)
    if not isinstance(fresh, dict):
        return {"entry": None, "error": f"upgrade of {name!r} did not publish a valid index entry"}
    return {"entry": fresh, "error": None}


def use_bundled_a2a(command: str, *, root: Path | str | None = None) -> bool:
    if command not in OFFICIAL_PLUGINS["a2a"]["commands"]:
        return False
    index = load_index(root)
    return (
        "a2a" not in index.get("plugins", {})
        and command not in index.get("commands", {})
        and _find_official_source("a2a") is not None
    )


def _discover_console_script(src_dir: Path) -> str | None:
    pyproject = src_dir / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        try:
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib

        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        scripts = ((data.get("project") or {}).get("scripts")) or {}
        for _, target in scripts.items():
            if isinstance(target, str) and ":" in target:
                return target
    except Exception:
        pass
    return None


def _write_editable_launcher(
    bin_path: Path,
    *,
    python_exe: str,
    src_root: Path,
    entry_target: str,
) -> None:
    mod_name, _, func_name = entry_target.partition(":")
    script = (
        f"#!{python_exe}\n"
        "from __future__ import annotations\n"
        "import os, sys\n"
        f"source = {str(src_root)!r}\n"
        "sys.path.insert(0, source)\n"
        "previous = os.environ.get('PYTHONPATH')\n"
        "os.environ['PYTHONPATH'] = source + (os.pathsep + previous if previous else '')\n"
        f"from {mod_name} import {func_name}\n"
        "if __name__ == '__main__':\n"
        f"    raise SystemExit({func_name}())\n"
    )
    _atomic_write_text(bin_path, script, mode=0o755)


def _remove_plugin_venv(plugin_dir: Path, root: Path, *, name: str) -> None:
    link = plugin_dir / ".venv"
    if not link.is_symlink():
        return
    target = link.resolve()
    if target.parent == (root / ".venvs").resolve() and target.name.startswith(f"{name}-"):
        shutil.rmtree(target, ignore_errors=True)


def _write_venv_launcher(bin_path: Path, *, venv_bin: Path, target_name: str, entry_target: str | None) -> None:
    venv_cli = venv_bin / target_name
    venv_py = venv_bin / "python"
    if venv_cli.is_file():
        script = (
            f"#!{venv_py}\n"
            "from __future__ import annotations\n"
            "import os, sys\n"
            f"os.execv({str(venv_cli)!r}, [{str(venv_cli)!r}, *sys.argv[1:]])\n"
        )
        _atomic_write_text(bin_path, script, mode=0o755)
        return
    if entry_target:
        mod_name, _, func_name = entry_target.partition(":")
        script = (
            f"#!{venv_py}\n"
            "from __future__ import annotations\n"
            "import sys\n"
            f"from {mod_name} import {func_name}\n"
            "if __name__ == '__main__':\n"
            f"    raise SystemExit({func_name}())\n"
        )
        _atomic_write_text(bin_path, script, mode=0o755)
        return
    raise PluginError("install_failed", f"Installed venv has no entrypoint {venv_cli}", EXIT_ERROR)


def _provision_isolated_venv(
    venv_dir: Path,
    src_dir: Path,
    *,
    python_exe: str,
    editable: bool = False,
) -> None:
    uv = shutil.which("uv")
    find_links = os.environ.get("CORRAL_PLUGIN_FIND_LINKS", "").strip()
    offline = os.environ.get("CORRAL_PLUGIN_OFFLINE") == "1"
    no_build_iso = os.environ.get("CORRAL_PLUGIN_NO_BUILD_ISOLATION") == "1"
    if uv:
        r_venv = subprocess.run([uv, "venv", "--python", python_exe, str(venv_dir)], capture_output=True, text=True)
        if r_venv.returncode == 0:
            pip_cmd = [uv, "pip", "install", "--python", str(venv_dir / "bin" / "python")]
            if find_links:
                pip_cmd.extend(["--find-links", find_links])
            if offline:
                pip_cmd.append("--offline")
            if no_build_iso:
                pip_cmd.append("--no-build-isolation")
            if editable:
                pip_cmd.extend(["-e", str(src_dir)])
            else:
                pip_cmd.append(str(src_dir))
            r_pip = subprocess.run(pip_cmd, capture_output=True, text=True)
            if r_pip.returncode == 0:
                return
            shutil.rmtree(venv_dir, ignore_errors=True)

    r_std = subprocess.run([python_exe, "-m", "venv", str(venv_dir)], capture_output=True, text=True)
    if r_std.returncode != 0:
        raise PluginError("venv_failed", f"Failed to create plugin venv: {r_std.stderr or r_std.stdout}", EXIT_ERROR)
    venv_py = str(venv_dir / "bin" / "python")
    pip_cmd = [venv_py, "-m", "pip", "install"]
    if find_links:
        pip_cmd.extend(["--find-links", find_links])
    if offline:
        pip_cmd.append("--no-index")
    if no_build_iso:
        pip_cmd.append("--no-build-isolation")
    if editable:
        pip_cmd.extend(["-e", str(src_dir)])
    else:
        pip_cmd.append(str(src_dir))
    r_pip = subprocess.run(pip_cmd, capture_output=True, text=True)
    if r_pip.returncode != 0:
        raise PluginError(
            "install_failed",
            f"Failed to install plugin dependencies: {(r_pip.stderr or r_pip.stdout).strip()}",
            EXIT_ERROR,
        )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _make_copied_dirs_writable(root: Path) -> None:
    for directory, _, _ in os.walk(root):
        path = Path(directory)
        path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)


def _copy_if_exists(src: Path, dst: Path) -> None:
    if src.is_file():
        _atomic_write_text(dst, src.read_text(encoding="utf-8"), mode=0o600)
    elif src.is_dir():
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        _make_copied_dirs_writable(dst)


def install_plugin(
    spec: str,
    *,
    editable: bool = False,
    dry_run: bool = False,
    python_exe: str | None = None,
    sync_skills: bool = True,
    ensure_dependencies: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Install a plugin from an official name or local directory into ``plugins/``.

    ``ensure_dependencies`` attempts automatic external-dependency repair after
    activation. A failed repair keeps the installed plugin (and its retryable
    issue) instead of rolling back or blocking Core; ``dry_run`` never probes
    or repairs anything.
    """
    p_root = plugins_dir(root)
    raw_spec = str(spec or "").strip()
    if not raw_spec:
        raise PluginError("usage_error", "Provide a plugin name or local directory path.", EXIT_USAGE)

    src_dir: Path | None = None
    is_official = raw_spec in OFFICIAL_PLUGINS
    cand = Path(raw_spec).expanduser()
    if is_official:
        src_dir = _find_official_source(raw_spec)
        if src_dir is None:
            info = OFFICIAL_PLUGINS[raw_spec]
            raise PluginError(
                "plugin_source_unavailable",
                f"Official plugin {raw_spec!r} source is not bundled in this environment.",
                EXIT_NOT_FOUND,
                hint=(
                    f"Pass a local checkout path ({info['repo_subdir']}) or set "
                    "CORRAL_PLUGIN_SOURCE_DIR to the plugins directory."
                ),
            )
    elif cand.is_dir():
        src_dir = cand.resolve()
    else:
        raise PluginError("not_found", f"Unknown plugin or missing directory: {raw_spec}", EXIT_NOT_FOUND)

    manifest_path = src_dir / "plugin.json"
    if not manifest_path.is_file():
        raise PluginError("invalid_manifest", f"Missing plugin.json in {src_dir}", EXIT_USAGE)
    raw_manifest = _read_json(manifest_path)
    validated = validate_manifest(raw_manifest, src_dir, require_entrypoint=False)
    name = validated["name"]
    if is_official and name != raw_spec:
        raise PluginError("invalid_manifest", f"Expected official plugin {raw_spec!r}, found {name!r}.", EXIT_USAGE)

    # Check command conflicts against other currently enabled plugins before staging.
    current_index = load_index(p_root)
    for cmd in validated["commands"]:
        owner = current_index.get("commands", {}).get(cmd)
        if owner is not None and owner != name:
            raise PluginError(
                "command_conflict",
                f"Command {cmd!r} is already claimed by installed plugin {owner!r}.",
                EXIT_CONFLICT,
            )

    dest_dir = p_root / name
    if dry_run:
        dry_skill_sync: dict[str, Any] | None = None
        if sync_skills and validated["skills_dir"]:
            dry_skill_sync = sync_plugin_skills(name, validated["skills_dir"], dry_run=True)
        out_dry: dict[str, Any] = {
            "action": "install",
            "dry_run": True,
            "name": name,
            "version": validated["version"],
            "mode": "editable" if editable else validated["runtime"],
            "source": str(src_dir),
            "target": str(dest_dir),
            "commands": validated["commands"],
        }
        if dry_skill_sync is not None:
            out_dry["skill_sync"] = dry_skill_sync
        return out_dry

    p_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = p_root / f".staging-{name}-{os.getpid()}-{int(time.time() * 1000)}"
    staging.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup: Path | None = None
    new_venv: Path | None = None
    activated = False
    try:
        chosen_py = python_exe or sys.executable
        bin_dir = staging / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        entry_rel = validated["entrypoint_rel"]
        entry_dst = staging / entry_rel
        entry_dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        console_target = _discover_console_script(src_dir)
        src_pkg_root = src_dir / "src"

        if editable:
            if not console_target or not src_pkg_root.is_dir():
                src_bin = src_dir / entry_rel
                if src_bin.is_file():
                    shutil.copy2(src_bin, entry_dst)
                    os.chmod(entry_dst, 0o755)
                else:
                    raise PluginError(
                        "invalid_plugin",
                        f"Editable plugin {name!r} needs pyproject console script + src/ or {entry_rel}.",
                        EXIT_USAGE,
                    )
            else:
                _write_editable_launcher(
                    entry_dst,
                    python_exe=chosen_py,
                    src_root=src_pkg_root,
                    entry_target=console_target,
                )
            source_meta: dict[str, Any] = {"type": "editable", "path": str(src_dir), "python": chosen_py}
        elif validated["runtime"] == "python-venv" and (src_dir / "pyproject.toml").is_file():
            venv_root = (p_root / ".venvs").resolve()
            venv_root.mkdir(mode=0o700, exist_ok=True)
            new_venv = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=venv_root))
            # Build backends write artifacts beside pyproject.toml. Leave
            # the bundled or explicitly selected source untouched.
            with tempfile.TemporaryDirectory(prefix=".build-", dir=staging) as scratch:
                build_src = Path(scratch) / "source"
                shutil.copytree(
                    src_dir, build_src,
                    ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", "build", "dist", "*.egg-info"),
                )
                _make_copied_dirs_writable(build_src)
                _provision_isolated_venv(new_venv, build_src, python_exe=chosen_py, editable=False)
            (staging / ".venv").symlink_to(new_venv, target_is_directory=True)
            _write_venv_launcher(
                entry_dst,
                venv_bin=new_venv / "bin",
                target_name=Path(entry_rel).name,
                entry_target=console_target,
            )
            source_meta = {"type": "local", "path": str(src_dir), "python": chosen_py}
        else:
            src_bin = src_dir / entry_rel
            if not src_bin.is_file():
                raise PluginError("invalid_entrypoint", f"Missing executable {src_bin}", EXIT_ERROR)
            shutil.copy2(src_bin, entry_dst)
            os.chmod(entry_dst, 0o755)
            source_meta = {"type": "binary", "path": str(src_dir), "sha256": _sha256_file(entry_dst)}

        if is_official:
            source_meta["official_name"] = raw_spec
        manifest_out = dict(raw_manifest)
        manifest_out["enabled"] = True
        manifest_out["source"] = source_meta
        _atomic_write_json(staging / "plugin.json", manifest_out, mode=0o600)

        if validated["describe_file"]:
            rel_desc = raw_manifest["describe_file"]
            _copy_if_exists(src_dir / rel_desc, staging / rel_desc)
        if validated["skills_dir"]:
            rel_skills = raw_manifest["skills_dir"]
            _copy_if_exists(src_dir / rel_skills, staging / rel_skills)

        validate_manifest(_read_json(staging / "plugin.json"), staging, require_entrypoint=True)

        if dest_dir.exists():
            backup = p_root / f".backup-{name}-{os.getpid()}"
            if backup.exists():
                shutil.rmtree(backup)
            os.replace(dest_dir, backup)
        os.replace(staging, dest_dir)
        activated = True
        index = rebuild_index(p_root, approve=(name,))
        if backup is not None and backup.exists():
            _remove_plugin_venv(backup, p_root, name=name)
            shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        if activated:
            os.replace(dest_dir, staging)
            activated = False
        if backup is not None and backup.exists():
            os.replace(backup, dest_dir)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if new_venv is not None and not activated:
            shutil.rmtree(new_venv, ignore_errors=True)

    skill_sync_result: dict[str, Any] | None = None
    installed_entry = index["plugins"][name]
    dependency_results: list[dict[str, Any]] = []
    if ensure_dependencies:
        dependency_results = ensure_plugin_dependencies(installed_entry)
    if sync_skills and installed_entry.get("skills_dir"):
        skill_sync_result = sync_plugin_skills(name, installed_entry["skills_dir"], dry_run=False)

    out_install: dict[str, Any] = {
        "action": "install",
        "dry_run": False,
        "name": name,
        "version": validated["version"],
        "mode": "editable" if editable else validated["runtime"],
        "target": str(dest_dir),
        "commands": installed_entry["commands"],
    }
    if skill_sync_result is not None:
        out_install["skill_sync"] = skill_sync_result
    if dependency_results:
        out_install["external_dependencies"] = dependency_results
        failed_dependencies = [r for r in dependency_results if not r.get("ok")]
        out_install["status"] = "dependency_issue" if failed_dependencies else "ready"
        if failed_dependencies:
            retry = f"{corral_bin()} plugin doctor --fix"
            out_install["issues"] = [str(r.get("issue") or r["name"]) for r in failed_dependencies]
            out_install["retry_command"] = retry
    return out_install


def upgrade_plugin(
    name: str | None = None,
    *,
    all_plugins: bool = False,
    dry_run: bool = False,
    sync_skills: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    p_root = plugins_dir(root)
    if name is not None:
        name = _validated_plugin_name(name)
    index = load_index(p_root)
    plugins_map = index.get("plugins") or {}
    targets = sorted(plugins_map) if all_plugins else ([name] if name else [])
    if not targets:
        raise PluginError("usage_error", "Specify a plugin name or pass --all.", EXIT_USAGE)
    results = []
    for pname in targets:
        entry = plugins_map.get(pname)
        if not isinstance(entry, dict):
            raise PluginError("not_found", f"Plugin {pname!r} is not installed.", EXIT_NOT_FOUND)
        src = entry.get("source") or {}
        source_spec = src.get("official_name") or src.get("path")
        if not source_spec:
            raise PluginError(
                "upgrade_unavailable",
                f"Plugin {pname!r} has no recorded source path.",
                EXIT_USAGE,
            )
        was_enabled = bool(entry.get("enabled", True))
        res = install_plugin(
            str(source_spec),
            editable=src.get("type") == "editable",
            dry_run=dry_run,
            python_exe=src.get("python"),
            sync_skills=sync_skills and was_enabled,
            ensure_dependencies=was_enabled and not dry_run,
            root=p_root,
        )
        if not was_enabled and not dry_run:
            manifest_path = p_root / pname / "plugin.json"
            if manifest_path.is_file():
                raw_m = _read_json(manifest_path)
                raw_m["enabled"] = False
                _atomic_write_json(manifest_path, raw_m, mode=0o600)
                rebuild_index(p_root)
            if sync_skills:
                res["skill_sync"] = unsync_plugin_skills(pname, entry.get("skills_dir"), dry_run=False)
        results.append(res)
    return {"action": "upgrade", "dry_run": dry_run, "plugins": results}


def remove_plugin(
    name: str,
    *,
    purge_state: bool = False,
    dry_run: bool = False,
    sync_skills: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    p_root = plugins_dir(root)
    dest_dir = _contained_plugin_dir(p_root, name)
    if not dest_dir.is_dir():
        raise PluginError("not_found", f"Plugin {name!r} is not installed.", EXIT_NOT_FOUND)
    skills_dir: str | None = None
    skills_dir_rel: str | None = None
    manifest_path = dest_dir / "plugin.json"
    if manifest_path.is_file():
        try:
            validated = validate_manifest(_read_json(manifest_path), dest_dir, require_entrypoint=False)
            skills_dir = validated.get("skills_dir")
            if skills_dir:
                try:
                    skills_dir_rel = str(Path(skills_dir).relative_to(dest_dir))
                except ValueError:
                    skills_dir_rel = None
        except (OSError, ValueError, PluginError):
            skills_dir = None
    removed_state: list[str] = []
    if purge_state and name == "workflow":
        wf_root = Path(os.environ.get("CORRAL_WORKFLOW_ROOT") or (config_home() / "workflows")).expanduser()
        if wf_root.exists():
            removed_state.append(str(wf_root))
    if dry_run:
        out_rm_dry: dict[str, Any] = {
            "action": "remove",
            "dry_run": True,
            "name": name,
            "target": str(dest_dir),
            "purge_state": purge_state,
            "state_paths": removed_state,
        }
        if sync_skills:
            out_rm_dry["skill_sync"] = unsync_plugin_skills(name, skills_dir, dry_run=True)
        return out_rm_dry
    skill_sync_result: dict[str, Any] | None = None
    # Retire the directory atomically, publish a coherent index, then delete.
    # A failed publication restores the removed plugin instead of leaving
    # ``index.json`` desynchronized from the filesystem.
    retired_dir = p_root / f".trash-{name}-{os.getpid()}-{int(time.time() * 1000)}"
    if retired_dir.exists():
        shutil.rmtree(retired_dir, ignore_errors=True)
    os.replace(dest_dir, retired_dir)
    try:
        rebuild_index(p_root)
    except Exception:
        os.replace(retired_dir, dest_dir)
        raise
    # Publication succeeded: only now remove the user-visible registrations, so
    # a failed publication cannot leave skills unregistered for a plugin that
    # is still installed. Skill names are read from the retired copy.
    try:
        if sync_skills:
            retired_skills = str(retired_dir / skills_dir_rel) if skills_dir_rel else skills_dir
            skill_sync_result = unsync_plugin_skills(name, retired_skills, dry_run=False)
        if purge_state:
            unregister_hidden_session(owner=name)
            for sp in removed_state:
                shutil.rmtree(sp, ignore_errors=True)
    finally:
        _remove_plugin_venv(retired_dir, p_root, name=name)
        shutil.rmtree(retired_dir, ignore_errors=True)
    out_rm: dict[str, Any] = {
        "action": "remove",
        "dry_run": False,
        "name": name,
        "target": str(dest_dir),
        "purge_state": purge_state,
        "state_paths": removed_state,
    }
    if skill_sync_result is not None:
        out_rm["skill_sync"] = skill_sync_result
    return out_rm


def set_plugin_enabled(
    name: str,
    *,
    enabled: bool,
    dry_run: bool = False,
    sync_skills: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    p_root = plugins_dir(root)
    plugin_dir = _contained_plugin_dir(p_root, name)
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        raise PluginError("not_found", f"Plugin {name!r} is not installed.", EXIT_NOT_FOUND)
    raw = _read_json(manifest_path)
    validated = validate_manifest(raw, plugin_dir, require_entrypoint=False)
    if enabled:
        idx = load_index(p_root)
        for cmd in validated["commands"]:
            owner = idx.get("commands", {}).get(cmd)
            if owner is not None and owner != name:
                raise PluginError(
                    "command_conflict",
                    f"Command {cmd!r} is already claimed by enabled plugin {owner!r}.",
                    EXIT_CONFLICT,
                )
    if not dry_run:
        previous = dict(raw)
        raw["enabled"] = bool(enabled)
        _atomic_write_json(manifest_path, raw, mode=0o600)
        try:
            rebuild_index(p_root, approve=(name,) if enabled else ())
        except Exception:
            _atomic_write_json(manifest_path, previous, mode=0o600)
            raise
    skill_sync_result: dict[str, Any] | None = None
    if sync_skills:
        if enabled:
            if validated.get("skills_dir"):
                skill_sync_result = sync_plugin_skills(name, validated["skills_dir"], dry_run=dry_run)
        else:
            skill_sync_result = unsync_plugin_skills(name, validated.get("skills_dir"), dry_run=dry_run)
    out_toggle: dict[str, Any] = {
        "action": "enable" if enabled else "disable",
        "dry_run": dry_run,
        "name": name,
        "enabled": bool(enabled),
    }
    if skill_sync_result is not None:
        out_toggle["skill_sync"] = skill_sync_result
    return out_toggle


def list_plugins(*, root: Path | str | None = None) -> dict[str, Any]:
    p_root = plugins_dir(root)
    index = load_index(p_root)
    isolated = _isolated_plugin_names(index)
    items: list[dict[str, Any]] = []
    for name, entry in sorted((index.get("plugins") or {}).items()):
        if not isinstance(entry, dict) or name in isolated:
            continue
        ep = Path(str(entry.get("entrypoint") or ""))
        status = "ready"
        issue: str | None = None
        if not _is_executable_safe(ep):
            status = "broken_entrypoint"
            issue = f"missing entrypoint: {ep}" if not ep.is_file() else f"entrypoint not executable: {ep}"
        dependency_results = check_plugin_dependencies(entry)
        if dependency_results:
            dependency_issue = _dependency_issue_summary(dependency_results)
            if dependency_issue:
                if status == "ready":
                    status = "dependency_issue"
                issue = f"{issue}; {dependency_issue}" if issue else dependency_issue
        item: dict[str, Any] = {
            "name": name,
            "version": str(entry.get("version") or ""),
            "enabled": bool(entry.get("enabled", True)),
            "commands": list(entry.get("commands") or []),
            "runtime": str(entry.get("runtime") or "executable"),
            "status": status,
            "entrypoint": str(ep),
        }
        if issue:
            item["issue"] = issue
        if dependency_results:
            item["external_dependencies"] = dependency_results
        items.append(item)
    # Invalid and conflict-isolated manifests never disappear silently or count
    # as healthy: surface them with an unhealthy status so list/remote snapshots
    # report the issue.
    for invalid_entry in index.get("invalid") or []:
        if not isinstance(invalid_entry, dict):
            continue
        invalid_dir = str(invalid_entry.get("dir") or "")
        invalid_name = str(invalid_entry.get("name") or "") or Path(invalid_dir).name
        if not invalid_name:
            continue
        status = (
            "command_conflict"
            if str(invalid_entry.get("reason") or "") == "command_conflict"
            else "invalid_manifest"
        )
        items.append(
            {
                "name": invalid_name,
                "version": "",
                "enabled": False,
                "commands": [],
                "runtime": "unknown",
                "status": status,
                "entrypoint": "",
                "issue": str(invalid_entry.get("error") or "invalid plugin manifest"),
            }
        )
    # Also surface standalone PATH executables (e.g. corral-mytool), excluding reserved built-ins.
    path_plugins: list[dict[str, str]] = []
    seen_path_cmds: set[str] = set()
    for folder in (os.environ.get("PATH") or "").split(os.pathsep):
        if not folder:
            continue
        f_path = Path(folder)
        if not f_path.is_dir():
            continue
        try:
            for cand in sorted(f_path.iterdir()):
                if not cand.name.startswith("corral-"):
                    continue
                cmd = cand.name.removeprefix("corral-")
                if not cmd or cmd in seen_path_cmds or cmd in RESERVED_COMMANDS or not _CMD_RE.match(cmd):
                    continue
                if _is_executable_safe(cand):
                    seen_path_cmds.add(cmd)
                    path_plugins.append({"command": cmd, "entrypoint": str(cand)})
        except OSError:
            continue
    return {
        "plugins_dir": str(p_root),
        "plugins": items,
        "path_plugins": path_plugins,
    }


def _load_installed_spec(p_root: Path, name: str) -> dict[str, Any] | None:
    """Re-read one installed manifest after a repair replaced its directory."""
    plugin_dir = p_root / name
    try:
        raw = _read_json(plugin_dir / "plugin.json")
        return validate_manifest(raw, plugin_dir, require_entrypoint=False)
    except (OSError, ValueError, PluginError):
        return None


def _combine_issue(first: str | None, second: str | None) -> str | None:
    if first and second:
        return f"{first}; {second}"
    return first or second


def doctor_plugins(*, fix: bool = False, root: Path | str | None = None) -> dict[str, Any]:
    p_root = plugins_dir(root)
    previous = _previous_index(p_root)
    manifests, errors = _scan_installed_manifests(p_root)
    checks: list[dict[str, Any]] = []
    repaired: list[str] = []

    # Command conflicts are reported per plugin and are never "repaired" by
    # touching a manifest: they persist until the user resolves the claim.
    conflict_issues: dict[str, str] = {}
    compiled = _compile_index(manifests, errors=errors, previous=previous)
    for entry in compiled.get("invalid") or []:
        if not isinstance(entry, dict) or entry.get("reason") != "command_conflict":
            continue
        conflict_name = entry.get("name")
        if isinstance(conflict_name, str) and conflict_name:
            conflict_issues[conflict_name] = str(entry.get("error") or "command conflict")

    for err in errors:
        checks.append({"name": Path(err["dir"]).name, "ok": False, "issue": err["error"]})

    for name, spec in sorted(manifests.items()):
        pdir = Path(spec["plugin_dir"])
        ep = Path(spec["entrypoint"])
        conflict_issue = conflict_issues.get(name)
        issue: str | None = None
        if not ep.is_file():
            issue = f"missing entrypoint: {ep}"
        elif not _is_executable_safe(ep):
            issue = f"entrypoint not executable or unsafe mode: {ep}"
        elif spec["runtime"] == "python-venv":
            venv_link = pdir / ".venv"
            if venv_link.exists() or venv_link.is_symlink():
                if not venv_link.is_symlink():
                    issue = "legacy relocated .venv; reinstall to repair its entrypoints"
                else:
                    try:
                        probe = subprocess.run(
                            [str(venv_link / "bin" / "python"), "-c", "import sys"], capture_output=True,
                        )
                        if probe.returncode != 0:
                            issue = "broken isolated .venv interpreter"
                    except OSError:
                        issue = "missing isolated .venv interpreter"
        if issue and fix:
            if conflict_issue is not None:
                issue = _combine_issue(issue, "repair skipped while the command conflict is unresolved")
            else:
                src = spec.get("source") or {}
                official = src.get("official_name")
                src_path = src.get("path")
                if official in OFFICIAL_PLUGINS or (src_path and Path(str(src_path)).is_dir()):
                    try:
                        upgrade_plugin(name, sync_skills=False, root=p_root)
                    except PluginError as exc:
                        issue = f"{issue}; repair failed: {exc.message}"
                    else:
                        repaired.append(name)
                        refreshed = _load_installed_spec(p_root, name)
                        if refreshed is not None:
                            spec = refreshed
                        issue = None
        dependency_results: list[dict[str, Any]] = []
        if spec.get("external_dependencies"):
            dependency_results = plugin_dependency_status(spec, repair=fix)
            if fix and any(result.get("repaired") for result in dependency_results):
                repaired.append(name)
            dependency_issue = _dependency_issue_summary(dependency_results)
            if dependency_issue:
                issue = _combine_issue(issue, dependency_issue)
        skill_sync_info: dict[str, Any] | None = None
        if spec.get("skills_dir"):
            if fix and issue is None and conflict_issue is None:
                if spec.get("enabled", True):
                    skill_sync_info = sync_plugin_skills(name, spec["skills_dir"], dry_run=False)
                else:
                    skill_sync_info = unsync_plugin_skills(name, spec["skills_dir"], dry_run=False)
            else:
                skill_sync_info = plugin_skills_status(name, spec["skills_dir"])
        combined_issue = _combine_issue(conflict_issue, issue)
        check_entry: dict[str, Any] = {"name": name, "ok": combined_issue is None, "issue": combined_issue}
        if dependency_results:
            check_entry["external_dependencies"] = dependency_results
        if skill_sync_info is not None:
            check_entry["skill_sync"] = skill_sync_info
        checks.append(check_entry)

    index_rebuilt = False
    if fix:
        try:
            rebuild_index(p_root)
            index_rebuilt = True
        except Exception as exc:  # noqa: BLE001 - report a failed publication as a check
            checks.append({"name": "index.json", "ok": False, "issue": str(exc) or exc.__class__.__name__})
    index_exists = (p_root / "index.json").is_file()
    return {
        "healthy": all(c["ok"] for c in checks) and not errors,
        "plugins_dir": str(p_root),
        "index_exists": index_exists,
        "index_rebuilt": index_rebuilt,
        "repaired": list(dict.fromkeys(repaired)),
        "checks": checks,
    }


class _PluginArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise PluginError("usage_error", message, EXIT_USAGE, hint=f"Run '{corral_bin()} plugin --help'")


def _emit(
    payload: dict[str, Any],
    *,
    json_mode: bool,
    tsv_lines: list[str] | None = None,
    human: str | None = None,
) -> None:
    if tsv_lines is not None:
        print("\n".join(tsv_lines))
        return
    if json_mode or human is None:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(human)


def ensure_default_official_plugins(
    *,
    root: Path | str | None = None,
    sync_skills: bool = True,
    ensure_dependencies: bool = True,
) -> dict[str, Any]:
    """Seed and enable all bundled official plugins once on first setup.

    Tracks seeded plugin names in ``.defaults-seeded.json`` so plugins that the
    user later disables or removes are never resurrected automatically.
    """
    p_root = plugins_dir(root)
    p_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker_path = p_root / ".defaults-seeded.json"
    seeded: set[str] = set()
    if marker_path.is_file():
        try:
            raw = _read_json(marker_path)
            if isinstance(raw, dict) and isinstance(raw.get("seeded"), list):
                seeded = {str(item) for item in raw["seeded"] if isinstance(item, str) and item}
        except (OSError, ValueError):
            seeded = set()

    existing_manifests, _ = _scan_installed_manifests(p_root)
    installed_now: list[str] = []
    already_present: list[str] = []
    skipped_seeded: list[str] = []
    errors: list[dict[str, str]] = []
    changed = False
    upgraded: list[str] = []

    # Hosts upgraded from an older Corral keep their installed official plugin
    # code; bring enabled stale installs up to the bundled contract before the
    # first-use path has to. Disabled installs are left exactly as the user set.
    for name, installed_entry in sorted(existing_manifests.items()):
        outcome = _auto_upgrade_official_plugin(
            name, installed_entry, root=p_root, sync_skills=sync_skills
        )
        if outcome is None:
            continue
        if outcome.get("error"):
            errors.append({"name": name, "error": str(outcome["error"])})
            continue
        upgraded.append(name)
        if ensure_dependencies and isinstance(outcome.get("entry"), dict):
            ensure_plugin_dependencies(outcome["entry"])

    for name in sorted(OFFICIAL_PLUGINS):
        if name in seeded:
            skipped_seeded.append(name)
            continue
        if name in existing_manifests:
            already_present.append(name)
            seeded.add(name)
            changed = True
            continue
        src = _find_official_source(name)
        if src is None:
            errors.append({"name": name, "error": f"Bundled source for official plugin {name!r} not found."})
            continue
        try:
            install_plugin(name, root=p_root, sync_skills=sync_skills, ensure_dependencies=ensure_dependencies)
            installed_now.append(name)
            seeded.add(name)
            changed = True
        except PluginError as exc:
            errors.append({"name": name, "error": exc.message})

    if changed or not marker_path.is_file():
        _atomic_write_json(
            marker_path,
            {
                "schema_version": SCHEMA_VERSION,
                "seeded": sorted(seeded),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )

    return {
        "plugins_dir": str(p_root),
        "installed": installed_now,
        "upgraded": upgraded,
        "already_present": already_present,
        "skipped_previously_seeded": skipped_seeded,
        "errors": errors,
    }


def init_plugin(
    name: str,
    *,
    dest_dir: Path | str | None = None,
    runtime: str = "executable",
    command: str | None = None,
    with_skill: bool = False,
    with_rpc: bool = False,
) -> dict[str, Any]:
    """Scaffold a ready-to-install third-party Corral plugin directory."""
    clean_name = name.strip()
    if not _NAME_RE.match(clean_name):
        raise PluginError(
            "invalid_name",
            f"Plugin name {name!r} must match {_NAME_RE.pattern}.",
            EXIT_USAGE,
        )
    cmd = (command or clean_name).strip()
    if not _CMD_RE.match(cmd) or cmd in RESERVED_COMMANDS:
        raise PluginError(
            "invalid_command",
            f"Command {cmd!r} is invalid or reserved by Corral Core.",
            EXIT_USAGE,
        )
    if runtime not in {"executable", "python-venv"}:
        raise PluginError(
            "invalid_runtime",
            f"Unsupported runtime {runtime!r}; choose 'executable' or 'python-venv'.",
            EXIT_USAGE,
        )

    target = (
        Path(dest_dir).expanduser().resolve()
        if dest_dir
        else (Path.cwd() / f"corral-plugin-{clean_name}").resolve()
    )
    if target.exists() and any(target.iterdir()):
        raise PluginError(
            "target_exists",
            f"Target directory already exists and is not empty: {target}",
            EXIT_CONFLICT,
        )
    target.mkdir(parents=True, exist_ok=True)

    pkg_name = f"corral_{clean_name.replace('-', '_')}"
    created_files: list[str] = []

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": clean_name,
        "version": "0.1.0",
        "description": f"Custom Corral plugin for {cmd}.",
        "core_api": ">=1.0,<2.0",
        "runtime": runtime,
        "commands": [cmd],
        "entrypoint": f"bin/corral-{clean_name}",
        "describe_file": "describe.json",
    }
    if with_skill:
        manifest["skills_dir"] = "skills"
    if with_rpc:
        manifest["rpc_args"] = ["--rpc-stdio"]
        manifest["remote_namespaces"] = [f"{clean_name}."]

    rpc_stub = (
        "    if '--rpc-stdio' in argv:\n"
        "        for raw in sys.stdin:\n"
        "            line = raw.strip()\n"
        "            if not line:\n"
        "                continue\n"
        "            req = json.loads(line)\n"
        "            resp = {\n"
        "                'id': req.get('id'),\n"
        "                'ok': True,\n"
        "                'data': {'plugin': os.environ.get('CORRAL_PLUGIN_NAME')},\n"
        "            }\n"
        "            print(json.dumps(resp), flush=True)\n"
        "        return 0\n"
        if with_rpc
        else ""
    )

    if runtime == "executable":
        ep = target / "bin" / f"corral-{clean_name}"
        ep.parent.mkdir(parents=True, exist_ok=True)
        ep.write_text(
            "#!/usr/bin/env python3\n"
            f'"""Executable entrypoint for Corral plugin {clean_name!r}."""\n\n'
            "from __future__ import annotations\n\n"
            "import json\n"
            "import os\n"
            "import sys\n\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    argv = list(sys.argv[1:] if argv is None else argv)\n"
            f"{rpc_stub}"
            "    payload = {\n"
            "        'ok': True,\n"
            "        'data': {\n"
            f"            'plugin': {clean_name!r},\n"
            "            'argv': argv,\n"
            "            'state_dir': os.environ.get('CORRAL_STATE_DIR', ''),\n"
            "        },\n"
            "        'error': None,\n"
            "        'meta': {'version': 1},\n"
            "    }\n"
            "    print(json.dumps(payload, ensure_ascii=False, indent=2))\n"
            "    return 0\n\n\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n",
            encoding="utf-8",
        )
        os.chmod(ep, 0o755)
        created_files.append(f"bin/corral-{clean_name}")
    else:
        src_pkg = target / "src" / pkg_name
        src_pkg.mkdir(parents=True, exist_ok=True)
        (src_pkg / "__init__.py").write_text('"""Corral plugin package."""\n', encoding="utf-8")
        (src_pkg / "cli.py").write_text(
            f'"""CLI entrypoint for Corral plugin {clean_name!r}."""\n\n'
            "from __future__ import annotations\n\n"
            "import json\n"
            "import os\n"
            "import sys\n\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    argv = list(sys.argv[1:] if argv is None else argv)\n"
            f"{rpc_stub}"
            "    payload = {\n"
            "        'ok': True,\n"
            "        'data': {\n"
            f"            'plugin': {clean_name!r},\n"
            "            'argv': argv,\n"
            "            'state_dir': os.environ.get('CORRAL_STATE_DIR', ''),\n"
            "        },\n"
            "        'error': None,\n"
            "        'meta': {'version': 1},\n"
            "    }\n"
            "    print(json.dumps(payload, ensure_ascii=False, indent=2))\n"
            "    return 0\n\n\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n",
            encoding="utf-8",
        )
        (target / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            f'name = "corral-plugin-{clean_name}"\n'
            'version = "0.1.0"\n'
            f'description = "Custom Corral plugin for {cmd}."\n'
            'requires-python = ">=3.11"\n\n'
            "[project.scripts]\n"
            f'"corral-{clean_name}" = "{pkg_name}.cli:main"\n\n'
            "[tool.setuptools.packages.find]\n"
            'where = ["src"]\n',
            encoding="utf-8",
        )
        created_files.extend(["pyproject.toml", f"src/{pkg_name}/__init__.py", f"src/{pkg_name}/cli.py"])

    describe_payload = {
        "commands": [
            {
                "name": cmd,
                "help": f"Run the {clean_name} plugin",
                "risk": "read",
                "examples": [f"corral {cmd}"],
            }
        ]
    }
    (target / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (target / "describe.json").write_text(
        json.dumps(describe_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    created_files.extend(["plugin.json", "describe.json"])

    if with_skill:
        skill_path = target / "skills" / f"corral-{clean_name}" / "SKILL.md"
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(
            f"---\nname: corral-{clean_name}\n"
            f"description: Run the {clean_name} Corral plugin (corral {cmd}).\n---\n\n"
            f"# corral {cmd}\n\n```bash\ncorral {cmd}\n```\n",
            encoding="utf-8",
        )
        created_files.append(f"skills/corral-{clean_name}/SKILL.md")

    (target / "README.md").write_text(
        f"# corral-plugin-{clean_name}\n\n"
        f"## Local Development\n\n"
        f"```bash\n"
        f"corral plugin install --editable {target}\n"
        f"corral {cmd}\n"
        f"corral describe {cmd}\n"
        f"```\n",
        encoding="utf-8",
    )
    created_files.append("README.md")

    return {
        "name": clean_name,
        "command": cmd,
        "runtime": runtime,
        "path": str(target),
        "files": sorted(created_files),
        "next_commands": [
            f"{corral_bin()} plugin install --editable {target}",
            f"{corral_bin()} {cmd}",
        ],
    }


def cli_main(argv: list[str]) -> int:
    """Entry point for ``corral plugin …``."""
    parser = _PluginArgParser(prog="corral plugin", description="Manage external Corral plugins.")
    sub = parser.add_subparsers(dest="subcommand")

    p_list = sub.add_parser("list", help="List installed plugins and PATH extensions")
    p_list.add_argument("--format", choices=["json", "tsv"], default="json")
    p_list.add_argument("--json", action="store_const", const="json", dest="format")

    p_inst = sub.add_parser("install", help="Install a plugin from official name or local directory")
    p_inst.add_argument("spec", help="Plugin name (e.g. workflow) or local path")
    p_inst.add_argument("--editable", action="store_true", help="Link local source tree in editable mode")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--python", dest="python_exe", help="Python interpreter path for isolated venv")
    p_inst.add_argument("--no-skill-sync", action="store_true", help="Skip syncing plugin skills to agent runtimes")
    p_inst.add_argument("--json", action="store_true", dest="json_mode")

    p_upg = sub.add_parser("upgrade", help="Upgrade installed plugin(s)")
    p_upg.add_argument("name", nargs="?")
    p_upg.add_argument("--all", action="store_true", dest="all_plugins")
    p_upg.add_argument("--dry-run", action="store_true")
    p_upg.add_argument("--no-skill-sync", action="store_true", help="Skip syncing plugin skills to agent runtimes")
    p_upg.add_argument("--json", action="store_true", dest="json_mode")

    p_rm = sub.add_parser("remove", help="Uninstall a plugin")
    p_rm.add_argument("name")
    p_rm.add_argument("--purge-state", action="store_true", help="Also remove plugin-owned state databases")
    p_rm.add_argument("--dry-run", action="store_true")
    p_rm.add_argument("--no-skill-sync", action="store_true", help="Skip removing plugin skills from agent runtimes")
    p_rm.add_argument("--json", action="store_true", dest="json_mode")

    p_en = sub.add_parser("enable", help="Enable an installed plugin")
    p_en.add_argument("name")
    p_en.add_argument("--dry-run", action="store_true")
    p_en.add_argument("--no-skill-sync", action="store_true", help="Skip syncing plugin skills to agent runtimes")
    p_en.add_argument("--json", action="store_true", dest="json_mode")

    p_dis = sub.add_parser("disable", help="Disable an installed plugin without removing it")
    p_dis.add_argument("name")
    p_dis.add_argument("--dry-run", action="store_true")
    p_dis.add_argument("--no-skill-sync", action="store_true", help="Skip removing plugin skills from agent runtimes")
    p_dis.add_argument("--json", action="store_true", dest="json_mode")

    p_doc = sub.add_parser("doctor", help="Check plugin manifests, index, and isolated environments")
    p_doc.add_argument("--fix", action="store_true", help="Rebuild index and repair broken venvs/launchers")
    p_doc.add_argument("--json", action="store_true", dest="json_mode")

    p_boot = sub.add_parser("bootstrap", help="Install and enable default official plugins if not yet seeded")
    p_boot.add_argument("--no-skill-sync", action="store_true", help="Skip syncing plugin skills to agent runtimes")
    p_boot.add_argument("--json", action="store_true", dest="json_mode")

    p_init = sub.add_parser("init", help="Scaffold a new third-party Corral plugin directory")
    p_init.add_argument("name", help="Plugin name (lowercase alphanumeric and hyphens)")
    p_init.add_argument("--dir", dest="dest_dir", help="Target directory (default: ./corral-plugin-<name>)")
    p_init.add_argument(
        "--runtime",
        choices=("executable", "python-venv"),
        default="executable",
        help="Plugin runtime mode (default: executable)",
    )
    p_init.add_argument("--command", help="Top-level corral subcommand to claim (default: <name>)")
    p_init.add_argument("--with-skill", action="store_true", help="Include a skills/corral-<name>/SKILL.md template")
    p_init.add_argument("--with-rpc", action="store_true", help="Include an optional --rpc-stdio JSON-RPC stub")
    p_init.add_argument("--json", action="store_true", dest="json_mode")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_OK
    except PluginError as exc:
        _emit(
            error_envelope(exc.code, exc.message, hint=exc.hint, next_commands=exc.next_commands),
            json_mode=True,
        )
        return exc.exit_code

    if not args.subcommand:
        parser.print_help()
        return EXIT_OK

    json_mode = bool(getattr(args, "json_mode", False)) or not sys.stdout.isatty()
    try:
        if args.subcommand == "list":
            data = list_plugins()
            if getattr(args, "format", "json") == "tsv":
                lines = ["name\tversion\tenabled\tcommands\truntime\tstatus"]
                for p in data["plugins"]:
                    lines.append(
                        "\t".join(
                            (
                                tsv_cell(p["name"]),
                                tsv_cell(p["version"]),
                                "true" if p["enabled"] else "false",
                                tsv_cell(",".join(p["commands"])),
                                tsv_cell(p["runtime"]),
                                tsv_cell(p["status"]),
                            )
                        )
                    )
                lines.append(f"# count={len(data['plugins'])} path_plugins={len(data['path_plugins'])}")
                _emit(ok_envelope(data), json_mode=False, tsv_lines=lines)
            else:
                _emit(ok_envelope(data), json_mode=True)
            return EXIT_OK

        if args.subcommand == "install":
            data = install_plugin(
                args.spec,
                editable=args.editable,
                dry_run=args.dry_run,
                python_exe=args.python_exe,
                sync_skills=not args.no_skill_sync,
            )
            _emit(ok_envelope(data, meta={"dry_run": args.dry_run}), json_mode=json_mode or True)
            return EXIT_OK

        if args.subcommand == "upgrade":
            data = upgrade_plugin(
                args.name,
                all_plugins=args.all_plugins,
                dry_run=args.dry_run,
                sync_skills=not args.no_skill_sync,
            )
            _emit(ok_envelope(data, meta={"dry_run": args.dry_run}), json_mode=json_mode or True)
            return EXIT_OK

        if args.subcommand == "remove":
            data = remove_plugin(
                args.name,
                purge_state=args.purge_state,
                dry_run=args.dry_run,
                sync_skills=not args.no_skill_sync,
            )
            _emit(ok_envelope(data, meta={"dry_run": args.dry_run}), json_mode=json_mode or True)
            return EXIT_OK

        if args.subcommand in {"enable", "disable"}:
            data = set_plugin_enabled(
                args.name,
                enabled=(args.subcommand == "enable"),
                dry_run=args.dry_run,
                sync_skills=not args.no_skill_sync,
            )
            _emit(ok_envelope(data, meta={"dry_run": args.dry_run}), json_mode=json_mode or True)
            return EXIT_OK

        if args.subcommand == "doctor":
            data = doctor_plugins(fix=args.fix)
            _emit(ok_envelope(data), json_mode=json_mode or True)
            return EXIT_OK if data["healthy"] else EXIT_ERROR

        if args.subcommand == "bootstrap":
            data = ensure_default_official_plugins(sync_skills=not args.no_skill_sync)
            _emit(ok_envelope(data), json_mode=json_mode or True)
            return EXIT_OK if not data["errors"] else EXIT_ERROR

        if args.subcommand == "init":
            data = init_plugin(
                args.name,
                dest_dir=args.dest_dir,
                runtime=args.runtime,
                command=args.command,
                with_skill=args.with_skill,
                with_rpc=args.with_rpc,
            )
            _emit(ok_envelope(data), json_mode=json_mode or True)
            return EXIT_OK
    except PluginError as exc:
        _emit(
            error_envelope(exc.code, exc.message, hint=exc.hint, next_commands=exc.next_commands),
            json_mode=True,
        )
        return exc.exit_code
    return EXIT_OK


def internal_cli_main(argv: list[str]) -> int:
    """Entry point for ``corral internal …`` state-contract helpers for polyglot plugins."""
    if argv[:1] == ["a2a-dispatch"]:
        from corral.agent_api import dispatch as agent_dispatch

        return int(agent_dispatch(argv[1:]))

    parser = _PluginArgParser(prog="corral internal", description="Internal state-contract CLI for Corral plugins.")
    sub = parser.add_subparsers(dest="group")

    p_lease = sub.add_parser("lease", help="Manage host-leases.sqlite3 entries")
    lease_sub = p_lease.add_subparsers(dest="action")
    p_acq = lease_sub.add_parser("acquire")
    p_acq.add_argument("--owner", required=True)
    p_acq.add_argument("--lease-id", required=True)
    p_acq.add_argument("--keepalive", required=True)
    p_acq.add_argument("--pid", type=int, default=os.getpid())
    p_acq.add_argument("--ttl", type=float, default=300.0)

    p_rel = lease_sub.add_parser("release")
    p_rel.add_argument("--owner", required=True)
    p_rel.add_argument("--lease-id", required=True)

    lease_sub.add_parser("list")

    p_hid = sub.add_parser("hidden", help="Manage hidden-sessions.sqlite3 entries")
    hid_sub = p_hid.add_subparsers(dest="action")
    p_hadd = hid_sub.add_parser("add")
    p_hadd.add_argument("--session-key", required=True)
    p_hadd.add_argument("--owner", required=True)
    p_hadd.add_argument("--keepalive")
    p_hadd.add_argument("--raw-id")
    p_hadd.add_argument("--group-id")

    p_hrm = hid_sub.add_parser("remove")
    p_hrm.add_argument("--session-key")
    p_hrm.add_argument("--owner")
    p_hrm.add_argument("--group-id")

    p_hls = hid_sub.add_parser("list")
    p_hls.add_argument("--owner")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_OK
    except PluginError as exc:
        _emit(error_envelope(exc.code, exc.message, hint=exc.hint, next_commands=exc.next_commands), json_mode=True)
        return exc.exit_code

    if args.group == "lease":
        if args.action == "acquire":
            data = acquire_host_lease(
                owner=args.owner,
                lease_id=args.lease_id,
                keepalive_name=args.keepalive,
                pid=args.pid,
                ttl_seconds=args.ttl,
            )
            _emit(ok_envelope(data), json_mode=True)
            return EXIT_OK
        if args.action == "release":
            removed = release_host_lease(owner=args.owner, lease_id=args.lease_id)
            _emit(ok_envelope({"released": removed}), json_mode=True)
            return EXIT_OK
        if args.action == "list":
            _emit(ok_envelope({"leases": list_host_leases()}), json_mode=True)
            return EXIT_OK

    if args.group == "hidden":
        if args.action == "add":
            register_hidden_session(
                session_key=args.session_key,
                owner=args.owner,
                keepalive_name=args.keepalive,
                raw_id=args.raw_id,
                group_id=args.group_id,
            )
            _emit(ok_envelope({"registered": args.session_key}), json_mode=True)
            return EXIT_OK
        if args.action == "remove":
            try:
                count = unregister_hidden_session(
                    session_key=args.session_key,
                    owner=args.owner,
                    group_id=args.group_id,
                )
            except ValueError as exc:
                _emit(error_envelope("usage_error", str(exc)), json_mode=True)
                return EXIT_USAGE
            _emit(ok_envelope({"removed": count}), json_mode=True)
            return EXIT_OK
        if args.action == "list":
            _emit(ok_envelope({"sessions": list_hidden_sessions(owner=args.owner)}), json_mode=True)
            return EXIT_OK

    parser.print_help()
    return EXIT_OK
