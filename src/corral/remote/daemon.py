"""常驻服务的组装与主循环。

把会话中枢、方法路由、两种连接方式和推送串起来，跑一个 asyncio 事件循环。
业务侧仍然是线程模型（沿用 corral 已有的 `SessionStore`），事件循环只负责网络。
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import signal
import subprocess
import sys
import time

from corral import __version__, observe, updater
from corral.i18n import t
from corral.remote import config as remote_config
from corral.remote.lan import DEFAULT_LOCAL_PORT, local_hints, probe_outbound_ipv4
from corral.remote.mdns import MdnsAdvertiser
from corral.remote.push import PushNotifier
from corral.remote.service import RemoteService
from corral.remote.sessions import SessionHub, default_title_spawn_fn
from corral.remote.transport.bridge import BridgeTransport
from corral.remote.transport.local import LocalServer
from corral.remote.transport.relay import RelayClient

_RECONCILE_INTERVAL = 2.0
_LOCAL_HINTS_TTL = 60.0
_STATUS_HEARTBEAT_INTERVAL = 15.0
_TRANSPORT_RETRY_SECONDS = 1.0
_TRANSPORT_RETRY_MAX_SECONDS = 30.0
_MEMORY_PRESSURE_CHECK_INTERVAL = 10.0
_MEMORY_PRESSURE_TRIM_COOLDOWN = 30.0
# Package managers replace the install over several seconds; restart only after
# two consecutive replaced readings and a successful import probe of the new one.
_INSTALL_CHECK_INTERVAL = 10.0
_INSTALL_PROBE_TIMEOUT = 30.0


def _macos_vm_pressure_level() -> int:
    """Return macOS memory pressure level (1=normal, 2=warn, 4=critical) with zero forks."""
    if sys.platform != "darwin":
        return 1
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        val = ctypes.c_int(1)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        rc = libc.sysctlbyname(
            b"kern.memorystatus_vm_pressure_level",
            ctypes.byref(val),
            ctypes.byref(size),
            None,
            0,
        )
        return int(val.value) if rc == 0 else 1
    except Exception:
        return 1


class RemoteDaemon:
    _bridge_socket: str | None = None

    def __init__(self, state: remote_config.RemoteState, *, bridge_socket: str | None = None) -> None:
        self.state = state
        self._bridge_socket = bridge_socket
        #: Set when the install was upgraded underneath; the caller re-execs.
        self.restart_requested = False
        self.static_private = remote_config.load_or_create_identity()
        self.hub = SessionHub(title_spawn_fn=default_title_spawn_fn, enable_live_stream_socket=True)
        self.service = RemoteService(self.hub)
        self.service.plugins_hub.start_index_watcher()
        self.relay = RelayClient(self.service, state, self.static_private) if state.relay_enabled else None
        if bridge_socket:
            self.local = BridgeTransport(
                self.service,
                state,
                self.static_private,
                bridge_socket=bridge_socket,
            )
        else:
            self.local = LocalServer(self.service, state, self.static_private) if state.local_enabled else None
        self.mdns = (
            MdnsAdvertiser(
                state.host_id,
                state.host_name,
                lambda: self.local.port if self.local is not None else 0,
            )
            if state.local_enabled
            else None
        )
        self.push = PushNotifier(state, self.static_private)
        if self.relay is not None:
            self.push.set_sender(self.relay.send_push)
        self.hub.set_attention_hook(self.push.on_attention_change)
        self.hub.set_status_hook(self.push.on_status_change)
        self.hub.set_chatter_hook(self.push.on_agent_chatter)
        self._hints_cache: list[str] = []
        self._hints_key: tuple[int, str] | None = None
        self._hints_at = 0.0
        self._last_status_body: dict | None = None
        self._last_status_write_at = 0.0
        updater.note_loaded_source()

    async def run(self) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, stop.set)

        # Version goes out before the PID so a newer interactive start never
        # mistakes a just-started current host for an outdated one.
        remote_config.write_status_snapshot({"updated_at": time.time(), "version": __version__})
        # 开关语义：`on` 要立刻看到 pid。先落盘再扫盘，首轮扫描再久也不挡住开。
        from corral.remote.model_switch import warm_model_catalogs

        warm_model_catalogs()
        if not self._bridge_socket:
            remote_config.write_pid()
        observe.event("remote_started", host=self.state.host_name, worker=bool(self._bridge_socket))

        # The first scan can take tens of seconds on a loaded machine. Open the
        # LAN listener and the relay first so clients connect at once; the hub
        # then serves the last sidebar snapshot while that scan runs and only
        # gates data requests that arrive before the snapshot is hydrated.
        self.hub.mark_starting()
        tasks = []
        if self.relay is not None:
            tasks.append(asyncio.create_task(self._supervise_transport("relay", self.relay.run, stop)))
        if self.local is not None:
            tasks.append(asyncio.create_task(self._supervise_transport("local", self.local.run, stop)))
        if self.mdns is not None:
            # zeroconf 注册是阻塞式（短暂等待冲突探测），放线程里别堵事件循环。
            # 端口此时可能还是 0：MdnsAdvertiser 内部会等 LocalServer listen 完。
            tasks.append(asyncio.create_task(asyncio.to_thread(self.mdns.start)))
        if not tasks:
            raise RuntimeError(t("remote.err.no_entry"))
        await asyncio.to_thread(self.hub.start)
        tasks.append(asyncio.create_task(self._reconcile_loop(stop)))
        tasks.append(asyncio.create_task(self._install_watch_loop(stop)))
        tasks.append(asyncio.create_task(self._memory_pressure_loop(stop)))
        try:
            await stop.wait()
            # 局域网若宣称开启却监听失败，给用户一个看得见的事件（进程不退出，中继仍可用）
            if self.local is not None and self.local.listen_failed:
                observe.event("remote_local_unavailable", port=self.state.local_port)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.mdns is not None:
                await asyncio.to_thread(self.mdns.stop)
            await asyncio.to_thread(self.service.stop)
            await asyncio.to_thread(self.hub.stop)
            if not self._bridge_socket:
                remote_config.clear_pid()
                remote_config.clear_status_snapshot()
            observe.event("remote_stopped", worker=bool(self._bridge_socket))

    async def _supervise_transport(self, name: str, run, stop: asyncio.Event) -> None:
        """Restart an unexpectedly exited transport while the host is enabled."""
        delay = _TRANSPORT_RETRY_SECONDS
        while not stop.is_set():
            started = time.monotonic()
            try:
                await run(stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                with contextlib.suppress(Exception):
                    observe.log_exception(f"remote.transport.{name}", exc)
            else:
                if stop.is_set():
                    return
                with contextlib.suppress(Exception):
                    observe.event("remote_transport_exited", transport=name)
            if time.monotonic() - started >= 60.0:
                delay = _TRANSPORT_RETRY_SECONDS
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                delay = min(delay * 2, _TRANSPORT_RETRY_MAX_SECONDS)

    async def _reconcile_loop(self, stop: asyncio.Event) -> None:
        """定期把磁盘上的设备清单对到在线连接：unpair 后最多两秒内踢掉。"""
        while not stop.is_set():
            try:
                await asyncio.to_thread(self._reconcile_once)
            except Exception:
                pass
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=_RECONCILE_INTERVAL)

    async def _install_watch_loop(self, stop: asyncio.Event) -> None:
        """Restart onto the new install once a package upgrade replaced this one.

        A host left on a deleted install fails lazily: modules and packaged assets
        it has not loaded yet are gone, so client launches break while a freshly
        started TUI works.

        Editing an editable checkout is not a replaced install. The process keeps
        serving the modules it imported, and restarting on every save would evict
        every client's channels and terminal streams and could exec into a
        half-written module set. Those edits take effect on an explicit restart
        (``launchctl kickstart -k`` or ``corral remote on --force``); the loop only
        records ``remote_source_changed`` once as a hint.
        """
        replaced_before = False
        stale_reported = False
        while not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=_INSTALL_CHECK_INTERVAL)
            if stop.is_set():
                return
            if remote_config.is_upgrade_in_progress():
                replaced_before = False
                continue
            try:
                replaced = await asyncio.to_thread(updater.install_replaced)
                if replaced and replaced_before and await asyncio.to_thread(self._new_install_ready):
                    observe.event("remote_install_replaced")
                    self.restart_requested = True
                    stop.set()
                    return
                if not stale_reported and await asyncio.to_thread(updater.editable_source_changed):
                    observe.event("remote_source_changed")
                    stale_reported = True
            except Exception:
                replaced = False
            replaced_before = replaced

    async def _memory_pressure_loop(self, stop: asyncio.Event) -> None:
        """Trim rebuildable caches when macOS reports WARN/CRITICAL memory pressure."""
        last_trim = 0.0
        while not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=_MEMORY_PRESSURE_CHECK_INTERVAL)
            if stop.is_set():
                return
            try:
                level = _macos_vm_pressure_level()
                now = time.monotonic()
                if level >= 2 and (now - last_trim) >= _MEMORY_PRESSURE_TRIM_COOLDOWN:
                    last_trim = now
                    await asyncio.to_thread(self.hub.trim_for_memory_pressure, level)
            except Exception:
                pass

    @staticmethod
    def _new_install_ready() -> bool:
        """The upgraded install imports cleanly; never exec into a half-written one."""
        from corral.remote.autostart import serve_argv

        try:
            probe = subprocess.run(
                [serve_argv()[0], "-c", "import corral.remote.daemon, corral.pi_identity"],
                check=False,
                capture_output=True,
                timeout=_INSTALL_PROBE_TIMEOUT,
                cwd="/",  # keep the working directory off sys.path for the probe
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return probe.returncode == 0

    def _cached_local_hints(self, port: int) -> list[str]:
        """Cache LAN hints until the port, outbound IPv4, or TTL expires."""
        if not (self.state.local_enabled and port):
            return []
        key = (port, probe_outbound_ipv4())
        now = time.monotonic()
        if (
            self._hints_key == key
            and (now - self._hints_at) < _LOCAL_HINTS_TTL
        ):
            return list(self._hints_cache)
        hints = local_hints(port)
        self._hints_cache = list(hints)
        self._hints_key = key
        self._hints_at = now
        return hints

    def _reconcile_once(self) -> None:
        self.service.reconcile_devices()
        # 给另一进程的 `corral remote status` 看：谁在线、最近干了啥、中继是否真连上
        relay_online = False
        relay_connected_at = None
        relay_error = ""
        if self.relay is not None:
            relay_online = self.relay.is_connected
            relay_connected_at = self.relay.connected_at
            relay_error = self.relay.last_error
        port = self.local.port if self.local is not None else 0
        if not port:
            port = DEFAULT_LOCAL_PORT if self.state.local_enabled else 0
        body = {
            "version": __version__,
            "online": self.service.online_devices(),
            "recent": self.service.recent_audit(12),
            "relay_online": relay_online,
            "relay_connected_at": relay_connected_at,
            "relay_error": relay_error,
            "local_port": port,
            "local_hints": self._cached_local_hints(port),
            "mdns": bool(self.mdns is not None and self.mdns.advertising),
        }
        now = time.monotonic()
        if (
            body == self._last_status_body
            and (now - self._last_status_write_at) < _STATUS_HEARTBEAT_INTERVAL
        ):
            return
        remote_config.write_status_snapshot({"updated_at": time.time(), **body})
        self._last_status_body = body
        self._last_status_write_at = now

    @property
    def local_port(self) -> int:
        return self.local.port if self.local is not None else 0
