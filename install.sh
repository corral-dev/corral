#!/usr/bin/env bash
# 一键安装 corral（无需 Homebrew；适用于未装 Homebrew 的全新 macOS 或 Linux）。
# 用法：curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash
set -euo pipefail

REPO="${CORRAL_REPO:-corral-dev/corral-tui}"
LOCAL_BIN="${HOME}/.local/bin"
VENV_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/corral/venv"
TMUX_VERSION="3.8"
TMUX_SHA256_ARM64="ec926bbf28ddf55d0dc7c9791d43e03e251ddab392d763f7fbb38d4b8408d051"
TMUX_SHA256_X86_64="e7b92e51d9e9610ce80d1c477da1e6ff6a6398ea6b6b4d4ff7b19cf60f594555"

mkdir -p "$LOCAL_BIN"
export PATH="${LOCAL_BIN}:${PATH}"

if ! command -v curl >/dev/null 2>&1; then
  echo "错误：未找到 curl，无法下载安装包" >&2
  exit 1
fi

SYSTEM=$(uname -s)
MACHINE=$(uname -m)
case "$MACHINE" in
  x86_64|amd64) ARCH="x86_64" ;;
  arm64|aarch64) ARCH="aarch64" ;;
  *) echo "错误：暂不支持处理器架构 ${MACHINE}" >&2; exit 1 ;;
esac

case "$SYSTEM" in
  Darwin|Linux) ;;
  *)
    echo "错误：corral 当前只支持 macOS 与 Linux" >&2
    exit 1
    ;;
esac

verify_sha256() {
  local file="$1"
  local expected="$2"
  local actual=""
  if command -v shasum >/dev/null 2>&1; then
    actual=$(shasum -a 256 "$file" | awk '{print $1}')
  elif command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum "$file" | awk '{print $1}')
  else
    return 0
  fi
  if [ "$actual" != "$expected" ]; then
    echo "错误：校验失败 (${file})，期望 ${expected}，实际 ${actual}" >&2
    return 1
  fi
}

install_macos_tmux() {
  local tmux_arch expected_sha tarball_url tmpdir
  if [ "$ARCH" = "aarch64" ]; then
    tmux_arch="arm64"
    expected_sha="$TMUX_SHA256_ARM64"
  else
    tmux_arch="x86_64"
    expected_sha="$TMUX_SHA256_X86_64"
  fi
  tarball_url="https://github.com/tmux/tmux-builds/releases/download/v${TMUX_VERSION}/tmux-${TMUX_VERSION}-macos-${tmux_arch}.tar.gz"
  tmpdir=$(mktemp -d)
  trap 'rm -rf "$tmpdir"' RETURN
  echo "正在安装独立版 tmux ${TMUX_VERSION} ..."
  curl -fsSL -o "${tmpdir}/tmux.tar.gz" "$tarball_url"
  verify_sha256 "${tmpdir}/tmux.tar.gz" "$expected_sha"
  tar -xzf "${tmpdir}/tmux.tar.gz" -C "$tmpdir"
  install -m 755 "${tmpdir}/tmux" "${LOCAL_BIN}/tmux"
  "${LOCAL_BIN}/tmux" -V >/dev/null
}

# tmux 是硬依赖（会话托管、内嵌面板、断线保活全部建立在 tmux 之上）
if ! command -v tmux >/dev/null 2>&1; then
  if [ "$SYSTEM" = "Darwin" ]; then
    install_macos_tmux
  else
    echo "错误：corral 需要 tmux 才能运行，请先安装" >&2
    echo "  Debian/Ubuntu:  sudo apt install tmux" >&2
    echo "  Fedora:         sudo dnf install tmux" >&2
    exit 1
  fi
fi

# 优先使用 uv 创建独立 Python 3.12 虚拟环境：
# 1) 全新 macOS 无需 Xcode Command Line Tools 或 Homebrew 即可拿到 Python 3.12；
# 2) 彻底规避 PEP 668 externally-managed-environment 报错。
UV_BIN=""
if command -v uv >/dev/null 2>&1; then
  UV_BIN="$(command -v uv)"
