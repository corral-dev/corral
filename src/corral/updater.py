"""客户端自动更新：版本检查、安装渠道判定、就地升级与重启哨兵。

运行时无关、不依赖 ui 包，方便独立测试；网络与子进程调用一律吞掉异常返回
None/False，绝不能让检查或升级本身的故障拖死 TUI 或后台线程。只用标准库
（urllib/json/site/subprocess），不引入新依赖。
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import site
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from typing import Literal

from corral.legacy_names import cache_dir as product_cache_dir

REPO = "corral-dev/corral-tui"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
TAG_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/tags/{{tag}}"
MAC_PUBLIC_REPO = "corral-dev/corral-apple"
MAC_TAG_RELEASE_URL = f"https://api.github.com/repos/{MAC_PUBLIC_REPO}/releases/tags/mac-v{{version}}"
MAC_APP_PATH = "/Applications/Corral.app"
MAC_BUNDLE_ID = "com.x0c.corral"
_FETCH_TIMEOUT = 3.0  # 秒；慢网络/无网不能拖住后台 worker
_ASSET_TIMEOUT = 8.0  # 秒；查 Release 资产列表比查最新版稍宽松，但仍不能挂住升级

CACHE_DIR = str(product_cache_dir())
STATE_FILE = os.path.join(CACHE_DIR, "update.json")

Channel = Literal["brew", "pipx", "pip", "dev"]


@dataclass(frozen=True)
class RestartRequest:
    """用户确认更新：先让 run_app() 退出，再由 cli.main() 完成升级并重启。

    包管理器会替换甚至删除当前进程正在使用的安装目录；若在 Textual worker 中
    原地升级，旧界面下一帧再惰性导入模块时就会随机崩溃。因此请求只携带升级所需
    的稳定值，真正的文件替换必须发生在界面主循环完全退出之后。

    spec 是后台预热好的本地安装目标（pip/pipx 预下载的 wheel 文件路径）；
    为 None 时沿用旧的在线解析路径（慢，但结果一致）。点击更新时预热还没做完
    也会是 None——只是慢一点，绝不因此阻断更新。
    """

    latest: str
    channel: Channel
    spec: str | None = None


def _version_tuple(text: str) -> tuple[int, ...]:
    """把 "0.20.0" / "v0.20.0" 这类字符串解析成可比较的整数元组。

    解析不出的片段按 0 处理，不因为一次奇怪的 tag 名（如带 -rc1 后缀）而抛异常。
    """
    text = text.strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    parts = re.split(r"[.\-+]", text)
    out: list[int] = []
    for part in parts:
        match = re.match(r"\d+", part)
        if match:
            out.append(int(match.group()))
        else:
            break
    return tuple(out) or (0,)


def current_version() -> tuple[int, ...]:
    import corral

    return _version_tuple(corral.__version__)


def is_newer(latest: str, current: tuple[int, ...] | None = None) -> bool:
    """比较 latest（如 "0.20.1" 或 "v0.20.1"）是否严格新于当前版本。"""
    current = current if current is not None else current_version()
    return _version_tuple(latest) > current


def fetch_latest(timeout: float = _FETCH_TIMEOUT) -> str | None:
    """查询 GitHub 最新 release 的 tag_name，去掉前导 v；失败一律返回 None。"""
    try:
        req = urllib.request.Request(
            LATEST_RELEASE_URL,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "corral-updater"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        tag = str(payload.get("tag_name") or "").strip()
        if not tag:
            return None
        return tag[1:] if tag[:1] in ("v", "V") else tag
    except (urllib.error.URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError):
        return None


_BREW_MARKERS = ("/Cellar/", "/homebrew/", "linuxbrew")
_PIPX_PATH_MARKER = os.path.join("pipx", "venvs")


def _is_pipx_install(pkg_dir: str) -> bool:
    """当前 corral 是否装在 pipx 管理的隔离环境里。

    判据一是解释器所在 venv 根下的 `pipx_metadata.json`（与 PIPX_HOME 具体位置
    无关：macOS 在 ~/Library/Application Support/pipx，Linux 在 ~/.local/share/pipx）；
    判据二是包路径里出现 `pipx/venvs`，兜住从别处解释器 import 到该包的情形。

    必须先于 pip 判定：pipx venv 里的包路径同样含 site-packages，但那个 venv
    **默认不装 pip**，走 `python -m pip` 升级必然报 "No module named pip"。
    """
    if os.path.isfile(os.path.join(os.path.abspath(sys.prefix), "pipx_metadata.json")):
        return True
    return _PIPX_PATH_MARKER in pkg_dir


def detect_channel() -> Channel:
    """按 corral 包自身安装路径判定发布渠道：brew（Homebrew tap）/ pipx（隔离环境）/
    pip（用户或系统 site-packages）/ dev（源码检出或 editable 安装，无法一键升级）。"""
    import corral

    pkg_dir = os.path.dirname(os.path.abspath(corral.__file__))
    if any(marker in pkg_dir for marker in _BREW_MARKERS):
        return "brew"
    checkout = find_checkout_root(pkg_dir)
    if checkout is not None and is_loaded_from_checkout(checkout):
        return "dev"
    if _is_pipx_install(pkg_dir):
        return "pipx"
    site_dirs = [os.path.abspath(p) for p in _site_packages_dirs()]
    if any(pkg_dir.startswith(d) for d in site_dirs) or "site-packages" in pkg_dir:
        return "pip"
    return "dev"


_CELLAR_PATH = re.compile(r"^(?P<prefix>.*)/Cellar/(?P<formula>[^/]+)/[^/]+(?P<rest>/.*)?$")
_VERSION_LINE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.MULTILINE)


def stable_install_path(path: str) -> str:
    """Map a Homebrew versioned Cellar path to its ``opt`` link; other paths unchanged.

    Homebrew deletes the previous Cellar version after an upgrade, so anything that
    outlives one process (autostart units, re-exec targets) must use the opt link.
    """
    match = _CELLAR_PATH.match(path)
    if not match:
        return path
    opt = f"{match['prefix']}/opt/{match['formula']}"
    if not os.path.isdir(opt):
        return path
    return opt + (match["rest"] or "")


def stable_interpreter() -> str:
    """Interpreter path that keeps pointing at the current install across upgrades."""
    exe = stable_install_path(sys.executable)
    return exe if os.path.exists(exe) else sys.executable


_BASELINE_SOURCE: tuple[str, tuple[int, int, int]] | None = None


def _source_fingerprint(package_root: str) -> tuple[int, int, int]:
    """Compute (max_mtime_ns, py_file_count, total_bytes) for an editable tree."""
    max_mtime = 0
    count = 0
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(package_root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__" and not d.startswith(".")]
        for filename in filenames:
            if not filename.endswith(".py"):
                continue
            try:
                st = os.stat(os.path.join(dirpath, filename))
            except OSError:
                continue
            count += 1
            total_size += st.st_size
            if st.st_mtime_ns > max_mtime:
                max_mtime = st.st_mtime_ns
    return max_mtime, count, total_size


def note_loaded_source() -> None:
    """Record the startup Python source fingerprint when running from an editable checkout."""
    global _BASELINE_SOURCE
    pkg = package_file()
    pkg_dir = os.path.dirname(pkg)
    root = find_checkout_root(pkg_dir)
    if not root or not is_loaded_from_checkout(root):
        return
    _BASELINE_SOURCE = (pkg_dir, _source_fingerprint(pkg_dir))


def editable_source_changed() -> bool:
    """Whether an editable checkout's Python sources changed on disk since startup.

    This is advisory only. The running process keeps serving the modules it
    imported, so an edit never forces a restart: a re-exec on every save evicts
    every connected client's channels and terminal streams, and can load a
    half-written module set while the tree is being edited.
    """
    global _BASELINE_SOURCE
    pkg = package_file()
    pkg_dir = os.path.dirname(pkg)
    root = find_checkout_root(pkg_dir)
    if not root or not is_loaded_from_checkout(root):
        return False
    current = _source_fingerprint(pkg_dir)
    if _BASELINE_SOURCE is None or _BASELINE_SOURCE[0] != pkg_dir:
        _BASELINE_SOURCE = (pkg_dir, current)
        return False
    return current != _BASELINE_SOURCE[1]


def install_replaced() -> bool:
    """Whether the package this process loaded was replaced or removed on disk.

    True when the loaded ``corral/__init__.py`` is gone (Homebrew cleaned up the old
    Cellar), reports another version (pipx/pip reinstalled in place), or the Homebrew
    opt link now resolves to a different Cellar version than ``sys.prefix``.

    Editable-checkout edits are deliberately excluded; ``editable_source_changed``
    reports them for a hint only.
    """
    import corral

    try:
        with open(package_file(), encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return True
    match = _VERSION_LINE.search(text)
    if match and match.group(1) != corral.__version__:
        return True
    prefix = os.path.abspath(sys.prefix)
    stable = stable_install_path(prefix)
    return stable != prefix and os.path.realpath(stable) != os.path.realpath(prefix)


def package_file() -> str:
    import corral

    return os.path.abspath(corral.__file__)


def find_checkout_root(start: str | None = None) -> str | None:
    """自 start（默认 cwd）向上找含 pyproject.toml + src/corral 的源码根。"""
    cur = os.path.abspath(start or os.getcwd())
    for _ in range(10):
        pyproject = os.path.join(cur, "pyproject.toml")
        init = os.path.join(cur, "src", "corral", "__init__.py")
        if os.path.isfile(pyproject) and os.path.isfile(init):
            try:
                with open(pyproject, encoding="utf-8") as fh:
                    text = fh.read(400)
                if 'name = "corral"' in text or "name = 'corral'" in text:
                    return cur
            except OSError:
                pass
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def is_loaded_from_checkout(checkout_root: str | None = None) -> bool:
    """当前 import 的 corral 是否来自给定（或 cwd 探测到的）源码树。"""
    root = checkout_root if checkout_root is not None else find_checkout_root()
    if not root:
        return False
    pkg = package_file()
    src = os.path.join(os.path.abspath(root), "src", "corral")
    try:
        return os.path.commonpath([pkg, src]) == src
    except ValueError:
        return False


def stale_source_warning(cwd: str | None = None) -> str | None:
    """在 corral 源码树内开发，但实际加载的是别处的安装副本时返回告警；否则 None。

    普通 pipx/brew 用户不在仓库里跑，不会触发。
    """
    root = find_checkout_root(cwd)
    if root is None:
        return None
    if is_loaded_from_checkout(root):
        return None
    script = os.path.join(root, "scripts", "dev-install.sh")
    return (
        f"正在仓库 {root} 中开发，但当前进程加载的是 {package_file()}，"
        f"改源码不会生效。请运行: bash {script} ，然后重启 TUI。"
    )


def install_report(cwd: str | None = None) -> dict:
    """供 diagnose / --version：版本、路径、渠道、是否与 cwd 源码树一致。"""
    import corral

    root = find_checkout_root(cwd)
    pkg = package_file()
    channel = detect_channel()
    loaded_root = root or find_checkout_root(os.path.dirname(pkg))
    from_checkout = is_loaded_from_checkout(loaded_root) if loaded_root else False
    editable_like = channel == "dev" or from_checkout
    warning = stale_source_warning(cwd)
    hints: list[str] = []
    if warning:
        hints.append(warning)
    elif root and not from_checkout:
        hints.append(
            f"开发安装请运行: bash {os.path.join(root, 'scripts', 'dev-install.sh')}"
        )
    elif not editable_like and channel in ("pip", "pipx"):
        hints.append(
            "若在改仓库源码，请用 scripts/dev-install.sh 做 editable 安装，"
            "不要只 force-reinstall 非 -e 副本"
        )
    return {
        "version": corral.__version__,
        "package_file": pkg,
        "python": sys.executable,
        "channel": channel,
        "checkout_root": root,
        "loaded_from_checkout": from_checkout,
        "editable_like": editable_like,
        "stale_source_warning": warning,
        "hints": hints,
    }


def _site_packages_dirs() -> list[str]:
    dirs: list[str] = []
    try:
        dirs.append(site.getusersitepackages())
    except Exception:
        pass
    try:
        dirs.extend(site.getsitepackages())
    except Exception:
        pass
    return [d for d in dirs if d]


def _is_user_site(pkg_dir: str) -> bool:
    try:
        user_site = os.path.abspath(site.getusersitepackages())
    except Exception:
        return False
    return pkg_dir.startswith(user_site)


def is_updatable(channel: Channel | None = None) -> bool:
    channel = channel or detect_channel()
    return channel in ("brew", "pipx", "pip")


# ---- 安装源：优先 Release 里的预编译包，源码兜底 ----
# corral 带 Rust 扩展，从源码装要求本机有完整 Rust 工具链，绝大多数用户没有。
# Release 已按平台附了 cp310-abi3 预编译包（与 install.sh 同一套匹配规则），
# 自动更新必须走同一条路，否则一键更新在干净机器上必然编译失败。

# ---- SessKit 预装：SessKit 尚未上 PyPI，任何 pip 解析路径都必须先给 pip
# 一个直链来源，否则 `sesskit>=…` 在 PyPI 上永远找不到（2026-09-30 v0.24.237
# Linux 更新实踩）。唯一权威是 scripts/sesskit_dep.py；updater 随包发到用户
# 机器、手边没有 scripts/，只能在这里镜像 pin。升级 SessKit 时两处同步改，
# 并同步 install.sh 的 curl|bash 硬编码 fallback。
_SESSKIT_VERSION = "0.3.18"
_SESSKIT_PURE_WHEEL_NAME = f"sesskit-{_SESSKIT_VERSION}-py3-none-any.whl"
_SESSKIT_PURE_WHEEL_SHA256 = "4dbaba47e103f900d4056ca23da5305e30e5bc42db4cf93d630d3d52956f935d"
_SESSKIT_MACOS_WHEEL_NAME = (
    f"sesskit-{_SESSKIT_VERSION}-cp310-abi3-"
    "macosx_10_12_x86_64.macosx_11_0_arm64.macosx_10_12_universal2.whl"
)
_SESSKIT_MACOS_WHEEL_SHA256 = "392723a29d0a5ad43f34091cc40a3fecbaa4f95a866233558d1a5bf096b0f572"


def _select_sesskit_wheel(platform_name: str | None = None) -> tuple[str, str, str]:
    plat = sys.platform if platform_name is None else platform_name
    if plat == "darwin":
        name, sha = _SESSKIT_MACOS_WHEEL_NAME, _SESSKIT_MACOS_WHEEL_SHA256
    else:
        name, sha = _SESSKIT_PURE_WHEEL_NAME, _SESSKIT_PURE_WHEEL_SHA256
    url = f"https://github.com/x0c/sesskit/releases/download/v{_SESSKIT_VERSION}/{name}"
    return name, url, sha


_SESSKIT_WHEEL_NAME, _SESSKIT_WHEEL_URL, _SESSKIT_WHEEL_SHA256 = _select_sesskit_wheel()

# ---- agent-session-control 预装：同样尚未上 PyPI，权威是 scripts/control_dep.py ----
_CONTROL_VERSION = "0.1.4"
_CONTROL_WHEEL_NAME = f"agent_session_control-{_CONTROL_VERSION}-py3-none-any.whl"
_CONTROL_WHEEL_URL = (
    f"https://github.com/x0c/agent-session-control/releases/download/"
    f"v{_CONTROL_VERSION}/{_CONTROL_WHEEL_NAME}"
)
_CONTROL_WHEEL_SHA256 = "780062cff852f6adef82c94a7057f7d95c8d8cd8768e1e96a1bfa4c9b8ea2392"


def sesskit_wheel_requirement(platform_name: str | None = None) -> str:
    """pip 可直接安装的 SessKit 直链（含 digest，与 sesskit_dep.py 同源）。"""
    if platform_name is None:
        return f"sesskit @ {_SESSKIT_WHEEL_URL}#sha256={_SESSKIT_WHEEL_SHA256}"
    _name, url, sha = _select_sesskit_wheel(platform_name)
    return f"sesskit @ {url}#sha256={sha}"


def control_wheel_requirement() -> str:
    """Return the pinned direct URL + SHA-256 requirement for agent-session-control."""
    return f"agent-session-control @ {_CONTROL_WHEEL_URL}#sha256={_CONTROL_WHEEL_SHA256}"


def _download_verified_wheel(filename: str, url: str, sha256: str) -> str | None:
    """Download a pinned wheel into CACHE_DIR after verifying its SHA-256 digest."""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        dest = os.path.join(CACHE_DIR, filename)
        if os.path.isfile(dest):
            with open(dest, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() == sha256:
                    return dest
        req = urllib.request.Request(
            url, headers={"User-Agent": "corral-updater"}
        )
        with urllib.request.urlopen(req, timeout=_ASSET_TIMEOUT) as resp:
            data = resp.read()
        if hashlib.sha256(data).hexdigest() != sha256:
            return None
        tmp_path = dest + f".tmp.{os.getpid()}"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(data)
            os.replace(tmp_path, dest)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return None
        return dest
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def _ensure_sesskit_wheel() -> str | None:
    """把 pin 住的 SessKit wheel 取到本地缓存并校验 digest，返回文件路径。

    给更新子进程当 `PIP_FIND_LINKS` 用：pipx 1.0.0 会把 `--pip-args` 的值按
    空格拆散，`sesskit @ <url>` 这类带空格的直链传进去会被切碎（2026-09-30
    实踩 `@` 被当成独立 requirement），而本地路径无空格、两种拆分都安全。
    任何失败（无网、校验不对）一律返回 None，由调用方降级为旧行为，绝不抛异常。
    """
    return _download_verified_wheel(_SESSKIT_WHEEL_NAME, _SESSKIT_WHEEL_URL, _SESSKIT_WHEEL_SHA256)


def _ensure_control_wheel() -> str | None:
    """Download and verify the pinned agent-session-control wheel into CACHE_DIR."""
    return _download_verified_wheel(_CONTROL_WHEEL_NAME, _CONTROL_WHEEL_URL, _CONTROL_WHEEL_SHA256)

def _wheel_patterns(version: str) -> list[re.Pattern]:
    """按当前系统 / 架构给出候选包名正则，越靠前越优先。"""
    ver = re.escape(version)
    system = platform.system()
    machine = platform.machine().lower()
    arch = {
        "x86_64": "x86_64", "amd64": "x86_64",
        "arm64": "aarch64", "aarch64": "aarch64",
    }.get(machine)
    if system == "Darwin":
        # macOS 侧发的是 universal2，一份同时覆盖 Intel 与 Apple Silicon
        return [re.compile(rf"^corral-{ver}-cp310-abi3-macosx_.*universal2\.whl$")]
    if system == "Linux" and arch:
        musl = platform.libc_ver()[0] != "glibc" and bool(glob.glob("/lib/ld-musl-*.so.1"))
        family = "musllinux_1_2" if musl else "manylinux_2_17"
        # auditwheel 会同时附加新旧兼容标签，如 manylinux_2_17_x86_64.manylinux2014_x86_64
        return [re.compile(rf"^corral-{ver}-cp310-abi3-{family}_{arch}(\.\w+)?\.whl$")]
    return []


def release_asset_url(latest_tag: str, timeout: float = _ASSET_TIMEOUT) -> str | None:
    """查该 tag 的 Release 里适配本机的预编译包下载地址；查不到一律返回 None。"""
    patterns = _wheel_patterns(latest_tag.lstrip("vV"))
    if not patterns:
        return None
    try:
        req = urllib.request.Request(
            TAG_RELEASE_URL.format(tag=f"v{latest_tag.lstrip('vV')}"),
            headers={"Accept": "application/vnd.github+json", "User-Agent": "corral-updater"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assets = payload.get("assets") or []
    except (urllib.error.URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError):
        return None
    for pattern in patterns:
        for asset in assets:
            name = str(asset.get("name") or "")
            url = asset.get("browser_download_url")
            if url and pattern.match(name):
                return str(url)
    return None


def install_spec(latest_tag: str) -> str:
    """pip / pipx 要安装的目标：优先预编译包，没有匹配时退回源码（需 Rust 工具链）。"""
    return release_asset_url(latest_tag) or f"git+https://github.com/{REPO}.git@v{latest_tag}"


def update_command(
    latest_tag: str, channel: Channel | None = None, *, spec: str | None = None
) -> list[str] | None:
    """返回执行就地升级的命令；dev 渠道无法自动升级，返回 None。"""
    channel = channel or detect_channel()
    if channel == "brew":
        return ["brew", "upgrade", "x0c/tap/corral"]
    if channel in ("pipx", "pip"):
        target = spec or install_spec(latest_tag)
        if channel == "pipx":
            # pipx 隔离环境里没有 pip，只能让 pipx 自己覆盖安装；--force 是覆盖
            # 已有同名应用的必需参数，pipx 会从包名推断应用名并重建 venv。
            # SessKit 预装不走 --pip-args（pipx 1.0.0 会按空格拆散它的值，带空格
            # 的直链会被切碎），而由 run_update 经 PIP_FIND_LINKS 给内部 pip 指路。
            return [shutil.which("pipx") or "pipx", "install", "--force", target]
        import corral

        pkg_dir = os.path.dirname(os.path.abspath(corral.__file__))
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade"]
        if _is_user_site(pkg_dir):
            cmd.append("--user")
        # SessKit 与 agent-session-control 不在 PyPI：同一条 pip 命令里把直链一起带上，
        # pip 用直链满足依赖，不再去 PyPI 找（2026-09-30 v0.24.237 更新实踩）。
        cmd += [control_wheel_requirement(), sesskit_wheel_requirement(), target]
        return cmd
    return None


_PREFETCH_TIMEOUT = 180.0  # 秒；后台预热线程专用：wheel 几十 MB，慢网络也该下完
_BREW_FORMULA = "x0c/tap/corral"


def _download_to_cache(url: str, filename: str, timeout: float = _PREFETCH_TIMEOUT) -> str | None:
    """把 url 原样下到缓存目录并原子落盘，返回文件路径；任何失败返回 None。

    与 `_ensure_sesskit_wheel` 同一惯用法（tmp 写完再 `os.replace`），区别是这里
    没有上游 digest 可验：只校验非空 + Content-Length 一致（服务端给了的话）。
    坏包会在安装时自然报错走失败态，不毒化后续安装（下次预热覆盖重下）。
    """
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        dest = os.path.join(CACHE_DIR, filename)
        req = urllib.request.Request(url, headers={"User-Agent": "corral-updater"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            headers = getattr(resp, "headers", None)
            expected = headers.get("Content-Length") if headers is not None else None
            data = resp.read()
        if not data:
            return None
        if expected is not None:
            try:
                if len(data) != int(expected):
                    return None
            except ValueError:
                return None
        tmp_path = dest + f".tmp.{os.getpid()}"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(data)
            os.replace(tmp_path, dest)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return None
        return dest
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def prepare_stage(latest_tag: str, channel: Channel | None = None) -> str | None:
    """后台预热：把升级要花的下载时间提前花掉，返回可直接安装的本地目标。

    pip/pipx：解析预编译包并下载到缓存（顺手把 SessKit wheel 也预热进缓存，
    免得点击后还为它再等一次 DNS+下载）。源码兜底（git+https）不预热——为一次
    预热克隆整个仓库不划算，点击后走旧路径。

    brew：不管（`brew upgrade` 的下载由 brew 自己管），走 `prewarm_brew()`。

    任何失败一律返回 None，调用方降级为旧行为，绝不抛异常。只做网络 I/O，
    不碰现役安装目录，后台跑安全。
    """
    channel = channel or detect_channel()
    if channel not in ("pip", "pipx"):
        return None
    try:
        target = install_spec(latest_tag)
    except Exception:  # noqa: BLE001 - 预热失败只降级，不阻断提示
        return None
    if not target.endswith(".whl"):
        return None
    filename = target.rsplit("/", 1)[-1].split("?", 1)[0].split("#", 1)[0]
    if not filename.endswith(".whl") or "/" in filename or not filename:
        return None
    dest = os.path.join(CACHE_DIR, filename)
    if not (os.path.isfile(dest) and os.path.getsize(dest) > 0):
        if _download_to_cache(target, filename) is None:
            return None
    _ensure_sesskit_wheel()
    _ensure_control_wheel()
    return dest


def prewarm_brew(timeout: float = _PREFETCH_TIMEOUT) -> bool:
    """brew 渠道的后台预热：tap 刷新 + bottle 预取，只下不装。

    `brew update`/`brew fetch` 都不替换现役 Cellar，后台跑安全。tap 刷新与 bottle
    预取都成功才返回 True（离线时 fetch 可能命中旧 bottle，那不算备好）。任何失败
    返回 False，调用方当没预热过，绝不抛异常。
    """
    env = os.environ.copy()
    env.pop("HOMEBREW_NO_AUTO_UPDATE", None)
    try:
        update = subprocess.run(
            ["brew", "update"], capture_output=True, text=True,
            timeout=min(timeout, 120), env=env,
        )
        fetch = subprocess.run(
            ["brew", "fetch", _BREW_FORMULA], capture_output=True, text=True,
            timeout=timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return update.returncode == 0 and fetch.returncode == 0


def _brew_installed_version() -> tuple[int, ...] | None:
    """查询 Homebrew 中 corral 实际已安装的最高版本；查不到返回 None（此时不阻断，
    避免把「查询失败」误判成「升级失败」）。"""
    try:
        result = subprocess.run(
            ["brew", "list", "--versions", "x0c/tap/corral"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    # 输出形如 "corral 0.20.0 0.21.0"：首列是包名，其余是保留在本机的各版本
    versions = [_version_tuple(tok) for tok in (result.stdout or "").split()[1:]]
    versions = [v for v in versions if v != (0,)]
    return max(versions) if versions else None


def run_update(latest_tag: str, channel: Channel | None = None, *, spec: str | None = None) -> tuple[bool, str]:
    """跑升级命令；返回 (是否成功, 合并输出摘要)。dev 渠道直接失败。

    spec 是 `prepare_stage` 预热好的本地安装目标：文件还在就直接用它装
    （省掉再次解析 + 下载），丢了/坏了就当没给过，走旧的在线路径。
    pipx 渠道的坑：pipx venv 里没有 pip，任何 `python -m pip` 路线都会以
    "No module named pip" 失败，必须交给 pipx 自己覆盖安装。

    brew 渠道的两个坑都在这里兜住：
    1. 用户 shell 里常设 `HOMEBREW_NO_AUTO_UPDATE=1` 提速；子进程继承后
       `brew upgrade` 不刷新 tap，永远看不到刚发布的新配方 → 空跑退出 0（假成功）。
       这里为 brew 子进程强制去掉该变量，放开自动刷新。
    2. 即便如此，`brew upgrade` 什么都没升级也退出 0；必须核实实际安装版本确已
       到位，否则会误报「更新完成」，用户重启后仍是旧版本。
    """
    channel = channel or detect_channel()
    if channel == "pipx" and shutil.which("pipx") is None:
        return False, (
            "找不到 pipx 命令：corral 装在 pipx 隔离环境里，只能由 pipx 自己升级。"
            "请确认 pipx 在 PATH 中后重试，或手动执行：pipx upgrade corral"
        )
    cmd = update_command(latest_tag, channel, spec=spec if spec and os.path.isfile(spec) else None)
    if cmd is None:
        return False, "当前安装方式（源码/开发安装）不支持一键更新"
    env = os.environ.copy()
    if channel == "brew":
        env.pop("HOMEBREW_NO_AUTO_UPDATE", None)
    if channel in ("pipx", "pip") and "PIP_FIND_LINKS" not in env:
        # SessKit 与 agent-session-control 不在 PyPI：给 pip 系更新指一条本地 find-links，
        # 让内部 pip 用缓存 wheel 满足依赖。取不到缓存就降级为旧行为，错误自然冒出。
        # 用户显式设过的 PIP_FIND_LINKS 优先，不覆盖。
        wheels = [path for path in (_ensure_sesskit_wheel(), _ensure_control_wheel()) if path]
        if wheels:
            env["PIP_FIND_LINKS"] = os.path.dirname(wheels[0])
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=300, env=env,
        )
        output = ((result.stdout or "") + (result.stderr or "")).strip()[-4000:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if result.returncode != 0:
        return False, output
    if channel == "brew":
        target_ver = _version_tuple(latest_tag)
        installed = _brew_installed_version()
        if installed is not None and installed < target_ver:
            try:
                subprocess.run(
                    ["brew", "update"], capture_output=True, text=True, timeout=120, env=env,
                )
                retry = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=300, env=env,
                )
                extra = ((retry.stdout or "") + (retry.stderr or "")).strip()
                if extra:
                    output = (output + "\n" + extra).strip()[-4000:]
            except (OSError, subprocess.TimeoutExpired):
                pass
            installed = _brew_installed_version()
        if installed is not None and installed < target_ver:
            hint = "brew 未升级到最新版本，本地配方可能过期。请手动执行：brew update && brew upgrade x0c/tap/corral"
            return False, (output + "\n" + hint).strip()
    return True, output


# ---- 更新检查状态（当天忽略过就不再弹，次日恢复） ----

def _load_state() -> dict:
    if not os.path.isfile(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(state: dict) -> None:
    """原子写：与 titles.py 的 save_cache 同一惯用法，避免并发读到半截 JSON。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp_path = STATE_FILE + f".tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _today() -> str:
    return date.today().isoformat()


