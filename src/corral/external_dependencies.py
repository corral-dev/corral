"""Trusted external dependency checks and automatic repair.

Corral consumes a small allowlist of official external executables. A managed
plugin's own executable can exist while the external tool it drives is missing
or too old, so this module owns the product-neutral contract:

* :func:`check_dependency` is a local-only probe: no network, no writes, no repair.
* :func:`ensure_dependency` repairs a missing or incompatible dependency from the
  official GitHub release, verifies the artifact and its capabilities in staging,
  then activates it atomically.

Only names in :data:`SUPPORTED_DEPENDENCIES` are accepted. A caller can never
turn a manifest URL or an arbitrary command name into an installation.

Contract (see ``docs/design/PLUGIN_ARCHITECTURE_DESIGN.md`` section 6.1):

* Both entry points return the same dictionary shape: ``name``, ``ok``, ``path``
  (the absolute executable that should actually be used), ``version``,
  ``issue`` (``"<code>: <detail>"`` or ``None``) and ``repaired``.
* An already compatible installation never touches the network.
* A stale ``subswap`` is upgraded in place only when the target is the user's own
  regular file at ``~/.local/bin/<command>``. Package-manager-managed, read-only
  or foreign-owned targets are never overwritten; the repair goes to
  ``$XDG_CONFIG_HOME/corral/dependencies/<name>/<command>`` instead.
* Downloads are checksum-verified, size- and time-bounded, extracted with a
  restricted tar reader, probed in staging, and activated with ``os.replace``.
  A failed activation restores the previous binary.
* One repair per dependency is shared across threads and processes (``flock``
  on a lock file); repeated network/verification failures back off exponentially
  instead of re-downloading on every call.
* Nothing is written to stdout/stderr and no subprocess uses a shell.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from corral.cli_contract import config_home

try:  # Unix-only product; the guard keeps imports usable elsewhere.
    import fcntl
except ImportError:  # pragma: no cover - Windows is not a supported target
    fcntl = None  # type: ignore[assignment]

_USER_AGENT = "corral-external-dependencies"
_RELEASE_API = "https://api.github.com/repos/{repo}/releases/latest"
_HTTP_TIMEOUT = 10.0
_ASSET_TIMEOUT = 60.0
_MAX_METADATA_BYTES = 2 * 1024 * 1024
_MAX_ASSET_BYTES = 80 * 1024 * 1024
_MAX_CHECKSUM_BYTES = 16 * 1024
_MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 64
_MAX_ARCHIVE_UNPACKED = 256 * 1024 * 1024
_PROBE_TIMEOUT = 3.0
_LOCK_TIMEOUT = 180.0
_LOCK_POLL_SECONDS = 0.1
_STALE_ARTIFACT_SECONDS = 24 * 3600
_BACKOFF_SECONDS = (60.0, 300.0, 900.0, 3600.0, 21600.0)

# Trusted hosts for release asset downloads. GitHub redirects the browser URL to
# objects.githubusercontent.com, but the accepted initial URL is only github.com.
_TRUSTED_DOWNLOAD_HOSTS = ("github.com", "api.github.com", "objects.githubusercontent.com")

# Package-manager binary locations probed after PATH and before Corral's own
# dependency directory. They are never written to.
_SYSTEM_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin")

_PLATFORM_TARGETS = {
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Darwin", "amd64"): "x86_64-apple-darwin",
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "aarch64"): "aarch64-apple-darwin",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("Linux", "amd64"): "x86_64-unknown-linux-gnu",
    ("Linux", "arm64"): "aarch64-unknown-linux-gnu",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
}

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")


@dataclass(frozen=True)
class _DependencySpec:
    """Allowlisted external dependency and the capabilities Corral requires."""

    name: str
    command: str
    repo: str
    min_version: tuple[int, ...]
    required_capabilities: tuple[tuple[str, tuple[str, ...]], ...]
    probe_env: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    def capability_summary(self) -> str:
        return ", ".join(f"{command} {' '.join(flags)}" for command, flags in self.required_capabilities)


_SPECS: dict[str, _DependencySpec] = {
    "subswap": _DependencySpec(
        name="subswap",
        command="subswap",
        repo="x0c/subswap",
        # 1.15.1 has no `status`; 1.16.0-1.16.4 reject `status --no-metrics`.
        min_version=(1, 16, 5),
        required_capabilities=(("status", ("--json", "--no-metrics")),),
        # `--version`/`--help` are clap-level, but never let a probe start the
        # background daemon (which is a user-visible side effect).
        probe_env=(("SUBSWAP_NO_DAEMON", "1"),),
    ),
}

SUPPORTED_DEPENDENCIES: tuple[str, ...] = tuple(_SPECS)

_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()

# (path, inode, size, mtime_ns, spec name) -> probe result. Version probing is
# two subprocesses per candidate, so repeated checks must stay cheap.
_PROBE_CACHE: dict[tuple[str, int, int, int, str, tuple[int, ...]], _Probe] = {}
_PROBE_CACHE_LIMIT = 64


class _DependencyError(Exception):
    """A repair step failed with a stable code and an actionable detail."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class _Probe:
    ok: bool
    version: tuple[int, ...] | None
    version_text: str | None
    issue: str | None


