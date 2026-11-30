"""Lightweight plugin management modal for the Corral TUI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import ListView, Static

from corral import plugins
from corral.i18n import t
from corral.ui.modals import OutsideClickDismiss
from corral.ui.session_list import NoSelectListItem


@dataclass
class _PluginRow:
    kind: str  # "installed" | "catalog" | "path"
    name: str
    version: str = ""
    description: str = ""
    enabled: bool = True
    commands: tuple[str, ...] = ()
    status: str = "ready"
    entrypoint: str = ""


class PluginsModal(OutsideClickDismiss, ModalScreen[bool]):
    """In-workspace plugin management overlay (keeps live panes streaming)."""

    DEFAULT_CSS = """
    PluginsModal {
        align: center middle;
        background: $background 65%;
    }
    #plugins-box {
        width: 78;
        max-width: 92%;
        height: 24;
        max-height: 85%;
        background: $surface;
        border: round $primary;
        padding: 1 2;
    }
    #plugins-title {
        text-style: bold;
        margin-bottom: 1;
    }
    #plugins-list {
        height: 1fr;
        border: none;
        background: $surface;
        scrollbar-size-vertical: 1;
    }
    #plugins-status {
        height: 1;
        margin-top: 1;
        color: $text-muted;
    }
    #plugins-hints {
        height: 1;
        color: $text-muted;
    }
    """

    BINDINGS = [
        Binding("escape", "close_modal", "Close", show=False),
        Binding("space", "toggle_selected", "Toggle", show=False),
        Binding("enter", "activate_selected", "Toggle / Install", show=False),
        Binding("i", "install_selected", "Install", show=False),
        Binding("u", "upgrade_selected", "Upgrade", show=False),
        Binding("x", "remove_selected", "Remove", show=False),
        Binding("y", "confirm_remove", "Confirm Remove", show=False),
        Binding("n", "cancel_remove", "Cancel Remove", show=False),
        Binding("d", "doctor_fix", "Doctor", show=False),
        Binding("r", "refresh_list", "Refresh", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[_PluginRow] = []
        self._pending_remove: str | None = None
        self._busy = False
        self._changed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="plugins-box"):
            yield Static(t("plugins.modal.title"), id="plugins-title")
            yield ListView(id="plugins-list")
            yield Static("", id="plugins-status")
            yield Static(t("plugins.modal.hints"), id="plugins-hints")

    def on_mount(self) -> None:
        self._reload_rows()
        self.query_one("#plugins-list", ListView).focus()

    def _collect_rows(self) -> list[_PluginRow]:
        data = plugins.list_plugins()
        index_plugins = plugins.load_index().get("plugins") or {}
        installed_names: set[str] = set()
        rows: list[_PluginRow] = []
        for item in data.get("plugins") or []:
            name = str(item.get("name") or "")
            if not name:
                continue
            installed_names.add(name)
            entry = index_plugins.get(name) if isinstance(index_plugins.get(name), dict) else {}
            rows.append(
                _PluginRow(
                    kind="installed",
                    name=name,
                    version=str(item.get("version") or ""),
                    description=str(entry.get("description") or ""),
                    enabled=bool(item.get("enabled", True)),
                    commands=tuple(item.get("commands") or ()),
                    status=str(item.get("status") or "ready"),
                    entrypoint=str(item.get("entrypoint") or ""),
                )
            )
        for name, info in sorted(plugins.OFFICIAL_PLUGINS.items()):
            if name in installed_names:
                continue
            rows.append(
                _PluginRow(
                    kind="catalog",
                    name=name,
                    description=str(info.get("description") or ""),
                    commands=tuple(info.get("commands") or ()),
                )
            )
        for ext in data.get("path_plugins") or []:
            cmd = str(ext.get("command") or "")
            if cmd:
                rows.append(
                    _PluginRow(
                        kind="path",
                        name=cmd,
                        entrypoint=str(ext.get("entrypoint") or ""),
                        commands=(cmd,),
                    )
                )
        return rows

    def _render_row_label(self, row: _PluginRow) -> Text:
        out = Text()
        if row.kind == "installed":
            badge = "●" if row.enabled else "○"
            style = "bold #3F9A6A" if row.enabled else "dim"
            out.append(f"{badge} ", style=style)
            out.append(row.name, style="bold")
            if row.version:
                out.append(f" v{row.version}", style="dim")
            if row.commands:
                out.append(f"  [{', '.join(row.commands)}]", style="cyan")
            if row.status != "ready":
                out.append(f"  ! {row.status}", style="bold red")
            elif not row.enabled:
                out.append(f"  ({t('plugins.state.disabled')})", style="dim")
        elif row.kind == "catalog":
            out.append("+ ", style="bold yellow")
            out.append(row.name, style="bold")
            out.append(f"  ({t('plugins.state.available')})", style="dim")
            if row.commands:
                out.append(f"  [{', '.join(row.commands)}]", style="cyan")
        else:
            out.append("↗ ", style="dim")
            out.append(f"corral-{row.name}", style="bold")
            if row.entrypoint:
                out.append(f"  {row.entrypoint}", style="dim")
        return out

    def _reload_rows(self, *, status_text: str | None = None) -> None:
        self._rows = self._collect_rows()
        lv = self.query_one("#plugins-list", ListView)
        prev_idx = lv.index if lv.index is not None else 0
        lv.clear()
        if not self._rows:
            lv.append(NoSelectListItem(Static(t("plugins.empty"))))
        else:
            for row in self._rows:
                lv.append(NoSelectListItem(Static(self._render_row_label(row))))
            lv.index = min(max(prev_idx, 0), len(self._rows) - 1)
        if status_text is not None:
            self._set_status(status_text)

    def _selected_row(self) -> _PluginRow | None:
        lv = self.query_one("#plugins-list", ListView)
        if lv.index is None or lv.index < 0 or lv.index >= len(self._rows):
            return None
        return self._rows[lv.index]

    def _set_status(self, message: str) -> None:
        self.query_one("#plugins-status", Static).update(message)

    def action_close_modal(self) -> None:
        if self._pending_remove is not None:
            self._pending_remove = None
            self._set_status("")
            return
        self.dismiss(self._changed)

    def action_refresh_list(self) -> None:
        self._pending_remove = None
        self._reload_rows(status_text=t("plugins.status.refreshed"))

    def action_toggle_selected(self) -> None:
        self.action_activate_selected()

    def action_activate_selected(self) -> None:
        if self._busy:
            return
        self._pending_remove = None
        row = self._selected_row()
        if row is None:
            return
        if row.kind == "installed":
            self._run_op(
                f"{row.name}...",
                lambda: plugins.set_plugin_enabled(row.name, enabled=not row.enabled),
            )
        elif row.kind == "catalog":
            self._run_op(
                t("plugins.status.installing", name=row.name),
                lambda: plugins.install_plugin(row.name, editable=plugins._find_official_source(row.name) is not None),
            )

    def action_install_selected(self) -> None:
        if self._busy:
            return
        row = self._selected_row()
        if row is not None and row.kind == "catalog":
            self._run_op(
                t("plugins.status.installing", name=row.name),
                lambda: plugins.install_plugin(row.name, editable=plugins._find_official_source(row.name) is not None),
            )

    def action_upgrade_selected(self) -> None:
        if self._busy:
            return
        row = self._selected_row()
        if row is not None and row.kind == "installed":
            self._run_op(
                t("plugins.status.upgrading", name=row.name),
                lambda: plugins.upgrade_plugin(row.name),
            )

    def action_remove_selected(self) -> None:
        if self._busy:
            return
        row = self._selected_row()
        if row is not None and row.kind == "installed":
            self._pending_remove = row.name
            self._set_status(t("plugins.modal.confirm_remove", name=row.name))

    def action_confirm_remove(self) -> None:
        if self._busy or not self._pending_remove:
            return
        name = self._pending_remove
        self._pending_remove = None
        self._run_op(
            t("plugins.status.removing", name=name),
            lambda: plugins.remove_plugin(name, purge_state=False),
        )

    def action_cancel_remove(self) -> None:
        if self._pending_remove is not None:
            self._pending_remove = None
            self._set_status("")

    def action_doctor_fix(self) -> None:
        if self._busy:
            return
        self._pending_remove = None
        self._run_op(
            t("plugins.status.repairing"),
            lambda: plugins.doctor_plugins(fix=True),
        )

    @work(thread=True)
    def _run_op(self, busy_message: str, fn) -> None:
        self._busy = True
        self.app.call_from_thread(self._set_status, busy_message)
        err_msg: str | None = None
        result: dict[str, Any] | None = None
        try:
            result = fn()
        except plugins.PluginError as exc:
            err_msg = exc.message
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)
        finally:
            self._busy = False

        def _finish() -> None:
            if err_msg:
                self._reload_rows(status_text=err_msg)
            else:
                self._changed = True
                msg = ""
                if isinstance(result, dict) and result.get("action") == "enable":
                    msg = t("plugins.status.enabled", name=result.get("name", ""))
                elif isinstance(result, dict) and result.get("action") == "disable":
                    msg = t("plugins.status.disabled", name=result.get("name", ""))
                self._reload_rows(status_text=msg or t("plugins.status.done"))

        self.app.call_from_thread(_finish)
