"""Isolated tests for trusted external dependency checks and automatic repair.

Every test runs against a throw-away ``HOME``/``XDG_CONFIG_HOME``/``PATH`` and
never contacts GitHub, never executes the developer's real ``subswap`` and never
touches the user's accounts or credentials.

Platform coverage: the artifact-selection and extraction logic is exercised for
macOS arm64/x86_64 and Linux x86_64/aarch64 mapping; unsupported platforms
(Windows, unknown architectures) are asserted to fail before any network call.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from corral import external_dependencies as ed

NEW_VERSION = "1.17.2"
MACOS_ARM64_TARGET = "aarch64-apple-darwin"
RESULT_KEYS = {"name", "ok", "path", "version", "issue", "repaired"}


def _fake_binary(version: str = NEW_VERSION, *, json_flag: bool = True, no_metrics: bool = True) -> str:
    lines = [
        "#!/bin/sh",
        'if [ "$1" = "--version" ]; then',
        f'  echo "subswap {version}"',
        "  exit 0",
        "fi",
        'if [ "$1" = "status" ] && [ "$2" = "--help" ]; then',
        '  echo "Usage: subswap status [OPTIONS]"',
    ]
    if json_flag:
        lines.append('  echo "      --json  Emit JSON"')
    if no_metrics:
        lines.append('  echo "      --no-metrics  Omit metrics"')
    lines.extend(["  exit 0", "fi", 'echo "unexpected arguments" >&2', "exit 2"])
    return "\n".join(lines) + "\n"


def _archive(script: str, *, extras: bool = True) -> bytes:
    """Build a release-shaped .tar.gz (directory + binary + optional extra files)."""
    buffer = io.BytesIO()
    root = f"subswap-v{NEW_VERSION}-{MACOS_ARM64_TARGET}"
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        directory = tarfile.TarInfo(root)
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        archive.addfile(directory)
        data = script.encode()
        binary = tarfile.TarInfo(f"{root}/subswap")
        binary.size = len(data)
        binary.mode = 0o755
        archive.addfile(binary, io.BytesIO(data))
        if extras:
            for name, body in (("LICENSE", b"license\n"), ("README.md", b"readme\n"), ("subswapd", b"#!/bin/sh\n")):
                extra = tarfile.TarInfo(f"{root}/{name}")
                extra.size = len(body)
                extra.mode = 0o644
                archive.addfile(extra, io.BytesIO(body))
    return buffer.getvalue()


def _raw_archive(entries: list[tarfile.TarInfo], payloads: list[bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for info, body in zip(entries, payloads, strict=True):
            archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def _release_payload(
    *,
    version: str = NEW_VERSION,
    target: str = MACOS_ARM64_TARGET,
    digest: str | None = None,
    checksum_text: str | None = None,
    size: int = 4096,
) -> dict:
    name = f"subswap-v{version}-{target}.tar.gz"
    asset = {
        "name": name,
        "size": size,
        "browser_download_url": f"https://github.com/x0c/subswap/releases/download/v{version}/{name}",
    }
    if digest is not None:
        asset["digest"] = f"sha256:{digest}"
    assets = [asset]
    if checksum_text is not None:
        checksum_name = f"{name}.sha256"
        assets.append(
            {
                "name": checksum_name,
                "size": len(checksum_text),
                "browser_download_url": (
                    f"https://github.com/x0c/subswap/releases/download/v{version}/{checksum_name}"
                ),
            }
        )
    return {"tag_name": f"v{version}", "draft": False, "prerelease": False, "assets": assets}


class _StubResponse:
    def __init__(self, body: bytes, *, declared: str | None = None) -> None:
        self._body = body
        self._offset = 0
        self.headers = {} if declared is None else {"Content-Length": declared}

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._body) - self._offset
        chunk = self._body[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


class ExternalDependencyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.xdg = self.root / "config"
        env = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg), "PATH": str(self.bin_dir)}
        env_patch = mock.patch.dict(os.environ, env, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._patch(ed, "_SYSTEM_BIN_DIRS", ())
        self._use_platform()
        ed._PROBE_CACHE.clear()
        self.addCleanup(ed._PROBE_CACHE.clear)

    # -- helpers ---------------------------------------------------------

    def _patch(self, target: object, attribute: str, value: object) -> object:
        patcher = mock.patch.object(target, attribute, value)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _clear_backoff(self) -> None:
        path = self.xdg / "corral" / "dependencies" / ".subswap.repair.json"
        try:
            path.unlink()
        except OSError:
            pass

    def _use_platform(self, system: str = "Darwin", machine: str = "arm64") -> None:
        self._patch(ed.platform, "system", mock.Mock(return_value=system))
        self._patch(ed.platform, "machine", mock.Mock(return_value=machine))

    def _write_binary(self, path: Path, script: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _patch_release(self, payload: dict) -> mock.Mock:
        return self._patch(ed, "_fetch_release", mock.Mock(return_value=payload))  # type: ignore[return-value]

    def _patch_download(self, payload: bytes, *, checksum: str | None = None) -> list[str]:
        calls: list[str] = []

        def download(url: str, *, max_bytes: int, timeout: float | None = None) -> bytes:
            calls.append(url)
            if checksum is not None and url.endswith(".sha256"):
                return checksum.encode("utf-8")
            return payload

        self._patch(ed, "_download_asset", mock.Mock(side_effect=download))
        return calls

    def _download_archive(self, script: str = "") -> tuple[bytes, dict]:
        archive = _archive(script or _fake_binary())
        release = _release_payload(digest=hashlib.sha256(archive).hexdigest())
        return archive, release

    def _managed_binary(self) -> Path:
        return self.xdg / "corral" / "dependencies" / "subswap" / "subswap"

    def _user_binary(self) -> Path:
        return self.home / ".local" / "bin" / "subswap"

    # -- allowlist and platform gates ------------------------------------

    def test_unknown_dependency_is_refused_without_network(self) -> None:
        network = self._patch(ed, "_fetch_release", mock.Mock(side_effect=AssertionError("no network")))
        for name in ("../../evil", "subswap-ng", "", "Subswap"):
            with self.subTest(name=name):
                for call in (ed.check_dependency, ed.ensure_dependency):
                    result = call(name)
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["issue"].startswith("unknown_dependency:"))
                    self.assertIsNone(result["path"])
                    self.assertIsNone(result["version"])
                    self.assertFalse(result["repaired"])
                    self.assertEqual(set(result), RESULT_KEYS)
        network.assert_not_called()
        self.assertFalse(self.xdg.exists())

    def test_unsupported_platform_fails_before_release_lookup(self) -> None:
        network = self._patch(ed, "_fetch_release", mock.Mock(side_effect=AssertionError("no network")))
        for system, machine in (("Windows", "AMD64"), ("Darwin", "ppc64"), ("Linux", "riscv64")):
            with self.subTest(system=system, machine=machine):
                self._clear_backoff()
                self._use_platform(system, machine)
                result = ed.ensure_dependency("subswap")
                self.assertFalse(result["ok"])
                self.assertTrue(result["issue"].startswith("unsupported_platform:"))
                self.assertIsNone(result["path"])
        network.assert_not_called()

    def test_platform_target_mapping(self) -> None:
        cases = {
            ("Darwin", "arm64"): "aarch64-apple-darwin",
            ("Darwin", "x86_64"): "x86_64-apple-darwin",
            ("Linux", "arm64"): "aarch64-unknown-linux-gnu",
            ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
        }
        spec = ed._SPECS["subswap"]
        for (system, machine), expected in cases.items():
            with self.subTest(system=system, machine=machine):
                self._use_platform(system, machine)
                self.assertEqual(ed._platform_target(spec), expected)

    # -- local checks ----------------------------------------------------

    def test_transient_probe_failure_is_not_cached(self) -> None:
        binary = self._write_binary(self.bin_dir / "subswap", _fake_binary())
        real_run = ed._run_probe
        calls = 0

        def transient(argv: list[str], *, env: dict[str, str]) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ed._DependencyError("probe_timeout", "temporary timeout")
            return real_run(argv, env=env)

        with mock.patch.object(ed, "_run_probe", side_effect=transient):
            self.assertFalse(ed.check_dependency("subswap")["ok"])
            recovered = ed.check_dependency("subswap")
        self.assertTrue(recovered["ok"])
        self.assertEqual(recovered["path"], str(binary))

    def test_prerelease_at_minimum_is_incompatible(self) -> None:
        self._write_binary(self.bin_dir / "subswap", _fake_binary("1.16.5-rc1"))
        result = ed.check_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertIn("incompatible_version", result["issue"])

    def test_plugin_higher_minimum_forces_verified_update(self) -> None:
        self._write_binary(self.bin_dir / "subswap", _fake_binary("1.17.1"))
        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)
        self.assertTrue(ed.check_dependency("subswap")["ok"])
        self.assertFalse(ed.check_dependency("subswap", minimum_version="1.17.2")["ok"])
        result = ed.ensure_dependency("subswap", minimum_version="1.17.2")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["version"], "1.17.2")
        self.assertTrue(result["repaired"])

    def test_compatible_installation_skips_network_and_writes(self) -> None:
        binary = self._write_binary(self.bin_dir / "subswap", _fake_binary())
        network = self._patch(ed, "_fetch_release", mock.Mock(side_effect=AssertionError("no network")))
        download = self._patch(ed, "_download_asset", mock.Mock(side_effect=AssertionError("no download")))

        checked = ed.check_dependency("subswap")
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["path"], str(binary))
        self.assertEqual(checked["version"], NEW_VERSION)
        self.assertIsNone(checked["issue"])
        self.assertFalse(checked["repaired"])

        ensured = ed.ensure_dependency("subswap")
        self.assertTrue(ensured["ok"])
        self.assertEqual(ensured["path"], str(binary))
        self.assertFalse(ensured["repaired"])
        self.assertFalse(self.xdg.exists())
        network.assert_not_called()
        download.assert_not_called()

    def test_missing_dependency_is_reported_locally(self) -> None:
        result = ed.check_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("not_found:"))
        self.assertIsNone(result["path"])
        self.assertFalse(self.xdg.exists())

    def test_old_version_is_reported_as_incompatible(self) -> None:
        binary = self._write_binary(self.bin_dir / "subswap", _fake_binary("1.15.1"))
        result = ed.check_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("incompatible_version:"))
        self.assertIn(str(binary), result["issue"])
        self.assertIn("1.16.5", result["issue"])
        self.assertIn("status --json --no-metrics", result["issue"])

    def test_missing_capability_is_reported_for_current_version(self) -> None:
        self._write_binary(self.bin_dir / "subswap", _fake_binary("1.16.5", no_metrics=False))
        result = ed.check_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("missing_capability:"))
        self.assertIn("--no-metrics", result["issue"])

    def test_path_shadow_returns_the_compatible_absolute_path(self) -> None:
        old = self._write_binary(self.bin_dir / "subswap", _fake_binary("1.15.1"))
        second = self.root / "second-bin"
        compatible = self._write_binary(second / "subswap", _fake_binary("1.16.5"))
        os.environ["PATH"] = os.pathsep.join([str(self.bin_dir), str(second)])
        network = self._patch(ed, "_fetch_release", mock.Mock(side_effect=AssertionError("no network")))

        checked = ed.check_dependency("subswap")
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["path"], str(compatible))
        self.assertNotEqual(checked["path"], str(old))
        ensured = ed.ensure_dependency("subswap")
        self.assertEqual(ensured["path"], str(compatible))
        self.assertFalse(ensured["repaired"])
        network.assert_not_called()

    def test_user_install_wins_over_shadowing_old_path_entry(self) -> None:
        self._write_binary(self.bin_dir / "subswap", _fake_binary("1.15.1"))
        compatible = self._write_binary(self._user_binary(), _fake_binary("1.16.5"))
        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"])
        self.assertEqual(result["path"], str(compatible))
        self.assertFalse(result["repaired"])

    def test_probe_uses_no_shell_and_disables_daemon(self) -> None:
        binary = self._write_binary(self.bin_dir / "subswap", _fake_binary())
        real_run = subprocess.run
        calls: list[tuple[list[str], dict[str, object]]] = []

        def recording_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((argv, kwargs))
            return real_run(argv, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(ed.subprocess, "run", side_effect=recording_run):
            self.assertTrue(ed.check_dependency("subswap")["ok"])
        self.assertTrue(calls)
        for argv, kwargs in calls:
            self.assertIsInstance(argv, list)
            self.assertEqual(argv[0], str(binary))
            self.assertFalse(kwargs.get("shell", False))
            env = kwargs.get("env")
            self.assertIsInstance(env, dict)
            self.assertEqual(env["SUBSWAP_NO_DAEMON"], "1")

    # -- automatic repair ------------------------------------------------

    def test_missing_dependency_installs_isolated_copy(self) -> None:
        archive, release = self._download_archive()
        self._patch_release(release)
        calls = self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["repaired"])
        self.assertEqual(result["version"], NEW_VERSION)
        self.assertIsNone(result["issue"])
        target = self._managed_binary()
        self.assertEqual(result["path"], str(target))
        self.assertTrue(os.access(target, stat.S_IXUSR))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        self.assertEqual(target.read_text(encoding="utf-8"), _fake_binary())
        self.assertFalse(self._user_binary().parent.exists())
        self.assertEqual(sorted(os.listdir(target.parent)), ["subswap"])
        self.assertEqual(len(calls), 1)

        # A later check must keep returning the working absolute path.
        self.assertEqual(ed.check_dependency("subswap")["path"], str(target))

    def test_old_user_local_bin_install_is_upgraded_in_place(self) -> None:
        old_script = _fake_binary("1.15.1")
        user_binary = self._write_binary(self._user_binary(), old_script)
        os.environ["PATH"] = os.pathsep.join([str(self.bin_dir), str(user_binary.parent)])
        self.assertFalse(ed.check_dependency("subswap")["ok"])

        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["repaired"])
        self.assertEqual(result["path"], str(user_binary))
        self.assertEqual(user_binary.read_text(encoding="utf-8"), _fake_binary())
        self.assertEqual(stat.S_IMODE(user_binary.stat().st_mode), 0o755)
        self.assertEqual(os.listdir(user_binary.parent), ["subswap"])
        self.assertFalse(self._managed_binary().exists())
        self.assertEqual(ed.check_dependency("subswap")["version"], NEW_VERSION)

    def test_package_manager_install_is_never_overwritten(self) -> None:
        homebrew_bin = self.root / "homebrew" / "bin"
        homebrew = self._write_binary(homebrew_bin / "subswap", _fake_binary("1.15.1"))
        cargo = self._write_binary(self.home / ".cargo" / "bin" / "subswap", _fake_binary("1.15.1"))
        self._patch(ed, "_SYSTEM_BIN_DIRS", (str(homebrew_bin),))
        os.environ["PATH"] = os.pathsep.join([str(homebrew_bin), str(self.bin_dir)])
        homebrew_before = homebrew.read_bytes()
        cargo_before = cargo.read_bytes()

        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["repaired"])
        self.assertEqual(result["path"], str(self._managed_binary()))
        self.assertEqual(homebrew.read_bytes(), homebrew_before)
        self.assertEqual(cargo.read_bytes(), cargo_before)
        self.assertEqual(ed.check_dependency("subswap")["path"], str(self._managed_binary()))

    def test_official_checksum_asset_verifies_when_api_digest_is_absent(self) -> None:
        script = _fake_binary()
        archive = _archive(script)
        checksum_text = f"{hashlib.sha256(archive).hexdigest()}  subswap-v{NEW_VERSION}-{MACOS_ARM64_TARGET}.tar.gz\n"
        release = _release_payload(checksum_text=checksum_text)
        self._patch_release(release)
        calls = self._patch_download(archive, checksum=checksum_text)

        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].endswith(".tar.gz"))
        self.assertTrue(calls[1].endswith(".tar.gz.sha256"))

    def test_checksum_mismatch_leaves_old_binary_intact(self) -> None:
        old_script = _fake_binary("1.15.1")
        user_binary = self._write_binary(self._user_binary(), old_script)
        archive = _archive(_fake_binary())
        release = _release_payload(digest="0" * 64)
        self._patch_release(release)
        calls = self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("checksum_mismatch:"))
        self.assertFalse(result["repaired"])
        self.assertEqual(user_binary.read_text(encoding="utf-8"), old_script)
        self.assertEqual(os.listdir(user_binary.parent), ["subswap"])
        self.assertEqual(len(calls), 1)

    def test_checksum_unavailable_is_refused(self) -> None:
        archive = _archive(_fake_binary())
        release = _release_payload(digest=None)
        self._patch_release(release)
        self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("checksum_unavailable:"))
        self.assertFalse(self._managed_binary().exists())

    def test_downgrade_is_refused_before_download(self) -> None:
        newer_script = _fake_binary("1.18.0", no_metrics=False)
        user_binary = self._write_binary(self._user_binary(), newer_script)
        self._patch(ed, "_SYSTEM_BIN_DIRS", ())
        archive, release = self._download_archive()
        self._patch_release(release)
        calls = self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("downgrade_refused:"))
        self.assertIn("1.18.0", result["issue"])
        self.assertEqual(user_binary.read_text(encoding="utf-8"), newer_script)
        self.assertEqual(calls, [])

    def test_activation_failure_keeps_previous_binary(self) -> None:
        old_script = _fake_binary("1.15.1")
        user_binary = self._write_binary(self._user_binary(), old_script)
        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)

        real_replace = ed._atomic_replace

        def flaky_replace(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
            if os.path.basename(os.fspath(destination)) == "subswap":
                raise OSError("simulated activation failure")
            real_replace(source, destination)

        self._patch(ed, "_atomic_replace", mock.Mock(side_effect=flaky_replace))

        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("install_failed:"))
        self.assertEqual(user_binary.read_text(encoding="utf-8"), old_script)
        self.assertEqual(os.listdir(user_binary.parent), ["subswap"])
        self.assertFalse(ed.check_dependency("subswap")["ok"])

    def test_user_bin_paths_are_not_cleaned_by_repair(self) -> None:
        self._write_binary(self._user_binary(), _fake_binary("1.15.1"))
        local_bin = self._user_binary().parent
        stale_stage = local_bin / ".subswap-stage-old"
        stale_stage.mkdir()
        # A backup may be the last copy of the previous binary after a failed
        # rollback, so it must never be deleted automatically.
        stale_backup = local_bin / ".subswap.backup.999.deadbeef"
        stale_backup.write_text("old backup", encoding="utf-8")
        fresh_stage = local_bin / ".subswap-stage-live"
        fresh_stage.mkdir()
        old_time = time.time() - 2 * 24 * 3600
        for path in (stale_stage, stale_backup):
            os.utime(path, (old_time, old_time))

        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertTrue(stale_stage.exists())
        self.assertTrue(stale_backup.exists())
        self.assertTrue(fresh_stage.exists())

    def test_managed_stale_staging_is_cleaned(self) -> None:
        parent = self._managed_binary().parent
        stale = parent / ".subswap-stage-old"
        stale.mkdir(parents=True)
        old_time = time.time() - 2 * 24 * 3600
        os.utime(stale, (old_time, old_time))
        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)
        self.assertTrue(ed.ensure_dependency("subswap")["ok"])
        self.assertFalse(stale.exists())

    def test_backoff_bounds_repeated_failures(self) -> None:
        clock = [1_000.0]
        self._patch(ed, "_now", mock.Mock(side_effect=lambda: clock[0]))
        self._write_binary(self._user_binary(), _fake_binary("1.15.1"))
        archive = _archive(_fake_binary())
        self._patch_release(_release_payload(digest="0" * 64))
        calls = self._patch_download(archive)

        first = ed.ensure_dependency("subswap")
        self.assertTrue(first["issue"].startswith("checksum_mismatch:"))
        self.assertEqual(len(calls), 1)

        second = ed.ensure_dependency("subswap")
        self.assertFalse(second["ok"])
        self.assertTrue(second["issue"].startswith("repair_backoff:"))
        self.assertIn("checksum_mismatch", second["issue"])
        self.assertEqual(len(calls), 1)
        state = json.loads((self.xdg / "corral" / "dependencies" / ".subswap.repair.json").read_text("utf-8"))
        self.assertEqual(state["attempts"], 1)

        clock[0] += 100_000
        third = ed.ensure_dependency("subswap")
        self.assertTrue(third["issue"].startswith("checksum_mismatch:"))
        self.assertEqual(len(calls), 2)

    def test_successful_repair_clears_backoff_state(self) -> None:
        clock = [1_000.0]
        self._patch(ed, "_now", mock.Mock(side_effect=lambda: clock[0]))
        self._write_binary(self._user_binary(), _fake_binary("1.15.1"))
        state_file = self.xdg / "corral" / "dependencies" / ".subswap.repair.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text(json.dumps({"attempts": 3, "next_retry_at": clock[0] - 1}), encoding="utf-8")

        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["repaired"])
        self.assertFalse(state_file.exists())

    def test_concurrent_repairs_share_one_download(self) -> None:
        archive, release = self._download_archive()
        self._patch_release(release)

        lock = threading.Lock()
        calls: list[str] = []

        def slow_download(url: str, *, max_bytes: int, timeout: float | None = None) -> bytes:
            with lock:
                calls.append(url)
            time.sleep(0.3)
            return archive

        self._patch(ed, "_download_asset", mock.Mock(side_effect=slow_download))

        results: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                results.append(ed.ensure_dependency("subswap"))
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(item["ok"] for item in results), results)
        self.assertEqual(sum(1 for item in results if item["repaired"]), 1)
        self.assertEqual(len(calls), 1)
        self.assertTrue(self._managed_binary().exists())

    def test_second_process_waits_on_the_shared_lock(self) -> None:
        source_root = Path(ed.__file__).resolve().parents[1]
        marker = self.root / "locked.marker"
        script = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(source_root)!r})\n"
            "from corral import external_dependencies as ed\n"
            "with ed._dependency_lock('subswap') as lock_state:\n"
            f"    open({str(marker)!r}, 'w').write('locked' if lock_state is None else lock_state)\n"
            "    time.sleep(30)\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )
        self.addCleanup(self._stop_process, process)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.02)
        if not marker.exists():
            self._stop_process(process)
            self.fail(f"child never acquired the dependency lock: {process.stderr.read() if process.stderr else ''}")
        self.assertEqual(marker.read_text("utf-8"), "locked")

        network = self._patch(ed, "_fetch_release", mock.Mock(side_effect=AssertionError("no network")))
        self._patch(ed, "_LOCK_TIMEOUT", 0.4)
        self._patch(ed, "_LOCK_POLL_SECONDS", 0.02)
        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("repair_locked:"))
        network.assert_not_called()

    @staticmethod
    def _stop_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            process.kill()
            process.wait(timeout=10)
        if process.stderr is not None:
            process.stderr.close()

    def test_lock_file_creation_failure_is_reported(self) -> None:
        if os.geteuid() == 0:  # pragma: no cover - root bypasses directory permissions
            self.skipTest("root can create lock files in an unwritable directory")
        dependencies = self.xdg / "corral" / "dependencies"
        dependencies.mkdir(parents=True)
        os.chmod(dependencies, 0o500)
        self.addCleanup(os.chmod, dependencies, 0o700)
        self._write_binary(self._user_binary(), _fake_binary("1.15.1"))

        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("lock_unavailable:"), result["issue"])

    # -- artifact safety -------------------------------------------------

    def test_extraction_rejects_unsafe_archives(self) -> None:
        script = _fake_binary().encode()
        escaping = tarfile.TarInfo("../subswap")
        escaping.size = len(script)
        escaping.mode = 0o755
        absolute = tarfile.TarInfo("/tmp/subswap")
        absolute.size = len(script)
        absolute.mode = 0o755
        symlink = tarfile.TarInfo("subswap")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "/etc/passwd"

        cases = {
            "escaping": _raw_archive([escaping], [script]),
            "absolute": _raw_archive([absolute], [script]),
            "symlink": _raw_archive([symlink], [b""]),
        }
        for name, unsafe in cases.items():
            with self.subTest(archive=name):
                self._clear_backoff()
                self._patch_release(_release_payload(digest=hashlib.sha256(unsafe).hexdigest()))
                self._patch(ed, "_download_asset", mock.Mock(return_value=unsafe))
                result = ed.ensure_dependency("subswap")
                self.assertFalse(result["ok"])
                self.assertTrue(result["issue"].startswith("extract_failed:"), result["issue"])
                self.assertFalse(self._managed_binary().exists())
                self.assertEqual(os.listdir(self._managed_binary().parent), [])

    def test_archive_binary_version_must_match_release(self) -> None:
        archive = _archive(_fake_binary("1.17.1"))
        self._patch_release(_release_payload(digest=hashlib.sha256(archive).hexdigest()))
        self._patch_download(archive)
        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertIn("release advertises 1.17.2", result["issue"])
        self.assertFalse(self._managed_binary().exists())

    def test_archive_without_the_dependency_binary_is_rejected(self) -> None:
        body = b"not the binary\n"
        only_extra = tarfile.TarInfo("subswap-v1.17.2-aarch64-apple-darwin/LICENSE")
        only_extra.size = len(body)
        only_extra.mode = 0o644
        archive = _raw_archive([only_extra], [body])
        self._patch_release(_release_payload(digest=hashlib.sha256(archive).hexdigest()))
        self._patch_download(archive)

        result = ed.ensure_dependency("subswap")
        self.assertFalse(result["ok"])
        self.assertTrue(result["issue"].startswith("extract_failed:"))
        self.assertIn("exactly one subswap binary", result["issue"])
        self.assertFalse(self._managed_binary().exists())

    def test_download_limits_are_enforced(self) -> None:
        with self.assertRaises(ed._DependencyError) as raised:
            ed._read_bounded(_StubResponse(b"0123456789", declared="100"), max_bytes=10, what="asset")
        self.assertEqual(raised.exception.code, "download_too_large")

        with self.assertRaises(ed._DependencyError) as raised:
            ed._read_bounded(_StubResponse(b"0123456789"), max_bytes=8, what="asset")
        self.assertEqual(raised.exception.code, "download_too_large")

        self.assertEqual(ed._read_bounded(_StubResponse(b"0123456789"), max_bytes=10, what="asset"), b"0123456789")

    # -- output contract -------------------------------------------------

    def test_rejected_release_metadata(self) -> None:
        archive, release = self._download_archive()
        for field, value in (("draft", True), ("prerelease", True)):
            payload = dict(release)
            payload[field] = value
            with self.subTest(field=field):
                self._clear_backoff()
                self._patch_release(payload)
                self._patch_download(archive)
                result = ed.ensure_dependency("subswap")
                self.assertFalse(result["ok"])
                self.assertTrue(result["issue"].startswith("release_lookup_failed:"))
                self.assertFalse(self._managed_binary().exists())

        self._clear_backoff()
        missing = dict(release)
        missing["assets"] = []
        self._patch_release(missing)
        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["issue"].startswith("asset_missing:"), result["issue"])

        self._clear_backoff()
        wrong_host = dict(release)
        wrong_host["assets"] = [dict(item) for item in release["assets"]]
        wrong_host["assets"][0]["browser_download_url"] = "https://example.invalid/subswap.tar.gz"
        self._patch_release(wrong_host)
        result = ed.ensure_dependency("subswap")
        self.assertTrue(result["issue"].startswith("release_lookup_failed:"), result["issue"])

    def test_repair_writes_nothing_to_stdout_or_stderr(self) -> None:
        archive, release = self._download_archive()
        self._patch_release(release)
        self._patch_download(archive)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = ed.ensure_dependency("subswap")
        self.assertTrue(result["ok"], result)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