@dataclass(frozen=True)
class _ReleaseAsset:
    version: tuple[int, ...]
    version_text: str
    name: str
    url: str
    size: int
    digest: str | None
    checksum_url: str | None


# ---------------------------------------------------------------------------
# Result helpers
# ---------------------------------------------------------------------------


def _result(
    name: str,
    *,
    ok: bool,
    path: str | None = None,
    version: str | None = None,
    issue: str | None = None,
    repaired: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "ok": bool(ok),
        "path": _absolute(path) if path else None,
        "version": version,
        "issue": issue,
        "repaired": bool(repaired),
    }


def _absolute(path: str | os.PathLike[str]) -> str:
    return os.path.abspath(os.path.expanduser(os.fspath(path)))


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _managed_dir() -> Path:
    """Isolated install root outside package managers and site-packages."""
    return config_home() / "dependencies"


def _managed_binary(spec: _DependencySpec) -> Path:
    return _managed_dir() / spec.name / spec.command


# ---------------------------------------------------------------------------
# Version helpers
# ---------------------------------------------------------------------------


def _parse_version(text: str) -> tuple[int, ...] | None:
    match = _VERSION_RE.search(text or "")
    if match is None:
        return None
    return tuple(int(part) for part in match.groups()[:3])


def _format_version(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def _now() -> float:
    return time.time()


def _requested_spec(spec: _DependencySpec, minimum_version: str | None) -> _DependencySpec:
    if not minimum_version:
        return spec
    match = re.fullmatch(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+][0-9A-Za-z.-]+)?", minimum_version)
    if not match:
        raise _DependencyError("invalid_version", f"unsupported minimum version {minimum_version!r}")
    required = tuple(int(part or 0) for part in match.groups())
    return replace(spec, min_version=max(spec.min_version, required))


# ---------------------------------------------------------------------------
# Local probing
# ---------------------------------------------------------------------------


def _probe_env(spec: _DependencySpec) -> dict[str, str]:
    env = dict(os.environ)
    for key, value in spec.probe_env:
        env[key] = value
    return env


def _run_probe(argv: list[str], *, env: dict[str, str]) -> tuple[int, str]:
    """Execute one local probe; always a argv list, never a shell."""
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT,
            env=env,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _DependencyError("probe_timeout", f"{argv[0]} did not finish within {_PROBE_TIMEOUT:.0f}s") from exc
    except OSError as exc:
        raise _DependencyError("probe_failed", f"{argv[0]} could not be executed: {exc}") from exc
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    return proc.returncode, output


def _probe_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (_absolute(path), st.st_ino, st.st_size, st.st_mtime_ns)


def _forget_probe(path: Path | str) -> None:
    target = _absolute(path)
    for key in [key for key in _PROBE_CACHE if key[0] == target]:
        _PROBE_CACHE.pop(key, None)


