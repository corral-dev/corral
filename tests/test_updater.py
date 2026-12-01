"""corral.updater：版本比较、安装渠道判定、最新版查询、忽略状态持久化。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from corral import updater


class VersionCompareTests(unittest.TestCase):
    def test_version_tuple_strips_leading_v(self) -> None:
        self.assertEqual(updater._version_tuple("v0.20.0"), (0, 20, 0))
        self.assertEqual(updater._version_tuple("0.20.0"), (0, 20, 0))

    def test_version_tuple_tolerates_prerelease_suffix(self) -> None:
        self.assertEqual(updater._version_tuple("0.20.0-rc1"), (0, 20, 0))

    def test_is_newer_true_when_later(self) -> None:
        self.assertTrue(updater.is_newer("0.20.1", current=(0, 20, 0)))
        self.assertTrue(updater.is_newer("v0.21.0", current=(0, 20, 0)))

    def test_is_newer_false_when_equal_or_older(self) -> None:
        self.assertFalse(updater.is_newer("0.20.0", current=(0, 20, 0)))
        self.assertFalse(updater.is_newer("0.19.9", current=(0, 20, 0)))


class ChannelDetectionTests(unittest.TestCase):
    def _with_pkg_file(self, path: str):
        import corral

        return mock.patch.object(corral, "__file__", os.path.join(path, "__init__.py"))

    def test_detects_brew_cellar_path(self) -> None:
        with self._with_pkg_file("/home/linuxbrew/.linuxbrew/Cellar/corral/0.20.0/lib/python3.12/site-packages/corral"):
            self.assertEqual(updater.detect_channel(), "brew")

    def test_detects_pip_user_site_packages(self) -> None:
        with mock.patch.object(updater, "_is_pipx_install", return_value=False):
            with mock.patch.object(
                updater.site, "getusersitepackages",
                return_value="/home/user/.local/lib/python3.12/site-packages",
            ):
                with mock.patch.object(updater.site, "getsitepackages", return_value=[]):
                    with self._with_pkg_file("/home/user/.local/lib/python3.12/site-packages/corral"):
                        self.assertEqual(updater.detect_channel(), "pip")

    def test_detects_dev_source_checkout(self) -> None:
        with mock.patch.object(updater, "_is_pipx_install", return_value=False):
            with mock.patch.object(
                updater.site, "getusersitepackages",
                return_value="/home/user/.local/lib/python3.12/site-packages",
            ):
                with mock.patch.object(updater.site, "getsitepackages", return_value=[]):
                    with self._with_pkg_file("/Users/demo/Codes/corral/cli/src/corral"):
                        self.assertEqual(updater.detect_channel(), "dev")

    def test_find_checkout_root_and_stale_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "cli")
            src = os.path.join(root, "src", "corral")
            os.makedirs(src)
            with open(os.path.join(root, "pyproject.toml"), "w", encoding="utf-8") as fh:
                fh.write('[project]\nname = "corral"\nversion = "0.0.0"\n')
            with open(os.path.join(src, "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("__version__ = '0.0.0'\n")
            self.assertEqual(updater.find_checkout_root(src), root)
            with self._with_pkg_file(src):
                self.assertTrue(updater.is_loaded_from_checkout(root))
                self.assertIsNone(updater.stale_source_warning(cwd=root))
            with self._with_pkg_file(
                "/home/u/.local/pipx/venvs/corral/lib/python3.12/site-packages/corral"
            ):
                warn = updater.stale_source_warning(cwd=root)
                self.assertIsNotNone(warn)
                assert warn is not None
                self.assertIn("dev-install.sh", warn)
                self.assertIn(root, warn)

    def test_detects_pipx_by_venv_metadata(self) -> None:
        # pipx 装的包路径同样含 site-packages，必须靠 venv 根的 pipx_metadata.json
        # 先于 pip 命中——那个 venv 里没有 pip，走 python -m pip 升级必然失败
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "pipx_metadata.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            with mock.patch.object(updater.sys, "prefix", td), \
                 self._with_pkg_file(os.path.join(td, "lib", "python3.14", "site-packages", "corral")):
                self.assertEqual(updater.detect_channel(), "pipx")

    def test_detects_pipx_by_path_marker(self) -> None:
        with mock.patch.object(updater.sys, "prefix", "/usr"), \
             self._with_pkg_file("/home/u/.local/share/pipx/venvs/corral/lib/python3.12/site-packages/corral"):
            self.assertEqual(updater.detect_channel(), "pipx")

    def test_detects_dev_for_editable_pipx_checkout_from_unrelated_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            venv = os.path.join(td, "pipx_venv")
            os.makedirs(venv)
            with open(os.path.join(venv, "pipx_metadata.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            repo = os.path.join(td, "cli")
            src = os.path.join(repo, "src", "corral")
            os.makedirs(src)
            with open(os.path.join(repo, "pyproject.toml"), "w", encoding="utf-8") as fh:
                fh.write('[project]\nname = "corral"\nversion = "1.0.0"\n')
            with open(os.path.join(src, "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("__version__ = '1.0.0'\n")
            with mock.patch.object(updater.sys, "prefix", venv), \
                 self._with_pkg_file(src):
                self.assertEqual(updater.detect_channel(), "dev")
                report = updater.install_report(cwd="/")
                self.assertEqual(report["channel"], "dev")
                self.assertTrue(report["loaded_from_checkout"])
                self.assertTrue(report["editable_like"])

    def test_install_report_includes_paths(self) -> None:
        report = updater.install_report()
        self.assertIn("version", report)
        self.assertTrue(os.path.isabs(report["package_file"]))
        self.assertIn(report["channel"], ("brew", "pipx", "pip", "dev"))
        self.assertIn("loaded_from_checkout", report)
        self.assertIn("stale_source_warning", report)

    def test_is_updatable_for_managed_channels_only(self) -> None:
        self.assertTrue(updater.is_updatable("brew"))
        self.assertTrue(updater.is_updatable("pipx"))
        self.assertTrue(updater.is_updatable("pip"))
        self.assertFalse(updater.is_updatable("dev"))

    def test_update_command_brew(self) -> None:
        self.assertEqual(updater.update_command("0.21.0", "brew"), ["brew", "upgrade", "x0c/tap/corral"])

    def test_update_command_pip_user_site(self) -> None:
        with mock.patch.object(
            updater.site, "getusersitepackages",
            return_value="/home/user/.local/lib/python3.12/site-packages",
        ):
            with self._with_pkg_file("/home/user/.local/lib/python3.12/site-packages/corral"):
                cmd = updater.update_command("0.21.0", "pip", spec="WHEEL_URL")
        self.assertIn("--user", cmd)
        # SessKit 直链必须与 corral 目标同在一条 pip 命令里，否则 PyPI 找不到
        self.assertEqual(cmd[-1], "WHEEL_URL")
        self.assertEqual(cmd[-2], updater.sesskit_wheel_requirement())

    def test_update_command_pipx_uses_pipx_not_pip(self) -> None:
        # pipx venv 里没有 pip：命令必须交给 pipx 自己，且带 --force 才能覆盖已装应用
        cmd = updater.update_command("0.21.0", "pipx", spec="WHEEL_URL")
        assert cmd is not None
        self.assertIn("pipx", os.path.basename(cmd[0]))
        self.assertEqual(cmd[1:], ["install", "--force", "WHEEL_URL"])
        self.assertNotIn("pip", cmd[1:])

    def test_update_command_pipx_never_uses_pip_args(self) -> None:
        # pipx 1.0.0 会把 --pip-args 的值按空格拆散，带空格的 SessKit 直链会被
        # 切碎（`@` 成独立 requirement）。SessKit 预装走 PIP_FIND_LINKS，命令
        # 里禁止出现 --pip-args。
        cmd = updater.update_command("0.21.0", "pipx", spec="WHEEL_URL")
        assert cmd is not None
        self.assertNotIn("--pip-args", cmd)

    def test_update_command_carries_sesskit_direct_url(self) -> None:
        # pip 通道把 agent-session-control 与 SessKit 直链（含 digest）与目标放在同一条命令里，不依赖 PyPI
        req = updater.sesskit_wheel_requirement()
        ctrl_req = updater.control_wheel_requirement()
        self.assertTrue(req.startswith("sesskit @ https://github.com/x0c/sesskit/"))
        self.assertIn("#sha256=", req)
        self.assertTrue(ctrl_req.startswith("agent-session-control @ https://github.com/x0c/agent-session-control/"))
        self.assertIn("#sha256=", ctrl_req)
        pip_cmd = updater.update_command("0.21.0", "pip", spec="WHEEL_URL")
        assert pip_cmd is not None
        self.assertIn(req, pip_cmd)
        self.assertIn(ctrl_req, pip_cmd)
        self.assertEqual(pip_cmd[-3:], [ctrl_req, req, "WHEEL_URL"])

    def test_update_command_dev_returns_none(self) -> None:
        self.assertIsNone(updater.update_command("0.21.0", "dev"))


class InstallSpecTests(unittest.TestCase):
    """安装源解析：优先 Release 里适配本机的预编译包，查不到才退回源码。"""

    def _release_payload(self, names: list[str]) -> bytes:
        return json.dumps({
            "assets": [
                {"name": n, "browser_download_url": f"https://example.test/{n}"} for n in names
            ]
        }).encode("utf-8")

    def _urlopen(self, payload: bytes):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload

        return mock.patch.object(updater.urllib.request, "urlopen", return_value=_Resp())

    def test_picks_matching_wheel_for_current_platform(self) -> None:
        names = [
            "corral-0.21.0-cp310-abi3-macosx_10_12_x86_64.macosx_11_0_arm64.macosx_10_12_universal2.whl",
            "corral-0.21.0-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            "corral-0.21.0-cp310-abi3-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
            "corral-0.21.0-cp310-abi3-musllinux_1_2_x86_64.whl",
            "corral-0.21.0-cp310-abi3-musllinux_1_2_aarch64.whl",
            "corral-0.21.0.tar.gz",
        ]
        with self._urlopen(self._release_payload(names)):
            url = updater.release_asset_url("0.21.0")
        if updater.platform.system() in ("Darwin", "Linux"):
            self.assertIsNotNone(url)
            assert url is not None
            self.assertTrue(url.endswith(".whl"))
            self.assertIn("0.21.0", url)
        else:
            self.assertIsNone(url)

    def test_falls_back_to_source_when_no_matching_asset(self) -> None:
        with self._urlopen(self._release_payload(["corral-0.21.0.tar.gz"])):
            self.assertEqual(
                updater.install_spec("0.21.0"),
                "git+https://github.com/corral-dev/corral-tui.git@v0.21.0",
            )

    def test_network_failure_falls_back_to_source(self) -> None:
        with mock.patch.object(
            updater.urllib.request, "urlopen",
            side_effect=updater.urllib.error.URLError("boom"),
        ):
            self.assertEqual(
                updater.install_spec("0.21.0"),
                "git+https://github.com/corral-dev/corral-tui.git@v0.21.0",
            )


class SesskitPinSyncTests(unittest.TestCase):
    """updater 里的 SessKit 镜像 pin 必须与 scripts/sesskit_dep.py 同源一致."""

    def test_updater_pin_matches_sesskit_dep(self) -> None:
        import pathlib
        import sys as _sys

        scripts = str(pathlib.Path(__file__).resolve().parent.parent / "scripts")
        _sys.path.insert(0, scripts)
        try:
            import sesskit_dep

            self.assertEqual(updater._SESSKIT_VERSION, sesskit_dep.VERSION)
            self.assertEqual(
                updater.sesskit_wheel_requirement(), sesskit_dep.wheel_requirement()
            )
            self.assertEqual(
                updater.sesskit_wheel_requirement("darwin"),
                sesskit_dep.wheel_requirement("darwin"),
            )
            self.assertEqual(
                updater.sesskit_wheel_requirement("linux"),
                sesskit_dep.wheel_requirement("linux"),
            )
        finally:
            _sys.path.remove(scripts)
            _sys.modules.pop("sesskit_dep", None)


class ControlPinSyncTests(unittest.TestCase):
    """updater 里的 agent-session-control 镜像 pin 与 install.sh 兜底必须与 scripts/control_dep.py 一致。"""

    def test_updater_and_install_sh_match_control_dep(self) -> None:
        import pathlib
        import sys as _sys

        root = pathlib.Path(__file__).resolve().parent.parent
        scripts = str(root / "scripts")
        _sys.path.insert(0, scripts)
        try:
            import control_dep

            self.assertEqual(updater._CONTROL_VERSION, control_dep.VERSION)
            self.assertEqual(updater.control_wheel_requirement(), control_dep.wheel_requirement())
            install_sh = (root / "install.sh").read_text(encoding="utf-8")
            self.assertIn(control_dep.wheel_requirement(), install_sh)
        finally:
            _sys.path.remove(scripts)
            _sys.modules.pop("control_dep", None)


class EnsureSesskitWheelTests(unittest.TestCase):
    """_ensure_sesskit_wheel：下载 + digest 校验，任何失败返回 None 且不抛异常."""

    def _patch_cache(self, tmpdir: str):
        return mock.patch.object(updater, "CACHE_DIR", tmpdir)

    def _urlopen_with(self, payload: bytes):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload

        return mock.patch.object(updater.urllib.request, "urlopen", return_value=_Resp())

    def test_downloads_and_caches_verified_wheel(self) -> None:
        import hashlib

        payload = b"fake-wheel-bytes"
        digest = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as td, \
             self._patch_cache(td), \
             self._urlopen_with(payload), \
             mock.patch.object(updater, "_SESSKIT_WHEEL_SHA256", digest):
            first = updater._ensure_sesskit_wheel()
            self.assertIsNotNone(first)
            assert first is not None
            self.assertTrue(os.path.isfile(first))
            # 第二次命中缓存，不再发网络请求
            with mock.patch.object(
                updater.urllib.request, "urlopen",
                side_effect=AssertionError("must use cache"),
            ):
                self.assertEqual(updater._ensure_sesskit_wheel(), first)

    def test_digest_mismatch_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             self._patch_cache(td), \
             self._urlopen_with(b"tampered-bytes"), \
             mock.patch.object(updater, "_SESSKIT_WHEEL_SHA256", "0" * 64):
            self.assertIsNone(updater._ensure_sesskit_wheel())

    def test_network_error_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             self._patch_cache(td), \
             mock.patch.object(
                 updater.urllib.request, "urlopen",
                 side_effect=updater.urllib.error.URLError("boom"),
             ):
            self.assertIsNone(updater._ensure_sesskit_wheel())


class RunUpdateTests(unittest.TestCase):
    """run_update：brew 渠道的假成功兜底——退出 0 不等于真的升级了。"""

    def _completed(self, returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)

    def test_brew_success_when_installed_version_reaches_latest(self) -> None:
        with mock.patch.object(updater.subprocess, "run", return_value=self._completed(0, "ok")), \
             mock.patch.object(updater, "_brew_installed_version", return_value=(0, 21, 0)):
            ok, out = updater.run_update("0.21.0", "brew")
        self.assertTrue(ok)

    def test_brew_reports_failure_when_upgrade_is_noop(self) -> None:
        # brew upgrade 退出 0 但装的还是旧版本（本地配方过期）→ 必须报失败而非假成功
        with mock.patch.object(updater.subprocess, "run", return_value=self._completed(0, "Already up-to-date")), \
             mock.patch.object(updater, "_brew_installed_version", return_value=(0, 20, 0)):
            ok, out = updater.run_update("0.21.0", "brew")
        self.assertFalse(ok)
        self.assertIn("brew update", out)

    def test_brew_retries_with_brew_update_and_succeeds_when_version_advances(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return self._completed(0, "upgraded")

        with mock.patch.object(updater.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(updater, "_brew_installed_version", side_effect=[(0, 20, 0), (0, 21, 0)]):
            ok, _ = updater.run_update("0.21.0", "brew")
        self.assertTrue(ok)
        self.assertEqual(calls, [
            ["brew", "upgrade", "x0c/tap/corral"],
            ["brew", "update"],
            ["brew", "upgrade", "x0c/tap/corral"],
        ])

    def test_brew_clears_no_auto_update_env(self) -> None:
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["env"] = kwargs.get("env")
            return self._completed(0, "ok")

        with mock.patch.dict(updater.os.environ, {"HOMEBREW_NO_AUTO_UPDATE": "1"}, clear=False), \
             mock.patch.object(updater.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(updater, "_brew_installed_version", return_value=(0, 21, 0)):
            ok, _ = updater.run_update("0.21.0", "brew")
        self.assertTrue(ok)
        self.assertNotIn("HOMEBREW_NO_AUTO_UPDATE", captured["env"])

    def test_brew_success_when_version_unqueryable(self) -> None:
        # 查不到已安装版本时不阻断，避免把查询失败误判成升级失败
        with mock.patch.object(updater.subprocess, "run", return_value=self._completed(0, "ok")), \
             mock.patch.object(updater, "_brew_installed_version", return_value=None):
            ok, _ = updater.run_update("0.21.0", "brew")
        self.assertTrue(ok)

    def test_nonzero_returncode_is_failure(self) -> None:
        with mock.patch.object(updater.subprocess, "run", return_value=self._completed(1, "", "boom")):
            ok, out = updater.run_update("0.21.0", "brew")
        self.assertFalse(ok)
        self.assertIn("boom", out)

    def test_pipx_missing_reports_actionable_reason(self) -> None:
        with mock.patch.object(updater.shutil, "which", return_value=None):
            ok, out = updater.run_update("0.21.0", "pipx")
        self.assertFalse(ok)
        self.assertIn("pipx", out)

    def test_pipx_success_runs_pipx_install_force(self) -> None:
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            return self._completed(0, "installed package corral 0.21.0")

        with mock.patch.object(updater.shutil, "which", return_value="/usr/local/bin/pipx"), \
             mock.patch.object(updater, "install_spec", return_value="WHEEL_URL"), \
             mock.patch.object(
                 updater, "_ensure_sesskit_wheel",
                 return_value="/tmp/cached/sesskit-0.2.2-py3-none-any.whl",
             ), \
             mock.patch.object(
                 updater, "_ensure_control_wheel",
                 return_value="/tmp/cached/agent_session_control-0.1.4-py3-none-any.whl",
             ), \
             mock.patch.object(updater.subprocess, "run", side_effect=fake_run):
            ok, _ = updater.run_update("0.21.0", "pipx")
        self.assertTrue(ok)
        self.assertEqual(captured["cmd"], ["/usr/local/bin/pipx", "install", "--force", "WHEEL_URL"])
        # SessKit 与 control wheel 预装走 PIP_FIND_LINKS（不用 --pip-args，见上）
        self.assertEqual(captured["env"].get("PIP_FIND_LINKS"), "/tmp/cached")

    def test_pipx_respects_existing_pip_find_links(self) -> None:
        def fake_run(cmd, **kwargs):
            return self._completed(0, "ok")

        with mock.patch.dict(updater.os.environ, {"PIP_FIND_LINKS": "/user/links"}, clear=False), \
             mock.patch.object(updater.shutil, "which", return_value="/usr/local/bin/pipx"), \
             mock.patch.object(updater, "install_spec", return_value="WHEEL_URL"), \
             mock.patch.object(updater.subprocess, "run", side_effect=fake_run) as spy, \
             mock.patch.object(updater, "_ensure_sesskit_wheel") as ensure:
            ok, _ = updater.run_update("0.21.0", "pipx")
        self.assertTrue(ok)
        ensure.assert_not_called()
        self.assertEqual(spy.call_args.kwargs["env"].get("PIP_FIND_LINKS"), "/user/links")

    def test_staged_spec_file_is_used_without_resolving(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            staged = os.path.join(td, "corral-0.21.0-py3-none-any.whl")
            with open(staged, "wb") as fh:
                fh.write(b"fake")
            with mock.patch.object(updater.shutil, "which", return_value="/usr/local/bin/pipx"), \
                 mock.patch.object(
                     updater, "install_spec",
                     side_effect=AssertionError("must use staged spec"),
                 ), \
                 mock.patch.object(updater, "_ensure_sesskit_wheel", return_value=None), \
                 mock.patch.object(updater, "_ensure_control_wheel", return_value=None), \
                 mock.patch.object(
                     updater.subprocess, "run",
                     return_value=self._completed(0, "ok"),
                 ) as spy:
                ok, _ = updater.run_update("0.21.0", "pipx", spec=staged)
        self.assertTrue(ok)
        self.assertEqual(
            spy.call_args.args[0],
            ["/usr/local/bin/pipx", "install", "--force", staged],
        )

    def test_missing_staged_spec_falls_back_to_online_path(self) -> None:
        with mock.patch.object(updater.shutil, "which", return_value="/usr/local/bin/pipx"), \
             mock.patch.object(updater, "install_spec", return_value="WHEEL_URL") as spec, \
             mock.patch.object(updater, "_ensure_sesskit_wheel", return_value=None), \
             mock.patch.object(updater, "_ensure_control_wheel", return_value=None), \
             mock.patch.object(
                 updater.subprocess, "run", return_value=self._completed(0, "ok"),
             ):
            ok, _ = updater.run_update(
                "0.21.0", "pipx", spec="/nonexistent/corral-0.21.0.whl",
            )
        self.assertTrue(ok)
        spec.assert_called_once()


class PrepareStageTests(unittest.TestCase):
    """prepare_stage：pip/pipx 预下载 wheel，失败一律 None 且不抛异常."""

    _URL = "https://github.com/corral-dev/corral-tui/releases/download/v0.21.0/corral-0.21.0-cp310-abi3-macosx_11_0-universal2.whl"

    def _urlopen_with(self, payload: bytes, content_length: str | None = None):
        class _Resp:
            headers = {"Content-Length": content_length} if content_length else {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload

        return mock.patch.object(updater.urllib.request, "urlopen", return_value=_Resp())

    def test_downloads_wheel_to_cache(self) -> None:
        payload = b"fake-wheel-bytes"
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(updater, "CACHE_DIR", td), \
             mock.patch.object(updater, "install_spec", return_value=self._URL), \
             mock.patch.object(updater, "_ensure_sesskit_wheel", return_value=None), \
             mock.patch.object(updater, "_ensure_control_wheel", return_value=None), \
             self._urlopen_with(payload, content_length=str(len(payload))):
            staged = updater.prepare_stage("0.21.0", "pip")
            self.assertIsNotNone(staged)
            assert staged is not None
            self.assertTrue(os.path.isfile(staged))
            with open(staged, "rb") as fh:
                self.assertEqual(fh.read(), payload)

    def test_reuses_existing_cache_without_downloading(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(updater, "CACHE_DIR", td), \
             mock.patch.object(updater, "install_spec", return_value=self._URL), \
             mock.patch.object(updater, "_ensure_control_wheel", return_value=None) as ensure_ctrl, \
             mock.patch.object(updater, "_ensure_sesskit_wheel") as ensure:
            name = self._URL.rsplit("/", 1)[-1]
            with open(os.path.join(td, name), "wb") as fh:
                fh.write(b"already-here")
            with mock.patch.object(
                updater.urllib.request, "urlopen",
                side_effect=AssertionError("must use cache"),
            ):
                staged = updater.prepare_stage("0.21.0", "pipx")
        self.assertEqual(staged, os.path.join(td, name))
        ensure.assert_called_once()
        ensure_ctrl.assert_called_once()

    def test_source_fallback_is_not_staged(self) -> None:
        with mock.patch.object(
            updater, "install_spec",
            return_value="git+https://github.com/corral-dev/corral-tui.git@v0.21.0",
        ), mock.patch.object(
            updater.urllib.request, "urlopen",
            side_effect=AssertionError("must not download source"),
        ):
            self.assertIsNone(updater.prepare_stage("0.21.0", "pip"))

    def test_brew_channel_is_not_staged_here(self) -> None:
        with mock.patch.object(
            updater, "install_spec",
            side_effect=AssertionError("brew uses prewarm_brew"),
        ):
            self.assertIsNone(updater.prepare_stage("0.21.0", "brew"))

    def test_download_failure_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(updater, "CACHE_DIR", td), \
             mock.patch.object(updater, "install_spec", return_value=self._URL), \
             mock.patch.object(
                 updater.urllib.request, "urlopen",
                 side_effect=updater.urllib.error.URLError("boom"),
             ):
            self.assertIsNone(updater.prepare_stage("0.21.0", "pip"))

    def test_truncated_download_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(updater, "CACHE_DIR", td), \
             mock.patch.object(updater, "install_spec", return_value=self._URL), \
             self._urlopen_with(b"half", content_length="100"):
            self.assertIsNone(updater.prepare_stage("0.21.0", "pip"))


class PrewarmBrewTests(unittest.TestCase):
    """prewarm_brew：tap 刷新 + bottle 预取，只下不装，失败一律 False."""

    def _completed(self, code: int) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=[], returncode=code, stdout="", stderr="")

    def test_success_when_update_and_fetch_succeed(self) -> None:
        seen = []
        with mock.patch.object(
            updater.subprocess, "run",
            side_effect=lambda cmd, **kw: (seen.append(cmd), self._completed(0))[1],
        ):
            self.assertTrue(updater.prewarm_brew())
        self.assertEqual(
            seen, [["brew", "update"], ["brew", "fetch", "x0c/tap/corral"]],
        )

    def test_false_when_fetch_fails(self) -> None:
        with mock.patch.object(
            updater.subprocess, "run", return_value=self._completed(1),
        ):
            self.assertFalse(updater.prewarm_brew())

    def test_false_on_subprocess_error(self) -> None:
        with mock.patch.object(
            updater.subprocess, "run", side_effect=OSError("no brew"),
        ):
            self.assertFalse(updater.prewarm_brew())


class FetchLatestTests(unittest.TestCase):
    def test_parses_tag_name_and_strips_v(self) -> None:
        payload = json.dumps({"tag_name": "v0.21.0"}).encode("utf-8")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload

        with mock.patch.object(updater.urllib.request, "urlopen", return_value=_Resp()):
            self.assertEqual(updater.fetch_latest(), "0.21.0")

    def test_returns_none_on_network_error(self) -> None:
        with mock.patch.object(
            updater.urllib.request, "urlopen",
            side_effect=updater.urllib.error.URLError("boom"),
        ):
            self.assertIsNone(updater.fetch_latest())

    def test_returns_none_on_malformed_json(self) -> None:
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"not json"

        with mock.patch.object(updater.urllib.request, "urlopen", return_value=_Resp()):
            self.assertIsNone(updater.fetch_latest())


class DismissStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.state_file = os.path.join(self._tmpdir.name, "update.json")
        patcher = mock.patch.object(updater, "STATE_FILE", self.state_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        dir_patcher = mock.patch.object(updater, "CACHE_DIR", self._tmpdir.name)
        dir_patcher.start()
        self.addCleanup(dir_patcher.stop)

    def test_should_prompt_false_when_not_newer(self) -> None:
        with mock.patch.object(updater, "current_version", return_value=(0, 20, 0)):
            self.assertFalse(updater.should_prompt("0.20.0"))
            self.assertFalse(updater.should_prompt("0.19.0"))

    def test_should_prompt_true_for_newer_version_first_time(self) -> None:
        with mock.patch.object(updater, "current_version", return_value=(0, 20, 0)):
            self.assertTrue(updater.should_prompt("0.21.0"))

    def test_dismiss_suppresses_same_version_same_day(self) -> None:
        with mock.patch.object(updater, "current_version", return_value=(0, 20, 0)):
            updater.mark_dismissed("0.21.0")
            self.assertFalse(updater.should_prompt("0.21.0"))

    def test_dismiss_does_not_suppress_next_day(self) -> None:
        with mock.patch.object(updater, "current_version", return_value=(0, 20, 0)):
            updater.mark_dismissed("0.21.0")
            with mock.patch.object(updater, "_today", return_value="2099-01-01"):
                self.assertTrue(updater.should_prompt("0.21.0"))

    def test_dismiss_does_not_suppress_a_newer_version(self) -> None:
        with mock.patch.object(updater, "current_version", return_value=(0, 20, 0)):
            updater.mark_dismissed("0.21.0")
            self.assertTrue(updater.should_prompt("0.22.0"))


class CliUpdateTests(unittest.TestCase):
    """`corral update` 终端子命令：dev 提示 / 已是最新 / 指定版本升级 / status JSON / Mac 同步."""

    def _capture(self, *args, **kwargs) -> tuple[int, str]:
        import io
        from contextlib import redirect_stdout

        patches = {
            "sync_mac_app": lambda version: None,
            "restart_remote_after_update": lambda version, channel=None: False,
        }
        patches.update(kwargs.pop("patches", {}))
        buf = io.StringIO()
        with mock.patch.multiple(updater, **patches), redirect_stdout(buf):
            code = updater.cli_update(*args, **kwargs)
        return code, buf.getvalue()

    def test_dev_channel_prints_manual_hint_and_exits_nonzero(self) -> None:
        code, out = self._capture(patches={"detect_channel": lambda: "dev"})
        self.assertEqual(code, 1)
        self.assertIn("corral-dev/corral-tui", out)

    def test_network_failure_prints_check_failed_and_exits_nonzero(self) -> None:
        code, out = self._capture(patches={
            "detect_channel": lambda: "pip",
            "is_updatable": lambda channel=None: True,
            "fetch_latest": lambda timeout=3.0: None,
        })
        self.assertEqual(code, 1)

    def test_already_latest_prints_message_and_exits_zero(self) -> None:
        code, out = self._capture(patches={
            "detect_channel": lambda: "pip",
            "is_updatable": lambda channel=None: True,
            "fetch_latest": lambda timeout=3.0: "0.1.0",
            "current_version": lambda: (9, 9, 9),
        })
        self.assertEqual(code, 0)
        self.assertIn("9.9.9", out)

    def test_newer_version_runs_update_and_reports_success(self) -> None:
        code, out = self._capture(patches={
            "detect_channel": lambda: "pip",
            "is_updatable": lambda channel=None: True,
            "fetch_latest": lambda timeout=3.0: "9.9.9",
            "current_version": lambda: (0, 1, 0),
            "run_update": lambda latest, channel=None: (True, "install ok"),
        })
        self.assertEqual(code, 0)
        self.assertIn("9.9.9", out)
        self.assertIn("install ok", out)

    def test_newer_version_update_failure_exits_nonzero(self) -> None:
        code, out = self._capture(patches={
            "detect_channel": lambda: "pip",
            "is_updatable": lambda channel=None: True,
            "fetch_latest": lambda timeout=3.0: "9.9.9",
            "current_version": lambda: (0, 1, 0),
            "run_update": lambda latest, channel=None: (False, "boom"),
        })
        self.assertEqual(code, 1)
        self.assertIn("boom", out)

    def test_status_json_outputs_cli_and_mac_info_without_network(self) -> None:
        fake_report = {
            "channel": "pipx",
            "editable_like": False,
            "package_file": "/pipx/corral/__init__.py",
        }
        fake_mac = {
            "path": "/Applications/Corral.app",
            "version": "1.0.0",
            "build": "193",
            "team_id": "TEAM123",
            "channel": "direct",
        }
        with mock.patch.object(updater.urllib.request, "urlopen", side_effect=AssertionError("offline")), \
             mock.patch.object(updater, "install_report", return_value=fake_report), \
             mock.patch.object(updater, "current_version", return_value=(1, 0, 1)), \
             mock.patch.object(updater, "detect_installed_mac_app", return_value=fake_mac), \
             mock.patch.object(updater.shutil, "which", return_value="/opt/homebrew/bin/brew"):
            code, out = self._capture(status_only=True, json_mode=True)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["cli"]["version"], "1.0.1")
        self.assertEqual(payload["mac_app"]["version"], "1.0.0")
        self.assertTrue(payload["brew_available"])

    def test_version_and_no_mac_flags_control_target_and_sync(self) -> None:
        synced: list[str] = []
        code, out = self._capture(
            target_version="v1.2.3",
            json_mode=True,
            sync_mac=False,
            patches={
                "detect_channel": lambda: "pipx",
                "is_updatable": lambda channel=None: True,
                "fetch_latest": lambda timeout=3.0: (_ for _ in ()).throw(AssertionError("skip fetch")),
                "current_version": lambda: (1, 0, 0),
                "run_update": lambda latest, channel=None: (True, f"updated {latest}"),
                "sync_mac_app": lambda ver: synced.append(ver) or "synced",
                "restart_remote_after_update": lambda ver, channel=None: True,
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(synced, [])
        payload = json.loads(out)
        self.assertEqual(payload["version"], "1.2.3")
        self.assertTrue(payload["remote_restarted"])
        self.assertIsNone(payload["mac_sync"])

        code2, out2 = self._capture(
            target_version="1.2.3",
            json_mode=True,
            sync_mac=True,
            patches={
                "detect_channel": lambda: "pipx",
                "is_updatable": lambda channel=None: True,
                "current_version": lambda: (1, 0, 0),
                "run_update": lambda latest, channel=None: (True, "ok"),
                "sync_mac_app": lambda ver: synced.append(ver) or "mac synced",
                "restart_remote_after_update": lambda ver, channel=None: False,
            },
        )
        self.assertEqual(code2, 0)
        self.assertEqual(synced, ["1.2.3"])
        self.assertEqual(json.loads(out2)["mac_sync"], "mac synced")


class MacAppSyncTests(unittest.TestCase):
    def test_detect_installed_mac_app_requires_dev_id_and_team_id(self) -> None:
        plist = {
            "CFBundleIdentifier": updater.MAC_BUNDLE_ID,
            "CFBundleShortVersionString": "1.0.0",
            "CFBundleVersion": "193",
        }
        good_sig = "Authority=Developer ID Application: Example\nTeamIdentifier=TEAM42\n"
        adhoc_sig = "Signature=adhoc\nTeamIdentifier=not set\n"
        with mock.patch.object(updater.sys, "platform", "darwin"), \
             mock.patch.object(updater, "_read_app_plist", return_value=plist), \
             mock.patch.object(updater.shutil, "which", return_value=None):
            with mock.patch.object(
                updater.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, "", good_sig),
            ):
                info = updater.detect_installed_mac_app()
            self.assertEqual(info["version"], "1.0.0")
            self.assertEqual(info["team_id"], "TEAM42")
            with mock.patch.object(
                updater.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, "", adhoc_sig),
            ):
                self.assertIsNone(updater.detect_installed_mac_app())

    def test_mac_app_pids_ignores_derived_data_copies(self) -> None:
        ps_out = (
            "101 /Applications/Corral.app/Contents/MacOS/Corral\n"
            "202 /Users/dev/DerivedData/Corral.app/Contents/MacOS/Corral\n"
        )
        with mock.patch.object(
            updater.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, ps_out, ""),
        ):
            self.assertEqual(updater._mac_app_pids("/Applications/Corral.app"), [101])

    def test_sync_mac_app_direct_zip_atomic_swap_and_relaunch(self) -> None:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Corral.app/Contents/Info.plist", b"placeholder")
        zip_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "Corral.app")
            os.makedirs(os.path.join(app_dir, "Contents"))
            installed = {
                "path": app_dir,
                "version": "1.0.0",
                "build": "193",
                "team_id": "TEAM42",
                "channel": "direct",
            }
            seen: list[str] = []

            class _Resp:
                def __init__(self, body: bytes):
                    self._body = body

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return self._body

            def fake_ditto(cmd, **kwargs):
                seen.append("ditto")
                extract_dir = cmd[-1]
                os.makedirs(os.path.join(extract_dir, "Corral.app", "Contents", "MacOS"))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(updater.sys, "platform", "darwin"), \
                 mock.patch.dict(updater.os.environ, {}, clear=False), \
                 mock.patch.object(updater, "detect_installed_mac_app", return_value=installed), \
                 mock.patch.object(updater, "_mac_app_pids", return_value=[]), \
                 mock.patch.object(
                     updater, "_fetch_mac_zip_asset",
                     return_value=("https://example.test/Corral-1.0.1.zip", None),
                 ), \
                 mock.patch.object(updater.urllib.request, "urlopen", return_value=_Resp(zip_bytes)), \
                 mock.patch.object(updater.subprocess, "run", side_effect=fake_ditto), \
                 mock.patch.object(updater, "_verify_staged_mac_app", return_value=(True, "")):
                updater.os.environ.pop("CORRAL_UPDATE_NO_MAC", None)
                msg = updater.sync_mac_app("1.0.1")
            self.assertIsNotNone(msg)
            self.assertIn("1.0.1", msg)
            self.assertEqual(seen, ["ditto"])
            self.assertTrue(os.path.isdir(os.path.join(app_dir, "Contents", "MacOS")))



class InstallReplacementTests(unittest.TestCase):
    def test_stable_install_path_maps_cellar_to_opt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "opt", "corral"))
            cellar = os.path.join(tmp, "Cellar", "corral", "0.24.1", "libexec", "bin", "python")
            self.assertEqual(
                updater.stable_install_path(cellar),
                os.path.join(tmp, "opt", "corral", "libexec", "bin", "python"),
            )
            other = os.path.join(tmp, "Cellar", "missing", "1.0", "bin", "python")
            self.assertEqual(updater.stable_install_path(other), other)
        self.assertEqual(updater.stable_install_path("/venvs/corral/bin/python"), "/venvs/corral/bin/python")

    def _fake_install(self, tmp: str, disk_version: str | None) -> str:
        init = os.path.join(tmp, "__init__.py")
        if disk_version is not None:
            with open(init, "w", encoding="utf-8") as fh:
                fh.write(f'"""doc"""\n__version__ = "{disk_version}"\n')
        return init

    def test_install_replaced_detects_removed_and_reinstalled_package(self) -> None:
        import corral

        with tempfile.TemporaryDirectory() as tmp:
            for disk_version, expected in ((None, True), ("0.0.1", True), (corral.__version__, False)):
                init = self._fake_install(tmp, disk_version)
                with (
                    mock.patch.object(updater, "package_file", return_value=init),
                    mock.patch.object(sys, "prefix", tmp),
                ):
                    self.assertEqual(updater.install_replaced(), expected, disk_version)

    def test_install_replaced_detects_moved_homebrew_opt_link(self) -> None:
        import corral

        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "Cellar", "corral", "1.0", "libexec")
            new = os.path.join(tmp, "Cellar", "corral", "1.1", "libexec")
            os.makedirs(old)
            os.makedirs(new)
            os.makedirs(os.path.join(tmp, "opt"))
            opt = os.path.join(tmp, "opt", "corral")
            os.symlink(os.path.dirname(old), opt)
            init = self._fake_install(tmp, corral.__version__)
            with (
                mock.patch.object(updater, "package_file", return_value=init),
                mock.patch.object(sys, "prefix", old),
            ):
                self.assertFalse(updater.install_replaced())
                os.unlink(opt)
                os.symlink(os.path.dirname(new), opt)
                self.assertTrue(updater.install_replaced())


if __name__ == "__main__":
    unittest.main()