def should_prompt(latest: str) -> bool:
    """latest 严格新于当前版本、且不满足"今天已经忽略过这个版本"时才应该弹窗。"""
    if not is_newer(latest):
        return False
    state = _load_state()
    return not (state.get("dismissed_version") == latest and state.get("dismissed_date") == _today())


def mark_dismissed(version: str) -> None:
    _save_state({"dismissed_version": version, "dismissed_date": _today()})


# ---- Mac 客户端同步与守护进程重启 ----

def _parse_codesign_metadata(output: str) -> tuple[str | None, bool]:
    team_id: str | None = None
    has_dev_id = False
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("TeamIdentifier="):
            candidate = line.split("=", 1)[1].strip()
            if candidate and candidate != "not set":
                team_id = candidate
        elif line.startswith("Authority=") and "Developer ID Application" in line:
            has_dev_id = True
    return team_id, has_dev_id


def _read_app_plist(app_path: str) -> dict | None:
    plist_path = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist_path):
        return None
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def detect_installed_mac_app(app_path: str = MAC_APP_PATH) -> dict | None:
    """Return metadata for the official Developer ID ``/Applications/Corral.app``, if present."""
    if sys.platform != "darwin":
        return None
    plist = _read_app_plist(app_path)
    if not plist or plist.get("CFBundleIdentifier") != MAC_BUNDLE_ID:
        return None
    version = str(plist.get("CFBundleShortVersionString") or "").strip()
    build = str(plist.get("CFBundleVersion") or "").strip()
    if not version or not build:
        return None
    try:
        sig = subprocess.run(
            ["codesign", "-dv", "--verbose=2", app_path],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if sig.returncode != 0:
        return None
    team_id, has_dev_id = _parse_codesign_metadata((sig.stdout or "") + "\n" + (sig.stderr or ""))
    if not has_dev_id or not team_id:
        return None
    channel = "direct"
    if shutil.which("brew"):
        try:
            cask = subprocess.run(
                ["brew", "list", "--cask", "--versions", "corral-mac"],
                capture_output=True, text=True, timeout=15,
            )
            if cask.returncode == 0 and (cask.stdout or "").strip():
                channel = "brew_cask"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {
        "path": app_path,
        "version": version,
        "build": build,
        "team_id": team_id,
        "channel": channel,
    }


def _resolve_updated_corral_command(channel: Channel) -> list[str]:
    if channel in ("pip", "pipx"):
        candidate = os.path.join(os.path.dirname(stable_interpreter()), "corral")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return [candidate]
    found = shutil.which("corral")
    if found:
        return [found]
    return [stable_interpreter(), "-m", "corral"]


def restart_remote_after_update(
    target_version: str | None = None, channel: Channel | None = None
) -> bool:
    """Restart a running wanted ``corral remote`` daemon after an in-place upgrade."""
    try:
        from corral.remote import autostart as remote_autostart
        from corral.remote import cli as remote_cli
        from corral.remote import config as remote_config
    except ImportError:
        return False

    try:
        if not remote_autostart.autostart_allowed():
            return False
        running = remote_config.read_pid()
        if not running or not remote_config.load_state().wanted:
            return False
        snapshot = remote_config.read_status_snapshot() or {}
        host_version = str(snapshot.get("version") or "0")
        if target_version and not is_newer(target_version, _version_tuple(host_version)):
            return False
        cmd = _resolve_updated_corral_command(channel or detect_channel())
        res = subprocess.run(
            [*cmd, "remote", "on", "--force", "--json"],
            capture_output=True, text=True, timeout=30,
        )
        if res.returncode == 0:
            return True
        return bool(remote_cli.restart_if_outdated())
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError):
        return False