def _probe_binary(path: Path, spec: _DependencySpec) -> _Probe:
    """Verify one executable's version and required subcommand capabilities."""
    signature = _probe_signature(path)
    if signature is None:
        return _Probe(False, None, None, f"probe_failed: {path} is not accessible")
    cache_key = (*signature, spec.name, spec.min_version)
    cached = _PROBE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        st = os.stat(path)
    except OSError as exc:
        return _Probe(False, None, None, f"probe_failed: {path} is not accessible: {exc}")
    if not stat.S_ISREG(st.st_mode) or not os.access(path, os.X_OK):
        return _probe_store(
            cache_key,
            _Probe(False, None, None, f"probe_failed: {path} is not an executable regular file"),
        )

    env = _probe_env(spec)
    try:
        code, output = _run_probe([_absolute(path), "--version"], env=env)
    except _DependencyError as exc:
        return _probe_store(cache_key, _Probe(False, None, None, f"{exc.code}: {exc.detail}"))
    version = _parse_version(output)
    if code != 0:
        first = output.splitlines()[0][:200] if output else f"exit {code}"
        return _probe_store(cache_key, _Probe(False, None, None, f"probe_failed: {path} --version failed: {first}"))
    if version is None:
        return _probe_store(
            cache_key, _Probe(False, None, None, f"probe_failed: {path} --version did not report a version")
        )
    version_match = _VERSION_RE.search(output)
    version_text = version_match.group(0) if version_match else _format_version(version)
    prerelease_at_minimum = bool(version_match and version_match.group(4) and version == spec.min_version)
    if version < spec.min_version or prerelease_at_minimum:
        issue = (
            f"incompatible_version: {path} reports {version_text}; "
            f"{spec.name} requires >= {_format_version(spec.min_version)} ({spec.capability_summary()})"
        )
        return _probe_store(cache_key, _Probe(False, version, version_text, issue))

    for command, flags in spec.required_capabilities:
        try:
            code, output = _run_probe([_absolute(path), command, "--help"], env=env)
        except _DependencyError as exc:
            return _probe_store(cache_key, _Probe(False, version, version_text, f"{exc.code}: {exc.detail}"))
        if code != 0:
            detail = output.splitlines()[0][:200] if output else f"exit {code}"
            issue = f"missing_capability: {path} {command} --help failed: {detail}"
            return _probe_store(cache_key, _Probe(False, version, version_text, issue))
        missing = [flag for flag in flags if flag not in output]
        if missing:
            issue = (
                f"missing_capability: {path} {version_text} does not support "
                f"{' '.join(missing)} in `{command} --help`"
            )
            return _probe_store(cache_key, _Probe(False, version, version_text, issue))

    return _probe_store(cache_key, _Probe(True, version, version_text, None))


def _probe_store(cache_key: tuple[str, int, int, int, str, tuple[int, ...]], probe: _Probe) -> _Probe:
    # Timeout, launch and capability failures can recover without a file change.
    # Cache only a successful probe or a deterministically old version.
    if not probe.ok and not (probe.issue or "").startswith("incompatible_version:"):
        return probe
    if len(_PROBE_CACHE) >= _PROBE_CACHE_LIMIT:
        _PROBE_CACHE.clear()
    _PROBE_CACHE[cache_key] = probe
    return probe


# ---------------------------------------------------------------------------
# Candidate discovery
# ---------------------------------------------------------------------------


def _candidate_paths(spec: _DependencySpec) -> list[Path]:
    """Ordered absolute candidates: PATH, user bin, package managers, Cargo, Corral."""
    seen: set[str] = set()
    ordered: list[Path] = []

    def add(raw: str | os.PathLike[str]) -> None:
        text = os.fspath(raw).strip()
        if not text:
            return
        candidate = _absolute(text)
        identity = os.path.realpath(candidate)
        if identity in seen:
            return
        seen.add(identity)
        ordered.append(Path(candidate))

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        add(os.path.join(entry, spec.command))
    add(_home() / ".local" / "bin" / spec.command)
    for base in _SYSTEM_BIN_DIRS:
        add(os.path.join(base, spec.command))
    add(_home() / ".linuxbrew" / "bin" / spec.command)
    add(_home() / ".cargo" / "bin" / spec.command)
    add(_managed_binary(spec))
    return ordered


def _is_executable_file(path: Path) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(path, os.X_OK)


def _inspect_candidates(spec: _DependencySpec) -> list[tuple[Path, _Probe]]:
    inspected: list[tuple[Path, _Probe]] = []
    for path in _candidate_paths(spec):
        if not _is_executable_file(path):
            continue
        inspected.append((path, _probe_binary(path, spec)))
    return inspected