elif [ -x "${HOME}/.local/bin/uv" ]; then
  UV_BIN="${HOME}/.local/bin/uv"
elif [ -x "${HOME}/.cargo/bin/uv" ]; then
  UV_BIN="${HOME}/.cargo/bin/uv"
fi

if [ -z "$UV_BIN" ]; then
  echo "正在准备独立 Python 运行环境 (uv) ..."
  if curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh >/dev/null 2>&1; then
    if [ -x "${HOME}/.local/bin/uv" ]; then
      UV_BIN="${HOME}/.local/bin/uv"
    elif [ -x "${HOME}/.cargo/bin/uv" ]; then
      UV_BIN="${HOME}/.cargo/bin/uv"
    elif command -v uv >/dev/null 2>&1; then
      UV_BIN="$(command -v uv)"
    fi
  fi
fi

INSTALLER_MODE=""
if [ -n "$UV_BIN" ]; then
  INSTALLER_MODE="uv"
  mkdir -p "$(dirname "$VENV_DIR")"
  if [ ! -x "${VENV_DIR}/bin/python" ]; then
    "$UV_BIN" venv "$VENV_DIR" --python 3.12 --seed
  fi
else
  # 兜底：若无法下载 uv，仅在已有真实 Python 3.10+ 时使用标准 venv。
  # 在 macOS 上跳过触发 Xcode CLT 弹窗的 /usr/bin/python3 桩。
  SYS_PY=""
  for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$cand" ] && [ -x "$cand" ] || continue
    if [ "$SYSTEM" = "Darwin" ] && [ "$cand" = "/usr/bin/python3" ]; then
      if ! xcode-select -p >/dev/null 2>&1; then
        continue
      fi
    fi
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      SYS_PY="$cand"
      break
    fi
  done
  if [ -z "$SYS_PY" ]; then
    echo "错误：未能自动安装 Python 3.10+ 运行环境，请检查网络连接后重试" >&2
    exit 1
  fi
  INSTALLER_MODE="venv"
  mkdir -p "$(dirname "$VENV_DIR")"
  if [ ! -x "${VENV_DIR}/bin/python" ]; then
    "$SYS_PY" -m venv "$VENV_DIR"
  fi
fi

VENV_PY="${VENV_DIR}/bin/python"

pip_install() {
  if [ "$INSTALLER_MODE" = "uv" ]; then
    "$UV_BIN" pip install --python "$VENV_PY" --upgrade "$@"
  else
    "$VENV_PY" -m pip install --disable-pip-version-check --no-input --upgrade "$@"
  fi
}

VERSION="${CORRAL_VERSION:-}"
if [ -z "$VERSION" ]; then
  VERSION=$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" \
    | "$VENV_PY" -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')
fi

echo "正在安装 corral ${VERSION} ..."
VERSION_NUMBER="${VERSION#v}"

# SessKit 尚未上 PyPI：与 CI / Homebrew 共用 scripts/sesskit_dep.py 的固定 Release。
# 必须先于 corral wheel 安装，否则 pip 会在 PyPI 上找不到 sesskit 而失败。
SESSKIT_REQ=""
if [ -n "${CORRAL_SESSKIT_REQUIREMENT:-}" ]; then
  SESSKIT_REQ="$CORRAL_SESSKIT_REQUIREMENT"
elif [ -f "$(dirname "$0")/scripts/sesskit_dep.py" ]; then
  SESSKIT_REQ="$("$VENV_PY" "$(dirname "$0")/scripts/sesskit_dep.py" wheel-requirement)"
fi
if [ -z "$SESSKIT_REQ" ]; then
  # Keep in sync with scripts/sesskit_dep.py (curl|bash has no local helper).
  if [ "$SYSTEM" = "Darwin" ]; then
    SESSKIT_REQ="sesskit @ https://github.com/x0c/sesskit/releases/download/v0.3.17/sesskit-0.3.17-cp310-abi3-macosx_10_12_x86_64.macosx_11_0_arm64.macosx_10_12_universal2.whl#sha256=17b104e63c0135c006b46db37be90da5917bbd538026b3abc9164a358ec6223a"
  else
    SESSKIT_REQ="sesskit @ https://github.com/x0c/sesskit/releases/download/v0.3.17/sesskit-0.3.17-py3-none-any.whl#sha256=0586d528334eaa473ae667ba220b6a5a617505f0c729a8ee4438de4b4644a8f2"
  fi