def _mac_app_pids(app_path: str) -> list[int]:
    prefix = os.path.abspath(app_path) + "/Contents/MacOS/"
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    pids: list[int] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        pid_text, comm = parts
        if comm.startswith(prefix) and pid_text.isdigit():
            pids.append(int(pid_text))
    return pids


def _verify_staged_mac_app(
    app_dir: str, expected_team_id: str, expected_version: str, min_build: int
) -> tuple[bool, str]:
    try:
        strict = subprocess.run(
            ["codesign", "--verify", "--deep", "--strict", app_dir],
            capture_output=True, text=True, timeout=30,
        )
        if strict.returncode != 0:
            return False, "codesign verification failed"
        sig = subprocess.run(
            ["codesign", "-dv", "--verbose=2", app_dir],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if sig.returncode != 0:
        return False, "codesign metadata unavailable"
    team_id, has_dev_id = _parse_codesign_metadata((sig.stdout or "") + "\n" + (sig.stderr or ""))
    if not has_dev_id or team_id != expected_team_id:
        return False, "signing team mismatch"
    plist = _read_app_plist(app_dir)
    if not plist or plist.get("CFBundleIdentifier") != MAC_BUNDLE_ID:
        return False, "bundle identifier mismatch"
    if str(plist.get("CFBundleShortVersionString") or "") != expected_version:
        return False, "bundle version mismatch"
    try:
        if int(str(plist.get("CFBundleVersion") or "0")) < min_build:
            return False, "bundle build older than installed"
    except ValueError:
        return False, "invalid bundle build number"
    return True, ""


def _fetch_mac_zip_asset(version: str) -> tuple[str, str | None] | None:
    try:
        req = urllib.request.Request(
            MAC_TAG_RELEASE_URL.format(version=version),
            headers={"Accept": "application/vnd.github+json", "User-Agent": "corral-updater"},
        )
        with urllib.request.urlopen(req, timeout=_ASSET_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError, json.JSONDecodeError):
        return None
    expected_name = f"Corral-{version}.zip"
    for asset in payload.get("assets") or []:
        if str(asset.get("name") or "") == expected_name and asset.get("browser_download_url"):
            digest = asset.get("digest")
            sha = str(digest).split(":", 1)[1] if isinstance(digest, str) and digest.startswith("sha256:") else None
            return str(asset["browser_download_url"]), sha
    return None


def _relaunch_mac_app(app_path: str) -> None:
    try:
        subprocess.Popen(["open", app_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def sync_mac_app(target_version: str) -> str | None:
    """Upgrade an older official ``/Applications/Corral.app`` to match ``target_version``."""
    from corral.i18n import t

    if sys.platform != "darwin" or os.environ.get("CORRAL_UPDATE_NO_MAC") == "1":
        return None
    target = target_version.strip().lstrip("vV")
    installed = detect_installed_mac_app()
    if not installed or _version_tuple(installed["version"]) >= _version_tuple(target):
        return None

    was_running = bool(_mac_app_pids(installed["path"]))
    if installed["channel"] == "brew_cask" and shutil.which("brew"):
        env = os.environ.copy()
        env.pop("HOMEBREW_NO_AUTO_UPDATE", None)
        try:
            subprocess.run(["brew", "update"], capture_output=True, text=True, timeout=120, env=env)
            subprocess.run(
                ["brew", "upgrade", "--cask", "--greedy", "x0c/tap/corral-mac"],
                capture_output=True, text=True, timeout=300, env=env,
            )
            after = detect_installed_mac_app(installed["path"])
            if after and _version_tuple(after["version"]) >= _version_tuple(target):
                if was_running:
                    _relaunch_mac_app(installed["path"])
                return t("update.mac_synced", version=after["version"])
        except (OSError, subprocess.TimeoutExpired):
            pass

    asset = _fetch_mac_zip_asset(target)
    if asset is None:
        return t("update.mac_not_published", version=target)
    url, expected_sha = asset
    parent_dir = os.path.dirname(installed["path"])
    if not (os.access(parent_dir, os.W_OK) and os.access(installed["path"], os.W_OK)):
        return t("update.mac_sync_failed", version=target, reason="permission denied")

    try:
        with tempfile.TemporaryDirectory(dir=parent_dir, prefix=".corral-sync-") as tmp_dir:
            zip_path = os.path.join(tmp_dir, f"Corral-{target}.zip")
            req = urllib.request.Request(url, headers={"User-Agent": "corral-updater"})
            with urllib.request.urlopen(req, timeout=_PREFETCH_TIMEOUT) as resp:
                data = resp.read()
            if not data or (expected_sha and hashlib.sha256(data).hexdigest() != expected_sha):
                return t("update.mac_sync_failed", version=target, reason="download checksum mismatch")
            with open(zip_path, "wb") as fh:
                fh.write(data)
            extract_dir = os.path.join(tmp_dir, "extract")
            os.makedirs(extract_dir, exist_ok=True)
            ditto = subprocess.run(
                ["ditto", "-x", "-k", zip_path, extract_dir],
                capture_output=True, text=True, timeout=120,
            )
            if ditto.returncode != 0:
                return t("update.mac_sync_failed", version=target, reason="archive extract failed")
            staged_app = os.path.join(extract_dir, "Corral.app")
            if not os.path.isdir(staged_app):
                return t("update.mac_sync_failed", version=target, reason="Corral.app missing in zip")
            try:
                min_build = int(installed["build"])
            except ValueError:
                min_build = 0
            ok, reason = _verify_staged_mac_app(staged_app, installed["team_id"], target, min_build)
            if not ok:
                return t("update.mac_sync_failed", version=target, reason=reason)

            pids = _mac_app_pids(installed["path"])
            for pid in pids:
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
            if pids:
                for _ in range(20):
                    if not _mac_app_pids(installed["path"]):
                        break
                    time.sleep(0.1)
            backup = os.path.join(parent_dir, f".Corral.app.backup.{os.getpid()}")
            if os.path.exists(backup):
                shutil.rmtree(backup, ignore_errors=True)
            os.replace(installed["path"], backup)
            try:
                shutil.move(staged_app, installed["path"])
            except Exception as exc:  # noqa: BLE001 - restore working bundle on swap failure
                if not os.path.exists(installed["path"]) and os.path.exists(backup):
                    os.replace(backup, installed["path"])
                return t("update.mac_sync_failed", version=target, reason=str(exc))
            shutil.rmtree(backup, ignore_errors=True)
            if was_running:
                _relaunch_mac_app(installed["path"])
            return t("update.mac_synced", version=target)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return t("update.mac_sync_failed", version=target, reason=str(exc))


def update_status() -> dict:
    """Collect read-only CLI install and macOS client sync status."""
    report = install_report()
    return {
        "cli": {
            "version": ".".join(map(str, current_version())),
            "channel": report["channel"],
            "updatable": is_updatable(report["channel"]),
            "editable_like": report["editable_like"],
            "package_file": report["package_file"],
        },
        "mac_app": detect_installed_mac_app(),
        "brew_available": shutil.which("brew") is not None,
    }


# ---- `corral update` 终端子命令 ----

def _emit_cli_update_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def cli_update(
    target_version: str | None = None,
    *,
    status_only: bool = False,
    json_mode: bool = False,
    sync_mac: bool = True,
) -> int:
    """终端手动升级与状态查询入口，返回进程退出码。"""
    from corral.i18n import t

    if status_only:
        status = update_status()
        if json_mode:
            _emit_cli_update_json({"ok": True, **status})
        else:
            cli_info = status["cli"]
            print(f"CLI: v{cli_info['version']} ({cli_info['channel']})")
            mac_info = status.get("mac_app")
            if mac_info:
                print(f"Mac: v{mac_info['version']} ({mac_info['channel']})")
            else:
                print("Mac: not installed")
        return 0

    channel = detect_channel()
    if not is_updatable(channel):
        msg = t("update.cli_dev_hint", repo=REPO)
        if json_mode:
            _emit_cli_update_json({"ok": False, "code": "dev_install", "channel": channel, "message": msg})
        else:
            print(msg)
        return 1

    latest = target_version.strip().lstrip("vV") if target_version else fetch_latest()
    if not latest:
        msg = t("update.cli_check_failed")
        if json_mode:
            _emit_cli_update_json({"ok": False, "code": "check_failed", "channel": channel, "message": msg})
        else:
            print(msg)
        return 1

    current = current_version()
    current_str = ".".join(map(str, current))
    if not is_newer(latest, current):
        mac_note = None
        if sync_mac and os.environ.get("CORRAL_UPDATE_NO_MAC") != "1":
            sync_target = latest if target_version is None else current_str
            mac_note = sync_mac_app(sync_target)
        msg = t("update.cli_latest", version=current_str)
        if json_mode:
            _emit_cli_update_json({
                "ok": True,
                "version": current_str,
                "target": latest,
                "channel": channel,
                "changed": False,
                "mac_sync": mac_note,
                "message": msg,
            })
        else:
            print(msg)
            if mac_note:
                print(mac_note)
        return 0

    if not json_mode:
        print(t("update.cli_updating", version=latest))
    ok, output = run_update(latest, channel)
    if not ok:
        msg = t("update.cli_failed")
        if json_mode:
            _emit_cli_update_json({
                "ok": False,
                "code": "update_failed",
                "version": current_str,
                "target": latest,
                "channel": channel,
                "output": output,
                "message": msg,
            })
        else:
            if output:
                print(output)
            print(msg)
        return 1

    remote_restarted = restart_remote_after_update(latest, channel=channel)
    mac_note = None
    if sync_mac and os.environ.get("CORRAL_UPDATE_NO_MAC") != "1":
        mac_note = sync_mac_app(latest)
    msg = t("update.cli_updated", version=latest)
    if json_mode:
        _emit_cli_update_json({
            "ok": True,
            "version": latest,
            "channel": channel,
            "changed": True,
            "remote_restarted": remote_restarted,
            "mac_sync": mac_note,
            "output": output,
            "message": msg,
        })
    else:
        if output:
            print(output)
        if mac_note:
            print(mac_note)
        print(msg)
    return 0