def _highest_known_version(spec: _DependencySpec) -> tuple[tuple[int, ...], str] | None:
    best: tuple[tuple[int, ...], str] | None = None
    for _path, probe in _inspect_candidates(spec):
        if probe.version is None or probe.version_text is None:
            continue
        if best is None or probe.version > best[0]:
            best = (probe.version, probe.version_text)
    return best


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def check_dependency(name: str, *, minimum_version: str | None = None) -> dict[str, Any]:
    """Report whether ``name`` is usable locally. No network, no writes, no repair."""
    spec = _SPECS.get(name)
    if spec is None:
        return _result(name, ok=False, issue=_unknown_dependency_issue(name))
    try:
        spec = _requested_spec(spec, minimum_version)
    except _DependencyError as exc:
        return _result(name, ok=False, issue=f"{exc.code}: {exc.detail}")

    best: tuple[Path, _Probe] | None = None
    for path in _candidate_paths(spec):
        if not _is_executable_file(path):
            continue
        probe = _probe_binary(path, spec)
        if probe.ok:
            return _result(name, ok=True, path=str(path), version=probe.version_text)
        if best is None or (
            probe.version is not None and (best[1].version is None or probe.version > best[1].version)
        ):
            best = (path, probe)
    if best is None:
        return _result(name, ok=False, issue=_not_found_issue(spec))
    best_path, best_probe = best
    issue = best_probe.issue or f"probe_failed: {best_path} did not pass verification"
    return _result(name, ok=False, issue=issue)


def ensure_dependency(name: str, *, minimum_version: str | None = None) -> dict[str, Any]:
    """Return a usable ``name`` dependency, installing or updating it if needed.

    Never raises for operational failures: network, checksum, extraction,
    permission and concurrency problems come back as ``ok=False`` with a stable
    issue code so callers can degrade without blocking Corral's core features.
    """
    spec = _SPECS.get(name)
    if spec is None:
        return _result(name, ok=False, issue=_unknown_dependency_issue(name))
    try:
        spec = _requested_spec(spec, minimum_version)
    except _DependencyError as exc:
        return _result(name, ok=False, issue=f"{exc.code}: {exc.detail}")

    current = check_dependency(name, minimum_version=minimum_version)
    if current["ok"]:
        return current

    thread_lock = _thread_lock(name)
    if not thread_lock.acquire(timeout=_LOCK_TIMEOUT):
        return _result(
            name,
            ok=False,
            issue=f"repair_locked: another thread has been repairing {name} for over {_LOCK_TIMEOUT:.0f}s",
        )
    try:
        with _dependency_lock(name) as lock_state:
            if lock_state == "busy":
                return _result(
                    name,
                    ok=False,
                    issue=f"repair_locked: another Corral process is repairing {name} "
                    f"(waited {_LOCK_TIMEOUT:.0f}s on {_lock_path(name)})",
                )
            if lock_state == "unavailable":
                return _result(
                    name,
                    ok=False,
                    issue=f"lock_unavailable: cannot create the repair lock {_lock_path(name)}; "
                    "check directory ownership and permissions",
                )
            # Another process may have finished the same repair while we waited.
            current = check_dependency(name, minimum_version=minimum_version)
            if current["ok"]:
                return current
            try:
                return _repair(name, spec)
            except _DependencyError as exc:
                _record_failure(name, exc.code, exc.detail)
                return _result(name, ok=False, issue=f"{exc.code}: {exc.detail}")
            except Exception as exc:  # callers must never crash on repair
                detail = f"{type(exc).__name__}: {exc}"
                _record_failure(name, "internal_error", detail)
                return _result(name, ok=False, issue=f"internal_error: {detail}")
    finally:
        thread_lock.release()


# ---------------------------------------------------------------------------
# Repair orchestration
# ---------------------------------------------------------------------------


