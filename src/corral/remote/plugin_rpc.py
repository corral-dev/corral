"""On-demand generic stdio JSON-RPC bridge for remote-aware Corral plugins.

Zero imports of any plugin package: discovers enabled plugins from ``index.json``,
spawns ``<entrypoint> <rpc_args>`` lazily on the first remote RPC matching a
registered ``remote_namespaces`` prefix, relays subscription events to connected
remote clients, and tears down idle bridges after ``idle_timeout`` seconds.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from corral import observe
from corral.remote import protocol
from corral.remote.sessions import ActionError

_READONLY_SUFFIXES = (
    ".list",
    ".watch",
    ".unwatch",
    ".subscribe",
    ".unsubscribe",
    ".detail",
    ".get",
    ".status",
    ".graph",
    ".events",
    ".snapshot",
)


class _PluginBridgeProcess:
    """Single running plugin stdio-RPC subprocess with reader thread and request matching."""

    def __init__(
        self,
        name: str,
        argv: list[str],
        *,
        env: dict[str, str],
        on_event: Callable[[str, Any], None],
    ) -> None:
        self.name = name
        self.argv = argv
        self._on_event = on_event
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self.active_subscriptions: set[str] = set()
        self.last_used_at = time.monotonic()
        self.closed = False

        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            daemon=True,
            name=f"plugin-rpc-out:{name}",
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            daemon=True,
            name=f"plugin-rpc-err:{name}",
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def is_alive(self) -> bool:
        return not self.closed and self.proc.poll() is None

    def _read_stdout(self) -> None:
        stdout = self.proc.stdout
        if stdout is None:
            self._fail_all("Plugin bridge closed stdout.")
            return
        try:
            for raw_line in stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("event") is True:
                    channel = str(frame.get("channel") or "")
                    if channel:
                        try:
                            self._on_event(channel, frame.get("data"))
                        except Exception:
                            pass
                    continue
                req_id = frame.get("id")
                if isinstance(req_id, int):
                    with self._lock:
                        slot = self._pending.get(req_id)
                    if slot is not None:
                        slot["response"] = frame
                        slot["event"].set()
        except Exception:
            pass
        finally:
            self._fail_all("Plugin RPC process exited.")

    def _drain_stderr(self) -> None:
        stderr = self.proc.stderr
        if stderr is None:
            return
        try:
            for raw_line in stderr:
                text = raw_line.strip()
                if text:
                    observe.event("plugin_rpc_stderr", plugin=self.name, line=text[:300])
        except Exception:
            pass

    def _fail_all(self, reason: str) -> None:
        with self._lock:
            pending = list(self._pending.values())
        for slot in pending:
            slot.setdefault(
                "response",
                {"ok": False, "error": {"code": protocol.E_UNAVAILABLE, "message": reason}},
            )
            slot["event"].set()

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        readonly: bool,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        if not self.is_alive():
            raise ActionError(protocol.E_UNAVAILABLE, f"Plugin '{self.name}' RPC bridge is not running.")
        ev = threading.Event()
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
            slot: dict[str, Any] = {"event": ev}
            self._pending[req_id] = slot
            self.last_used_at = time.monotonic()

        line = json.dumps(
            {
                "id": req_id,
                "method": method,
                "params": params,
                "readonly": bool(readonly),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ) + "\n"
        try:
            with self._write_lock:
                stdin = self.proc.stdin
                if stdin is None or stdin.closed:
                    raise ActionError(protocol.E_UNAVAILABLE, f"Plugin '{self.name}' stdin closed.")
                stdin.write(line)
                stdin.flush()
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise ActionError(protocol.E_UNAVAILABLE, f"Failed writing to plugin '{self.name}': {exc}") from exc

        try:
            if not ev.wait(timeout=timeout):
                raise ActionError(protocol.E_UNAVAILABLE, f"Plugin RPC timed out calling '{method}'.")
            resp = slot.get("response") or {}
        finally:
            with self._lock:
                self._pending.pop(req_id, None)
                self.last_used_at = time.monotonic()

        if not resp.get("ok"):
            err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
            code = str(err.get("code") or protocol.E_INTERNAL)
            msg = str(err.get("message") or f"Plugin RPC '{method}' failed.")
            raise ActionError(code, msg)
        data = resp.get("data")
        return data if isinstance(data, dict) else {"value": data}

    def close(self) -> None:
        self.closed = True
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=1.0)
                except Exception:
                    pass
            except Exception:
                pass
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        self._fail_all("Plugin RPC bridge closed.")


class PluginRpcManager:
    """Lazy subprocess manager for plugin ``remote_namespaces``."""

    def __init__(
        self,
        *,
        on_event: Callable[[str, Any], None],
        idle_timeout: float = 120.0,
        index_loader: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._on_event = on_event
        self._idle_timeout = max(5.0, float(idle_timeout))
        self._index_loader = index_loader
        self._lock = threading.Lock()
        self._bridges: dict[str, _PluginBridgeProcess] = {}
        self._channel_owner: dict[str, str] = {}
        self._stop_event = threading.Event()
        self._reaper = threading.Thread(
            target=self._reap_loop,
            daemon=True,
            name="plugin-rpc-reaper",
        )
        self._reaper.start()

    def _load_index(self) -> dict[str, Any]:
        if self._index_loader is not None:
            return self._index_loader()
        from corral import plugins

        return plugins.load_index()

    def resolve_plugin(self, method: str) -> dict[str, Any] | None:
        if not method or "." not in method:
            return None
        try:
            index = self._load_index()
        except Exception:
            return None
        namespaces = index.get("remote_namespaces") or {}
        plugins_map = index.get("plugins") or {}
        if not isinstance(namespaces, dict) or not isinstance(plugins_map, dict):
            return None
        matched_name: str | None = None
        for ns, pname in namespaces.items():
            if isinstance(ns, str) and isinstance(pname, str) and method.startswith(ns):
                matched_name = pname
                break
        if not matched_name:
            return None
        spec = plugins_map.get(matched_name)
        if not isinstance(spec, dict) or not spec.get("enabled", True):
            return None
        rpc_args = [str(a) for a in (spec.get("rpc_args") or []) if isinstance(a, str) and a]
        entrypoint = str(spec.get("entrypoint") or "").strip()
        if not entrypoint or not rpc_args:
            return None
        return {"name": matched_name, "entrypoint": entrypoint, "rpc_args": rpc_args, "spec": spec}

    def handles(self, method: str) -> bool:
        return self.resolve_plugin(method) is not None

    def is_readonly_method(self, method: str) -> bool:
        return self.handles(method) and method.endswith(_READONLY_SUFFIXES)

    @staticmethod
    def subscription_action(method: str, params: dict[str, Any]) -> tuple[str, str] | None:
        if method == "workflow.watch":
            return "subscribe", "workflows"
        if method == "workflow.unwatch":
            return "unsubscribe", "workflows"
        if method == "workflow.subscribe":
            wf_id = str(params.get("wf_id") or "").strip()
            if wf_id:
                return "subscribe", f"workflow:{wf_id}"
        if method == "workflow.unsubscribe":
            wf_id = str(params.get("wf_id") or "").strip()
            if wf_id:
                return "unsubscribe", f"workflow:{wf_id}"
        return None

    def _get_or_spawn(self, resolved: dict[str, Any]) -> _PluginBridgeProcess:
        name = resolved["name"]
        with self._lock:
            existing = self._bridges.get(name)
            if existing is not None and existing.is_alive():
                return existing
            if existing is not None:
                existing.close()
                self._bridges.pop(name, None)

            from corral import plugins

            spec = dict(resolved["spec"])
            spec["name"] = name
            try:
                entrypoint = plugins.verify_plugin_entrypoint(spec)
            except plugins.PluginError as exc:
                raise ActionError(protocol.E_UNAVAILABLE, exc.message) from exc
            argv = [str(entrypoint), *resolved["rpc_args"]]
            env = plugins.build_plugin_env(spec)
            try:
                dependency_env = plugins.dependency_exec_env(spec, argv)
            except Exception:  # noqa: BLE001 - dependency recovery must never block the bridge
                dependency_env = {}
            for key, value in dependency_env.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
            bridge = _PluginBridgeProcess(
                name,
                argv,
                env=env,
                on_event=self._on_event,
            )
            self._bridges[name] = bridge
            observe.event("plugin_rpc_started", plugin=name)
            return bridge

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        readonly: bool = False,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        resolved = self.resolve_plugin(method)
        if resolved is None:
            raise NotImplementedError(method)
        bridge = self._get_or_spawn(resolved)
        data = bridge.call(method, params, readonly=readonly, timeout=timeout)
        sub = self.subscription_action(method, params)
        if sub is not None:
            kind, channel = sub
            with self._lock:
                if kind == "subscribe":
                    bridge.active_subscriptions.add(channel)
                    self._channel_owner[channel] = resolved["name"]
                else:
                    bridge.active_subscriptions.discard(channel)
        return data

    def notify_channel_empty(self, channel: str) -> None:
        with self._lock:
            owner = self._channel_owner.get(channel)
            bridge = self._bridges.get(owner) if owner else None
        if bridge is None or not bridge.is_alive():
            return
        with self._lock:
            bridge.active_subscriptions.discard(channel)
        try:
            if channel == "workflows":
                bridge.call("workflow.unwatch", {}, readonly=True, timeout=5.0)
            elif channel.startswith("workflow:"):
                wf_id = channel[len("workflow:") :]
                bridge.call("workflow.unsubscribe", {"wf_id": wf_id}, readonly=True, timeout=5.0)
        except Exception:
            pass

    def active_plugin_names(self) -> list[str]:
        with self._lock:
            return [name for name, br in self._bridges.items() if br.is_alive()]

    def _reap_loop(self) -> None:
        while not self._stop_event.wait(15.0):
            self.reap_idle()

    def reap_idle(self) -> list[str]:
        now = time.monotonic()
        to_close: list[tuple[str, _PluginBridgeProcess]] = []
        with self._lock:
            for name, bridge in list(self._bridges.items()):
                with bridge._lock:
                    has_pending = bool(bridge._pending)
                    last_used = bridge.last_used_at
                    has_subs = bool(bridge.active_subscriptions)
                idle_expired = not has_pending and not has_subs and (now - last_used) >= self._idle_timeout
                if not bridge.is_alive() or idle_expired:
                    to_close.append((name, bridge))
                    self._bridges.pop(name, None)
        closed_names: list[str] = []
        for name, bridge in to_close:
            bridge.close()
            closed_names.append(name)
            observe.event("plugin_rpc_reaped", plugin=name)
        return closed_names

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            items = list(self._bridges.items())
            self._bridges.clear()
            self._channel_owner.clear()
        for _, bridge in items:
            bridge.close()
        if self._reaper.is_alive() and threading.current_thread() is not self._reaper:
            self._reaper.join(timeout=1.5)
