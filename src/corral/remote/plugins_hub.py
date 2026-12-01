"""Thread-safe host plugin hub backing ``plugin.*`` remote RPCs."""

from __future__ import annotations

import copy
import os
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from corral import plugins, skill_sync
from corral.cli_contract import EXIT_CONFLICT, EXIT_NOT_FOUND, EXIT_USAGE
from corral.remote import protocol
from corral.remote.sessions import ActionError

ENV_ALLOW_UNVERIFIED = "CORRAL_REMOTE_ALLOW_UNVERIFIED_PLUGINS"


def _map_plugin_error(exc: plugins.PluginError) -> ActionError:
    if exc.exit_code == EXIT_NOT_FOUND:
        return ActionError(protocol.E_NOT_FOUND, exc.message)
    if exc.exit_code == EXIT_CONFLICT:
        return ActionError(protocol.E_CONFLICT, exc.message)
    if exc.exit_code == EXIT_USAGE:
        return ActionError(protocol.E_USAGE, exc.message)
    return ActionError(protocol.E_INTERNAL, exc.message)


def _is_official_spec(spec: str) -> bool:
    return spec in plugins.OFFICIAL_PLUGINS


class PluginHub:
    """Thread-safe plugin manager exposing snapshots, toggles, and async ops."""

    def __init__(
        self,
        *,
        on_event: Callable[[str, dict], None] | None = None,
        on_capabilities_changed: Callable[[dict], None] | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_capabilities_changed = on_capabilities_changed
        self._lock = threading.Lock()
        self._inflight_ops: dict[str, dict[str, Any]] = {}
        self._version_seq = 0
        self._stop_evt = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._last_index_sig: tuple[int, int] | None = self._read_index_sig()

    @staticmethod
    def _read_index_sig() -> tuple[int, int] | None:
        try:
            st = (plugins.plugins_dir() / "index.json").stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def start_index_watcher(self, *, interval: float = 1.0) -> None:
        """Watch ``index.json`` for external CLI/TUI plugin toggles and broadcast updates."""
        with self._lock:
            if self._watch_thread is not None and self._watch_thread.is_alive():
                return
            self._stop_evt.clear()
            self._last_index_sig = self._read_index_sig()

            def _loop() -> None:
                while not self._stop_evt.wait(interval):
                    sig = self._read_index_sig()
                    with self._lock:
                        if sig == self._last_index_sig:
                            continue
                        self._last_index_sig = sig
                    try:
                        self._emit_snapshot_and_capabilities(emit_caps=True)
                    except Exception:
                        continue

            self._watch_thread = threading.Thread(target=_loop, daemon=True, name="corral-plugin-index-watch")
            self._watch_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            thread = self._watch_thread
            self._watch_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)

    def _next_version(self) -> str:
        with self._lock:
            self._version_seq += 1
            return f"{int(time.time())}.{self._version_seq}"

    def snapshot(self) -> dict[str, Any]:
        """Read plugin metadata and check declared dependencies without repairing them."""
        index = plugins.load_index()
        listed = plugins.list_plugins()
        index_plugins = index.get("plugins") or {}
        sync_backend, _ = skill_sync.resolve_backend()

        with self._lock:
            inflight = copy.deepcopy(self._inflight_ops)

        healthy = True
        installed_items: list[dict[str, Any]] = []
        installed_names: set[str] = set()
        for item in listed.get("plugins") or []:
            name = str(item.get("name") or "")
            if not name:
                continue
            installed_names.add(name)
            entry = index_plugins.get(name) if isinstance(index_plugins.get(name), dict) else {}
            status = str(item.get("status") or "ready")
            issue: str | None = None
            if status != "ready":
                healthy = False
                issue = str(item.get("issue") or f"Broken plugin entrypoint: {item.get('entrypoint') or name}")
            skills = skill_sync.discover_skill_names(entry.get("skills_dir"))
            installed_items.append(
                {
                    "name": name,
                    "version": str(item.get("version") or ""),
                    "description": str(entry.get("description") or ""),
                    "enabled": bool(item.get("enabled", True)),
                    "commands": list(item.get("commands") or []),
                    "runtime": str(item.get("runtime") or "executable"),
                    "status": status,
                    "issue": issue,
                    "update_available": None,
                    "remote_namespaces": list(entry.get("remote_namespaces") or []),
                    "skills": skills,
                    "operation": inflight.get(name),
                }
            )

        catalog_items: list[dict[str, Any]] = []
        for name, info in sorted(plugins.OFFICIAL_PLUGINS.items()):
            if name in installed_names:
                continue
            catalog_items.append(
                {
                    "name": name,
                    "latest_version": plugins._bundled_official_version(name)[0] or "",
                    "description": str(info.get("description") or ""),
                    "installed": False,
                    "commands": list(info.get("commands") or []),
                    "operation": inflight.get(name),
                }
            )

        return {
            "version": self._next_version(),
            "healthy": healthy,
            "skill_sync_backend": sync_backend,
            "plugins": installed_items,
            "catalog": catalog_items,
            "path_plugins": list(listed.get("path_plugins") or []),
        }

    def _emit_snapshot_and_capabilities(self, *, emit_caps: bool) -> dict[str, Any]:
        snap = self.snapshot()
        if self._on_event is not None:
            self._on_event(protocol.CH_PLUGINS, snap)
        if emit_caps and self._on_capabilities_changed is not None:
            self._on_capabilities_changed(plugins.remote_capabilities())
        return snap

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ActionError(protocol.E_USAGE, "Plugin name is required.")
        try:
            plugins.set_plugin_enabled(cleaned, enabled=bool(enabled))
        except plugins.PluginError as exc:
            raise _map_plugin_error(exc) from exc

        snap = self._emit_snapshot_and_capabilities(emit_caps=True)
        plugin_entry = next((p for p in snap["plugins"] if p["name"] == cleaned), None)
        return {
            "plugin": plugin_entry,
            "capabilities_plugins": plugins.remote_capabilities(),
            "snapshot": snap,
        }

    def start_install(self, spec: str, *, version: str | None = None) -> dict[str, Any]:
        del version  # reserved for release downloads
        cleaned = str(spec or "").strip()
        if not cleaned:
            raise ActionError(protocol.E_USAGE, "Plugin spec is required.")
        allow_unverified = os.environ.get(ENV_ALLOW_UNVERIFIED) == "1"
        if not allow_unverified and not _is_official_spec(cleaned):
            raise ActionError(
                protocol.E_FORBIDDEN,
                f"Remote install is restricted to verified official plugins (got {cleaned!r}).",
            )

        plugin_key = cleaned
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        op = {
            "op_id": op_id,
            "kind": "install",
            "stage": "provisioning",
            "error": None,
        }
        with self._lock:
            if plugin_key in self._inflight_ops:
                raise ActionError(
                    protocol.E_CONFLICT,
                    f"An operation is already running for plugin {plugin_key!r}.",
                )
            self._inflight_ops[plugin_key] = op

        self._emit_snapshot_and_capabilities(emit_caps=False)

        def _worker() -> None:
            succeeded = False
            try:
                plugins.install_plugin(cleaned)
                succeeded = True
                with self._lock:
                    self._inflight_ops.pop(plugin_key, None)
            except plugins.PluginError as exc:
                with self._lock:
                    self._inflight_ops.pop(plugin_key, None)
                self._emit_failure_overlay(plugin_key, op_id, "install", exc.code, exc.message)
                return
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._inflight_ops.pop(plugin_key, None)
                self._emit_failure_overlay(plugin_key, op_id, "install", protocol.E_INTERNAL, str(exc))
                return
            finally:
                if succeeded:
                    self._emit_snapshot_and_capabilities(emit_caps=True)

        threading.Thread(target=_worker, daemon=True, name=f"corral-plugin-install-{plugin_key}").start()
        return {"op_id": op_id, "name": plugin_key, "state": "running"}

    def start_upgrade(self, name: str | None = None, *, all_plugins: bool = False) -> dict[str, Any]:
        cleaned = str(name or "").strip() if name else None
        if not all_plugins and not cleaned:
            raise ActionError(protocol.E_USAGE, "Specify plugin name or all=true.")
        op_key = cleaned or "__all__"
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        op = {
            "op_id": op_id,
            "kind": "upgrade",
            "stage": "provisioning",
            "error": None,
        }
        with self._lock:
            if op_key in self._inflight_ops:
                raise ActionError(protocol.E_CONFLICT, f"Upgrade already running for {op_key!r}.")
            self._inflight_ops[op_key] = op

        self._emit_snapshot_and_capabilities(emit_caps=False)

        def _worker() -> None:
            try:
                plugins.upgrade_plugin(cleaned, all_plugins=bool(all_plugins))
            except plugins.PluginError as exc:
                with self._lock:
                    self._inflight_ops.pop(op_key, None)
                self._emit_failure_overlay(op_key, op_id, "upgrade", exc.code, exc.message)
                return
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._inflight_ops.pop(op_key, None)
                self._emit_failure_overlay(op_key, op_id, "upgrade", protocol.E_INTERNAL, str(exc))
                return
            with self._lock:
                self._inflight_ops.pop(op_key, None)
            self._emit_snapshot_and_capabilities(emit_caps=True)

        threading.Thread(target=_worker, daemon=True, name=f"corral-plugin-upgrade-{op_key}").start()
        return {"op_id": op_id, "name": cleaned, "state": "running"}

    def _emit_failure_overlay(self, name: str, op_id: str, kind: str, code: str, message: str) -> None:
        snap = self.snapshot()
        failed_op = {
            "op_id": op_id,
            "kind": kind,
            "stage": "failed",
            "error": {"code": code, "message": message},
        }
        for group_key in ("plugins", "catalog"):
            for item in snap.get(group_key) or []:
                if item.get("name") == name:
                    item["operation"] = failed_op
        if self._on_event is not None:
            self._on_event(protocol.CH_PLUGINS, snap)

    def remove(self, name: str, *, purge_state: bool = False) -> dict[str, Any]:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ActionError(protocol.E_USAGE, "Plugin name is required.")
        with self._lock:
            if cleaned in self._inflight_ops:
                raise ActionError(protocol.E_CONFLICT, f"Plugin {cleaned!r} has an active operation.")
        try:
            plugins.remove_plugin(cleaned, purge_state=bool(purge_state))
        except plugins.PluginError as exc:
            raise _map_plugin_error(exc) from exc
        snap = self._emit_snapshot_and_capabilities(emit_caps=True)
        return {
            "removed": cleaned,
            "capabilities_plugins": plugins.remote_capabilities(),
            "snapshot": snap,
        }

    def doctor(self, *, fix: bool = False) -> dict[str, Any]:
        try:
            res = plugins.doctor_plugins(fix=bool(fix))
        except plugins.PluginError as exc:
            raise _map_plugin_error(exc) from exc
        if fix:
            self._emit_snapshot_and_capabilities(emit_caps=True)
        return res