def _repair(name: str, spec: _DependencySpec) -> dict[str, Any]:
    state = _read_repair_state(name)
    next_retry = state.get("next_retry_at")
    now = _now()
    if isinstance(next_retry, (int, float)) and now < float(next_retry):
        wait = max(1, int(round(float(next_retry) - now)))
        code = str(state.get("code") or "unknown")
        return _result(
            name,
            ok=False,
            issue=f"repair_backoff: previous attempt failed ({code}); next automatic retry in {wait}s",
        )

    target_triple = _platform_target(spec)
    release = _fetch_release(spec)
    asset = _select_release_asset(spec, release, target_triple)
    if asset.version < spec.min_version:
        raise _DependencyError(
            "source_version_unsupported",
            f"latest official release {asset.version_text} is older than the required "
            f"{_format_version(spec.min_version)}",
        )
    existing = _highest_known_version(spec)
    if existing is not None and asset.version < existing[0]:
        raise _DependencyError(
            "downgrade_refused",
            f"installed {spec.name} {existing[1]} is newer than the latest official release "
            f"{asset.version_text}; refusing to downgrade",
        )

    target = _install_target(spec)
    payload = _download_asset(asset.url, max_bytes=_MAX_ASSET_BYTES, timeout=_ASSET_TIMEOUT)
    expected = asset.digest
    if expected is None:
        expected = _fetch_official_checksum(asset)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        raise _DependencyError(
            "checksum_mismatch",
            f"{asset.name}: expected sha256 {expected}, got {actual}",
        )

    stage_dir = _make_stage_dir(spec, target.parent)
    try:
        staged = _extract_payload(spec, payload, stage_dir)
        staged_probe = _probe_binary(staged, spec)
        if not staged_probe.ok:
            raise _DependencyError(
                "verify_failed",
                f"staged {spec.name} {asset.version_text} failed verification: {staged_probe.issue}",
            )
        if staged_probe.version != asset.version:
            raise _DependencyError(
                "verify_failed",
                f"staged binary reports {staged_probe.version_text or 'no version'}; "
                f"release advertises {asset.version_text}",
            )
        if existing is not None and staged_probe.version < existing[0]:
            raise _DependencyError(
                "downgrade_refused",
                f"staged {staged_probe.version_text} would downgrade the installed {existing[1]}",
            )
        _activate(spec, staged, target)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    final = check_dependency(name, minimum_version=_format_version(spec.min_version))
    if not final["ok"]:
        raise _DependencyError(
            "verify_failed",
            f"{target} did not pass the post-activation check: {final.get('issue') or 'unknown failure'}",
        )
    _clear_repair_state(name)
    final["repaired"] = True
    return final


def _unknown_dependency_issue(name: str) -> str:
    supported = ", ".join(SUPPORTED_DEPENDENCIES) or "none"
    return (
        f"unknown_dependency: {name!r} is not a trusted dependency (supported: {supported}); "
        "refusing to install from an unverified source"
    )


def _not_found_issue(spec: _DependencySpec) -> str:
    return (
        f"not_found: no executable {spec.command} on PATH, ~/.local/bin, Homebrew, Cargo "
        f"or {_managed_binary(spec).parent}"
    )


# ---------------------------------------------------------------------------
# Install target policy
# ---------------------------------------------------------------------------


def _install_target(spec: _DependencySpec) -> Path:
    """Pick the in-place user install when it is genuinely ours, else isolate."""
    user_binary = _home() / ".local" / "bin" / spec.command
    if _is_user_owned_install(user_binary):
        return user_binary
    return _managed_binary(spec)


def _is_user_owned_install(path: Path) -> bool:
    """True only for the user's own regular file under ``~/.local/bin``."""
    try:
        if path.is_symlink():
            return False
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if st.st_uid != os.geteuid():
        return False
    parent = path.parent
    try:
        parent_st = parent.stat()
    except OSError:
        return False
    if not stat.S_ISDIR(parent_st.st_mode):
        return False
    if parent_st.st_uid != os.geteuid():
        return False
    return os.access(parent, os.W_OK)


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


