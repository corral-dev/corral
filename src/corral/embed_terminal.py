"""Corral 的宿主适配层：把内嵌终端的输入与判活接到共享已验证实现。

本模块只拥有 Corral 自己的寻址事实——哪条会话在哪个保活 socket 上、每个 pane
用哪个锁文件；注入结果分类、粘贴缓冲、存活三态判断全部来自
``agent_session_control.terminal``（唯一实现，见 Corral 的委托设计文档）。

为什么需要绑定而不是默认后端：共享库默认给每次控制根目录派生一个 ``asc-*``
socket，而 Corral 的托管会话早就活在 ``corral-keepalive`` / 过渡期
``pickup-keepalive`` 上；绑定只换客户端目标，不改服务器、不接管 pane、不建归属
记录。``call_timeout`` 保留 Corral 的 1.5 秒交互预算（共享库 10 秒默认值面向
受监管运行，不适合按键路径）。``lock_path`` 指向既有锁文件，原地升级期间仍在
运行的旧版 Corral 进程与新版本互斥在同一把跨进程锁上。
"""

from __future__ import annotations

import threading

from agent_session_control import terminal as shared

from corral import keepalive
from corral.legacy_names import socket_for_session
from corral.terminal_navigation_state import lock_path

# Corral 所有交互输入的等待上限（与 keepalive.SUBPROCESS_TIMEOUT 同源）：
# 放久一点就会让界面卡住，宁可如实报“不确定”也不阻塞用户。
CALL_TIMEOUT = 1.5

_backends: dict[str, shared.TmuxBackend] = {}
_backends_guard = threading.Lock()


def socket_of(pane: str) -> str:
    """pane 所在保活 socket：沿用 keepalive 的按名路由（含过渡期 socket）。"""
    argv = keepalive.tmux_argv(pane)
    for index, part in enumerate(argv[:-1]):
        if part == "-L":
            return argv[index + 1]
    return socket_for_session(pane)


def backend_for(pane: str) -> shared.TmuxBackend:
    """按 socket 缓存共享后端；构造无副作用，不启动服务器、不建目录。"""
    socket = socket_of(pane)
    with _backends_guard:
        backend = _backends.get(socket)
        if backend is None:
            backend = shared.TmuxBackend(
                "corral",
                binding=shared.ServerBinding(
                    socket=socket,
                    call_timeout=CALL_TIMEOUT,
                    lock_path=lock_path,
                ),
            )
            _backends[socket] = backend
        return backend


def liveness(pane: str) -> str:
    """三态判活：``alive`` / ``dead`` / ``unknown``（未知绝不当作死亡）。"""
    return backend_for(pane).liveness(pane)


def paste_detailed(pane: str, text: str) -> shared.InjectionResult:
    """带分类的粘贴：确定失败可恢复，``uncertain`` 绝不当失败重试。"""
    return backend_for(pane).paste_detailed(pane, text)


def send_key_detailed(pane: str, *keys: str) -> shared.InjectionResult:
    """带分类的按键发送（Enter / Escape / C-c …）。"""
    return backend_for(pane).send_key_detailed(pane, *keys)


def input_lock(pane: str):
    """该 pane 的跨进程输入锁；复合序列（粘贴→回车）在它里面完成。"""
    return backend_for(pane).pane_lock(pane)


def forget(pane: str) -> None:
    """测试与诊断用：丢弃按 socket 缓存的后端（锁对象本身仍然有效）。"""
    with _backends_guard:
        _backends.pop(socket_of(pane), None)