fi
echo "正在安装依赖 sesskit ..."
pip_install "$SESSKIT_REQ"

# agent-session-control：与 CI 共用 scripts/control_dep.py 的固定 Release。
CONTROL_REQ=""
if [ -n "${CORRAL_CONTROL_REQUIREMENT:-}" ]; then
  CONTROL_REQ="$CORRAL_CONTROL_REQUIREMENT"
elif [ -f "$(dirname "$0")/scripts/control_dep.py" ]; then
  CONTROL_REQ="$("$VENV_PY" "$(dirname "$0")/scripts/control_dep.py" wheel-requirement 2>/dev/null || true)"
fi
if [ -z "$CONTROL_REQ" ]; then
  # Keep in sync with scripts/control_dep.py (curl|bash has no local helper).
  CONTROL_REQ="agent-session-control @ https://github.com/x0c/agent-session-control/releases/download/v0.1.4/agent_session_control-0.1.4-py3-none-any.whl#sha256=780062cff852f6adef82c94a7057f7d95c8d8cd8768e1e96a1bfa4c9b8ea2392"
fi
echo "正在安装依赖 agent-session-control ..."
pip_install "$CONTROL_REQ"

case "$SYSTEM" in
  Darwin)
    WHEEL_PATTERN="^corral-${VERSION_NUMBER}-cp310-abi3-macosx_.*_universal2\\.whl$"
    ;;
  Linux)
    if ldd --version 2>&1 | grep -qi musl; then
      PLATFORM="musllinux_1_2"
    else
      PLATFORM="manylinux_2_17"
    fi
    if [ "$PLATFORM" = "manylinux_2_17" ]; then
      WHEEL_PATTERN="^corral-${VERSION_NUMBER}-cp310-abi3-${PLATFORM}_${ARCH}(\\.manylinux2014_${ARCH})?\\.whl$"
    else
      WHEEL_PATTERN="^corral-${VERSION_NUMBER}-cp310-abi3-${PLATFORM}_${ARCH}\\.whl$"
    fi
    ;;
esac

WHEEL_URL="${CORRAL_WHEEL_URL:-}"
if [ -z "$WHEEL_URL" ]; then
  WHEEL_URL=$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/tags/${VERSION}" \
    | WHEEL_PATTERN="$WHEEL_PATTERN" "$VENV_PY" -c '
import json, os, re, sys
pattern = re.compile(os.environ["WHEEL_PATTERN"])
assets = json.load(sys.stdin).get("assets", [])
print(next((item["browser_download_url"] for item in assets
            if pattern.match(item.get("name", ""))), ""))
')
fi

if [ -n "$WHEEL_URL" ]; then
  pip_install "$WHEEL_URL"
else
  echo "未找到匹配的预编译包，正在从源码构建（需要本机 Rust 工具链）..."
  pip_install "https://github.com/${REPO}/archive/refs/tags/${VERSION}.tar.gz"
fi

# 同步安装远程服务依赖，确保 Corral.app 首次配对连接本机时无需二次安装
echo "正在安装远程服务组件 ..."
pip_install cryptography websockets segno

ln -sf "${VENV_DIR}/bin/corral" "${LOCAL_BIN}/corral"
"${LOCAL_BIN}/corral" skills install >/dev/null 2>&1 || true
"${LOCAL_BIN}/corral" plugin bootstrap --json >/dev/null 2>&1 || true

case ":${PATH}:" in
  *":${LOCAL_BIN}:"*)
    echo "安装完成，运行 corral 开始使用。"
    ;;
  *)
    echo ""
    echo "安装完成，但 ${LOCAL_BIN} 不在 PATH 中。"
    echo "请将以下内容加入你的 shell 配置文件（如 ~/.bashrc 或 ~/.zshrc）后重新打开终端："
    echo "  export PATH=\"${LOCAL_BIN}:\$PATH\""
    ;;
esac