def _require_trusted_url(url: str, *, what: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise _DependencyError("release_lookup_failed", f"{what} has an invalid URL: {exc}") from exc
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in _TRUSTED_DOWNLOAD_HOSTS:
        raise _DependencyError("release_lookup_failed", f"{what} points outside the trusted GitHub hosts: {url}")
    return url


def _read_bounded(response: Any, *, max_bytes: int, what: str) -> bytes:
    declared = response.headers.get("Content-Length") if response.headers else None
    if declared:
        try:
            if int(declared) > max_bytes:
                raise _DependencyError(
                    "download_too_large",
                    f"{what} declares {declared} bytes, above the {max_bytes} byte limit",
                )
        except ValueError:
            pass
    buffer = bytearray()
    while True:
        chunk = response.read(262144)
        if not chunk:
            return bytes(buffer)
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise _DependencyError(
                "download_too_large",
                f"{what} exceeded the {max_bytes} byte limit",
            )


def _fetch_release(spec: _DependencySpec, *, timeout: float | None = None) -> dict[str, Any]:
    url = _RELEASE_API.format(repo=spec.repo)
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": _USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT if timeout is None else timeout) as response:
            payload = json.loads(_read_bounded(response, max_bytes=_MAX_METADATA_BYTES, what=url).decode("utf-8"))
    except _DependencyError:
        raise
    except urllib.error.HTTPError as exc:
        raise _DependencyError(
            "release_lookup_failed",
            f"{url} returned HTTP {exc.code}; GitHub may be rate-limiting unauthenticated requests",
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise _DependencyError("release_lookup_failed", f"{url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise _DependencyError("release_lookup_failed", f"{url} returned an unexpected payload")
    return payload


def _download_asset(url: str, *, max_bytes: int, timeout: float | None = None) -> bytes:
    _require_trusted_url(url, what="release asset")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/octet-stream"},
    )
    try:
        with urllib.request.urlopen(request, timeout=_ASSET_TIMEOUT if timeout is None else timeout) as response:
            return _read_bounded(response, max_bytes=max_bytes, what=url)
    except _DependencyError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise _DependencyError("download_failed", f"{url}: {exc}") from exc


def _fetch_official_checksum(asset: _ReleaseAsset) -> str:
    if not asset.checksum_url:
        raise _DependencyError(
            "checksum_unavailable",
            f"release asset {asset.name} has no sha256 digest and no official .sha256 companion",
        )
    text = _download_asset(asset.checksum_url, max_bytes=_MAX_CHECKSUM_BYTES, timeout=_HTTP_TIMEOUT)
    digest = _parse_checksum(text.decode("utf-8", errors="replace"))
    if digest is None:
        raise _DependencyError("checksum_unavailable", f"official checksum for {asset.name} has no sha256 digest")
    return digest


def _parse_checksum(text: str) -> str | None:
    match = _SHA256_RE.search(text or "")
    return match.group(1).lower() if match else None


# ---------------------------------------------------------------------------
# Release asset selection
# ---------------------------------------------------------------------------


def _platform_target(spec: _DependencySpec) -> str:
    system = platform.system()
    machine = platform.machine().strip().lower()
    target = _PLATFORM_TARGETS.get((system, machine))
    if target is None:
        supported = ", ".join(f"{name}/{arch}" for name, arch in _PLATFORM_TARGETS)
        raise _DependencyError(
            "unsupported_platform",
            f"{spec.name} has no verified prebuilt binary for {system}/{machine or 'unknown'} "
            f"(supported: {supported})",
        )
    return target


def _select_release_asset(spec: _DependencySpec, release: dict[str, Any], target_triple: str) -> _ReleaseAsset:
    if release.get("draft") or release.get("prerelease"):
        raise _DependencyError("release_lookup_failed", f"latest {spec.repo} release is a draft or pre-release")
    tag = str(release.get("tag_name") or "").strip()
    version = _parse_version(tag)
    if not tag or version is None:
        raise _DependencyError("release_lookup_failed", f"latest {spec.repo} release has no parsable tag: {tag!r}")
    version_text = _format_version(version)

    names = {
        f"{spec.command}-{tag}-{target_triple}.tar.gz",
        f"{spec.command}-v{version_text}-{target_triple}.tar.gz",
    }
    assets = [item for item in release.get("assets") or [] if isinstance(item, dict)]
    asset = next((item for item in assets if str(item.get("name") or "") in names), None)
    if asset is None:
        raise _DependencyError(
            "asset_missing",
            f"release {tag} has no prebuilt artifact for {target_triple} (expected {sorted(names)[0]})",
        )
    name = str(asset.get("name") or "")
    url = _require_trusted_url(str(asset.get("browser_download_url") or "").strip(), what=f"asset {name}")
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0 or size > _MAX_ASSET_BYTES:
        raise _DependencyError(
            "asset_missing",
            f"asset {name} has an unusable size ({size} bytes; limit {_MAX_ASSET_BYTES})",
        )

    checksum_url = None
    if _asset_digest(asset) is None:
        companion_name = f"{name}.sha256"
        companion = next((item for item in assets if str(item.get("name") or "") == companion_name), None)
        if companion is not None:
            companion_url = str(companion.get("browser_download_url") or "").strip()
            if companion_url:
                checksum_url = _require_trusted_url(companion_url, what=f"asset {companion_name}")

    return _ReleaseAsset(
        version=version,
        version_text=version_text,
        name=name,
        url=url,
        size=size,
        digest=_asset_digest(asset),
        checksum_url=checksum_url,
    )


def _asset_digest(asset: dict[str, Any]) -> str | None:
    """Extract ``sha256:<hex>`` from a GitHub release asset entry."""
    raw = str(asset.get("digest") or "").strip().lower()
    prefix = "sha256:"
    if not raw.startswith(prefix):
        return None
    digest = raw[len(prefix) :]
    return digest if _SHA256_RE.fullmatch(digest) else None


# ---------------------------------------------------------------------------
# Staging and activation
# ---------------------------------------------------------------------------


def _make_stage_dir(spec: _DependencySpec, parent: Path) -> Path:
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The user bin may contain unrelated paths with the same prefix.
        if parent == _managed_binary(spec).parent:
            _clean_stale_artifacts(spec, parent)
        return Path(tempfile.mkdtemp(prefix=f".{spec.name}-stage-", dir=str(parent)))
    except OSError as exc:
        raise _DependencyError("install_failed", f"cannot create a staging directory in {parent}: {exc}") from exc


def _clean_stale_artifacts(spec: _DependencySpec, directory: Path) -> None:
    """Remove staging directories left behind by a crashed repair.

    Backups are deliberately kept: after a failed rollback one may be the last
    copy of the previous binary, so it is never deleted automatically.
    """
    cutoff = _now() - _STALE_ARTIFACT_SECONDS
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(f".{spec.name}-stage-"):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)


def _extract_payload(spec: _DependencySpec, payload: bytes, stage_dir: Path) -> Path:
    """Extract exactly one regular ``subswap``-style binary from a trusted archive."""
    try:
        archive = tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise _DependencyError("extract_failed", f"published artifact is not a readable .tar.gz: {exc}") from exc
    with archive:
        try:
            members = archive.getmembers()
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise _DependencyError("extract_failed", f"published artifact cannot be listed: {exc}") from exc
        if len(members) > _MAX_ARCHIVE_MEMBERS:
            raise _DependencyError("extract_failed", f"archive has {len(members)} entries, above the allowed limit")
        unpacked = 0
        candidates: list[tarfile.TarInfo] = []
        for member in members:
            name = member.name
            parts = Path(name).parts
            if os.path.isabs(name) or ".." in parts:
                raise _DependencyError("extract_failed", f"archive entry escapes the extraction root: {name!r}")
            if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                raise _DependencyError("extract_failed", f"archive contains an unsupported entry type: {name!r}")
            if member.isdir():
                continue
            if not member.isreg():
                raise _DependencyError("extract_failed", f"archive contains an unsupported entry: {name!r}")
            unpacked += max(0, member.size)
            if unpacked > _MAX_ARCHIVE_UNPACKED:
                raise _DependencyError("extract_failed", "archive expands beyond the allowed size")
            if Path(name).name != spec.command:
                continue
            if member.size <= 0 or member.size > _MAX_EXTRACTED_BYTES:
                raise _DependencyError(
                    "extract_failed",
                    f"archive binary {name!r} has an unusable size ({member.size} bytes)",
                )
            candidates.append(member)
        if len(candidates) != 1:
            raise _DependencyError(
                "extract_failed",
                f"archive must contain exactly one {spec.command} binary, found {len(candidates)}",
            )
        member = candidates[0]
        handle = archive.extractfile(member)
        if handle is None:
            raise _DependencyError("extract_failed", f"archive binary {member.name!r} cannot be read")
        try:
            data = handle.read(_MAX_EXTRACTED_BYTES + 1)
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise _DependencyError("extract_failed", f"archive binary {member.name!r} is truncated: {exc}") from exc
        if len(data) != member.size:
            raise _DependencyError(
                "extract_failed",
                f"archive binary {member.name!r} size mismatch ({len(data)} != {member.size})",
            )

    destination = stage_dir / spec.command
    try:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(destination, 0o755)
    except OSError as exc:
        raise _DependencyError("extract_failed", f"cannot write staged binary {destination}: {exc}") from exc
    return destination


def _activate(spec: _DependencySpec, staged: Path, target: Path) -> None:
    """Atomically replace ``target`` and restore the previous binary on failure."""
    backup: Path | None = None
    keep_backup = False
    if os.path.lexists(target):
        backup = target.with_name(f".{target.name}.backup.{os.getpid()}.{os.urandom(4).hex()}")
        try:
            shutil.copy2(target, backup, follow_symlinks=False)
        except OSError as exc:
            raise _DependencyError("install_failed", f"cannot back up the existing {target}: {exc}") from exc
    try:
        try:
            _atomic_replace(staged, target)
        except OSError as exc:
            raise _DependencyError("install_failed", f"cannot activate {target}: {exc}") from exc
        _forget_probe(target)
        probe = _probe_binary(target, spec)
        if not probe.ok:
            rollback_error = _rollback(target, backup)
            detail = f"activated {target} failed verification ({probe.issue}); previous binary restored"
            if rollback_error:
                # The backup is the last copy of the previous binary; never delete it.
                keep_backup = True
                detail = f"activated {target} failed verification ({probe.issue}); {rollback_error}"
            raise _DependencyError("verify_failed", detail)
    finally:
        if backup is not None and not keep_backup:
            try:
                backup.unlink()
            except OSError:
                pass


def _rollback(target: Path, backup: Path | None) -> str | None:
    try:
        if backup is not None and backup.exists():
            os.replace(backup, target)
        else:
            target.unlink(missing_ok=True)
    except OSError as exc:
        return f"and the previous binary could not be restored: {exc}"
    _forget_probe(target)
    return None


def _atomic_replace(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
    """Single seam for the atomic replacement so tests can simulate failures."""
    os.replace(source, destination)


# ---------------------------------------------------------------------------
# Repair backoff state
# ---------------------------------------------------------------------------


def _state_path(name: str) -> Path:
    return _managed_dir() / f".{name}.repair.json"


def _read_repair_state(name: str) -> dict[str, Any]:
    try:
        payload = json.loads(_state_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_repair_state(name: str, state: dict[str, Any]) -> None:
    path = _state_path(name)
    temp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.chmod(temp, 0o600)
        _atomic_replace(temp, path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass


def _record_failure(name: str, code: str, detail: str) -> None:
    state = _read_repair_state(name)
    try:
        attempts = int(state.get("attempts") or 0) + 1
    except (TypeError, ValueError):
        attempts = 1
    delay = _BACKOFF_SECONDS[min(attempts - 1, len(_BACKOFF_SECONDS) - 1)]
    now = _now()
    _write_repair_state(
        name,
        {
            "attempts": attempts,
            "code": code,
            "detail": detail[:400],
            "failed_at": now,
            "next_retry_at": now + delay,
        },
    )


def _clear_repair_state(name: str) -> None:
    try:
        _state_path(name).unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Single-flight
# ---------------------------------------------------------------------------


def _thread_lock(name: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[name] = lock
        return lock


def _lock_path(name: str) -> Path:
    return _managed_dir() / f".{name}.lock"


@contextmanager
def _dependency_lock(name: str, *, timeout: float | None = None) -> Iterator[str | None]:
    """Process-wide repair lock.

    Yields ``None`` when the lock is held, ``"busy"`` when another process keeps
    it past the timeout, and ``"unavailable"`` when the lock file cannot be
    created or opened (read-only or foreign-owned config directory).
    """
    wait = _LOCK_TIMEOUT if timeout is None else timeout
    path = _lock_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        yield "unavailable"
        return
    if fcntl is None:  # pragma: no cover - Windows is not a supported target
        try:
            yield None
        finally:
            os.close(fd)
        return
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(_LOCK_POLL_SECONDS)
            except OSError:
                break
        yield None if acquired else "busy"
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)
