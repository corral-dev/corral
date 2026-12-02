"""Cross-process input ownership and frame epochs for native prompt navigation."""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from agent_session_control.terminal import PaneInputLock


def _path(name: str, suffix: str) -> Path:
    from corral.keepalive import tmux_argv_for_session

    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    key = hashlib.sha256(json.dumps([*tmux_argv_for_session(name), name]).encode()).hexdigest()
    return root / "corral" / "terminal-navigation" / (key + suffix)


def lock_path(name: str) -> str:
    """该 pane 的跨进程输入锁文件。

    路径与历史版本逐字相同（由 socket argv + 会话名哈希）：原地升级时旧进程
    与新进程仍排在同一把锁上，不会出现两把锁同时写同一个输入框。
    """
    return str(_path(name, ".lock"))


@dataclass(frozen=True)
class NavigationFrame:
    revision: str = ""
    active: bool = False


def frame_state(name: str) -> NavigationFrame:
    try:
        data = json.loads(_path(name, ".json").read_text())
        active = bool(data["active"]) and 0 <= time.time() - data["started"] < data.get("lease_seconds", 10)
        if active:
            try:
                os.kill(data["pid"], 0)
            except ProcessLookupError:
                active = False
        return NavigationFrame(data["revision"], active)
    except (OSError, ValueError, KeyError, TypeError):
        return NavigationFrame()


def publish(name: str, *, active: bool, lease_seconds: float = 10.0) -> None:
    path = _path(name, ".json")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        payload = dict(revision=uuid.uuid4().hex, active=active, pid=os.getpid(), started=time.time())
        if lease_seconds != 10.0:
            payload["lease_seconds"] = lease_seconds
        temporary.write_text(json.dumps(payload))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def cancellation_revision(name: str) -> int:
    try:
        return _path(name, ".cancel").stat().st_mtime_ns
    except OSError:
        return 0


def cancel(name: str) -> None:
    try:
        if frame_state(name).active:
            _path(name, ".cancel").touch()
    except OSError:
        # Optional navigation metadata must never make ordinary input fail.
        return


class InputLock(PaneInputLock):
    """兼容导出：同一把咨询锁，实现由共享库提供（锁文件路径保持不变）。

    升级期间仍在运行的旧版 Corral 进程持的是同名锁文件，新旧版本继续互斥。
    业务代码走 `embed.input_transaction`（同一个后端锁对象），不再直接用它。
    """

    def __init__(self, name: str):
        super().__init__(lock_path(name))

