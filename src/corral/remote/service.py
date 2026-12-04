"""方法路由与订阅管理：把手机发来的消息翻译成对会话中枢的调用。

这一层**与传输方式无关**——中继长连接和局域网直连共用同一个实例，各自把已经
解密好的消息喂进来。这样做的直接好处是：加一种连接方式不需要复制一遍全部业务
逻辑，也不会出现「中继能用、直连不能用」的功能漂移。

订阅的记账放在这里而不是会话中枢里：中枢只知道「有几个人在看这条会话」，
不知道这些人分别连在哪条线上；断线时由这一层负责把该连接的订阅全部退掉，
避免没人看了还在后台抓帧。

安全边界（2026-08-08 审查后）：
- 设备清单以磁盘为准，感知另一进程的 unpair，并主动踢掉已解绑连接
- 只读配对只能调查询/订阅类方法
- 删除 / 结束会话必须带 confirm=true（手机端确认框之后再发）
- 配对失败、输入、新建会话走滑动窗口限流
"""

from __future__ import annotations

import contextlib
import inspect
import re
import threading
import time
from collections import deque
from collections.abc import Callable

from corral import __version__, observe
from corral.i18n import t
from corral.remote import config as remote_config
from corral.remote import crypto, protocol, ratelimit, shell_terminal
from corral.remote.command_receipts import (
    DEFAULT_LEASE_SEC,
    MAX_LEASE_SEC,
    STATUS_DISPATCHING,
    CommandReceiptStore,
    digest_for_creation,
    digest_for_file,
    digest_for_image,
    digest_for_keys,
    digest_for_text,
    new_host_run_id,
)
from corral.remote.plugin_rpc import PluginRpcManager
from corral.remote.plugins_hub import PluginHub
from corral.remote.quotas import QuotaHub
from corral.remote.sessions import (
    MESSAGE_PAGE_LIMIT,
    MESSAGE_PAGE_LIMIT_MAX,
    ActionError,
    PartialInjectionError,
    SessionHub,
    default_title_spawn_fn,
)

_PAIRING_TTL = 10 * 60  # 配对码有效期：够扫码，又不至于长期挂着一个可用凭据
_EVENT_RECONCILE_MIN_INTERVAL = 0.5
# A slow watch must not accumulate an unbounded per-channel event backlog.
_MAX_HELD_EVENT_COUNT = 512
_MAX_HELD_EVENT_BYTES = 2 * 1024 * 1024

# 只读配对允许的方法（看会话 / 画面 / 搜索；不能输入、不能改布局、不能启停）
_READONLY_METHODS = frozenset(
    {
        protocol.M_HELLO,
        protocol.M_SESSIONS_LIST,
        protocol.M_SESSIONS_WATCH,
        protocol.M_SESSIONS_UNWATCH,
        protocol.M_SESSION_GET,
        protocol.M_SESSION_MESSAGES,
        protocol.M_SESSION_PROMPTS,
        protocol.M_SESSION_USER_PROMPTS,
        protocol.M_SESSION_SKILLS,
        protocol.M_SESSION_FILES,
        protocol.M_SESSION_MODELS,
        protocol.M_SESSION_WATCH,
        protocol.M_SESSION_UNWATCH,
        protocol.M_SCREEN_WATCH,
        protocol.M_SCREEN_UNWATCH,
        protocol.M_SCREEN_SCROLL,
        protocol.M_PROJECTS_LIST,
        protocol.M_RUNTIMES_LIST,
        protocol.M_SEARCH,
        protocol.M_LAYOUT_WATCH,
        protocol.M_LAYOUT_UNWATCH,
        protocol.M_SEARCH_FULLTEXT,
        # Read-only devices watch the desktop terminal stream without a size vote.
        protocol.M_TERMINAL_ATTACH,
        protocol.M_TERMINAL_RESIZE,
        protocol.M_TERMINAL_RESYNC,
        protocol.M_TERMINAL_DETACH,
        protocol.M_TERMINAL_PEEK,
        protocol.M_TERMINAL_PROMPT,
        protocol.M_PUSH_REGISTER,
        protocol.M_SESSION_MARK_READ,
        protocol.M_COMMAND_STATUS,
        protocol.M_MEDIA_IMAGE,
        protocol.M_MEDIA_FILE,
        protocol.M_SESSION_EXPORT,
        protocol.M_QUOTAS_SNAPSHOT,
        protocol.M_QUOTAS_WATCH,
        protocol.M_QUOTAS_UNWATCH,
        protocol.M_PLUGIN_LIST,
        protocol.M_PLUGIN_WATCH,
        protocol.M_PLUGIN_UNWATCH,
        protocol.M_PLUGIN_DOCTOR,
    }
)

# Raw terminal input per request: keystrokes and IME commits, never a paste
# (pastes go through input.text so bracketed paste follows the agent's mode).
_TERMINAL_INPUT_MAX = 16 * 1024


def _terminal_viewer(connection: Connection) -> str:
    """Size-vote identity: one per live connection, shared registry with the TUI."""
    return f"remote:{connection.device_id or connection.device_public_key[:16]}:{id(connection):x}"


def _terminal_theme(params: dict) -> bytes | None:
    from corral.remote.terminal_stream import theme_report

    return theme_report(str(params.get("background") or ""), str(params.get("foreground") or ""))


def _optional_osc_kwargs(fn, osc_report: bytes | None) -> dict[str, bytes]:
    """Pass ``osc_report`` only when non-empty and accepted by ``fn`` (keeps test stubs compatible)."""
    if not osc_report:
        return {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    if "osc_report" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    ):
        return {"osc_report": osc_report}
    return {}


def _terminal_grid(params: dict) -> tuple[int, int]:
    cols = _int_param(params, "cols", 0, max_value=1000)
    rows = _int_param(params, "rows", 0, max_value=500)
    if cols < 1 or rows < 1:
        raise ActionError(protocol.E_USAGE, t("remote.err.bad_terminal_size"))
    return cols, rows


def _terminal_active(params: dict) -> bool:
    """Whether the viewer's window is in front (it takes the pane size).

    Clients before 2026-10-12 omit the field; their attach/resize count as use.
    """
    return params.get("active", True) is not False


# Project shells are reachable only through the terminal stream, paste and
# their own close: never through session, layout, pin, read-state or image
# methods (a shell is not a session and must not enter TUI stores).
_SHELL_KEY_METHODS = frozenset(
    {
        protocol.M_TERMINAL_ATTACH,
        protocol.M_TERMINAL_RESIZE,
        protocol.M_TERMINAL_RESYNC,
        protocol.M_TERMINAL_INPUT,
        protocol.M_TERMINAL_DETACH,
        protocol.M_TERMINAL_THEME,
        protocol.M_TERMINAL_PEEK,
        protocol.M_INPUT_TEXT,
        protocol.M_SHELL_CLOSE,
    }
)


def _reject_misplaced_shell_keys(method: str, params: dict) -> None:
    keys = [params.get("key")]
    if isinstance(params.get("keys"), list):
        keys += params["keys"]
    if method not in _SHELL_KEY_METHODS and any(shell_terminal.is_shell_key(str(k or "")) for k in keys):
        raise ActionError(protocol.E_USAGE, t("remote.err.shell_key_not_session"))


# 需要二次确认的破坏性操作
_CONFIRM_METHODS = frozenset(
    {
        protocol.M_SESSION_DELETE,
        protocol.M_SESSION_STOP,
    }
)

# tmux 键名白名单：字母数字、修饰前缀（含 C-_ / S-Up / C-S-minus）、具名特殊键。
# 与桌面内嵌「其余一律放行」对齐，避免手机侧合法控制键被误拒。
_TMUX_KEY_RE = re.compile(
    r"^(?:"
    r"[A-Za-z0-9]"
    r"|(?:[CMS]-)+[A-Za-z0-9_\\^[\]@/-]+"
    r"|C-Space|M-Space"
    r"|Enter|Escape|Space|Tab|BSpace|BTab|DC|IC"
    r"|Up|Down|Left|Right|Home|End|PageUp|PageDown|PPage|NPage"
    r"|F(?:[1-9]|1[0-2])"
    r"|KP/\d|KPEnter"
    r")$"
)

_PUSH_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# Slow read-only methods: a cold multi-MB history parse, a tmux screen capture
# or a sessions-list snapshot build can take seconds. They run on bounded
# per-connection workers so the serial encrypted channel keeps serving input,
# terminal attach and short RPCs while one read is in flight. Everything else
# stays inline: ordering-sensitive input/attach/layout/mutation frames never
# overtake each other. See `RemoteService.dispatch`.
#
# sessions.watch is deliberately NOT in this set: its subscribe/unsubscribe
# effect must stay in serial arrival order on the reader thread. dispatch()
# splits it instead (subscribe inline, only the list payload off-thread).
_CONCURRENT_READ_METHODS = frozenset(
    {
        protocol.M_SESSION_GET,
        protocol.M_SESSION_MESSAGES,
        protocol.M_SESSION_TOOL_DETAIL,
        protocol.M_SESSION_PROMPTS,
        protocol.M_SESSION_USER_PROMPTS,
        protocol.M_SESSION_SKILLS,
        protocol.M_SESSION_FILES,
        protocol.M_SESSION_MODELS,
        protocol.M_MEDIA_IMAGE,
        protocol.M_MEDIA_FILE,
        protocol.M_SEARCH,
        protocol.M_SEARCH_FULLTEXT,
        protocol.M_PROJECTS_LIST,
        protocol.M_RUNTIMES_LIST,
        protocol.M_TERMINAL_PEEK,
        protocol.M_SESSIONS_LIST,
        protocol.M_SESSION_EXPORT,
        protocol.M_QUOTAS_SNAPSHOT,
        protocol.M_PLUGIN_LIST,
    }
)
# Concurrent slow reads one connection may run. Excess requests get a retryable
# `unavailable` immediately; they are never queued behind the current read.
_MAX_CONCURRENT_READS = 8
# History/image/search reads that can materialize large native state. The
# per-connection slots above do not bound two phones opening cold histories at
# once, so these methods additionally share one process-wide budget. A single
# connection's full allowance remains available; a second bulk loader is told
# to retry instead of multiplying cold parses. Metadata-only reads
# (`session.get`, `projects.list`, `runtimes.list`) stay outside this gate.
_GLOBAL_HISTORY_READ_METHODS = frozenset(
    {
        protocol.M_SESSION_MESSAGES,
        protocol.M_SESSION_TOOL_DETAIL,
        protocol.M_SESSION_PROMPTS,
        protocol.M_SESSION_USER_PROMPTS,
        protocol.M_SESSION_WATCH,
        protocol.M_MEDIA_IMAGE,
        protocol.M_MEDIA_FILE,
        protocol.M_SEARCH,
        protocol.M_SEARCH_FULLTEXT,
        protocol.M_SESSION_EXPORT,
    }
)
_MAX_GLOBAL_HISTORY_READS = 8
# Preserve arrival order of accepted lifecycle mutations for each session
# while keeping unrelated sessions, terminal traffic and list reads responsive.
_CONCURRENT_LIFECYCLE_METHODS = frozenset(
    {
        protocol.M_SESSION_NEW,
        protocol.M_SESSION_RESUME,
        protocol.M_SESSION_RESTART,
        protocol.M_SESSION_HANDOFF,
        protocol.M_SESSION_COPY,
        protocol.M_SESSION_STOP,
        protocol.M_SESSION_DELETE,
        protocol.M_SESSION_SET_MODEL,
    }
)
_MAX_CONCURRENT_LIFECYCLE = 4


class _DataBind:
    """控制面签发的短时数据面令牌。绑定设备公钥，一次性，超时作废。"""

    __slots__ = ("device_public_key", "connection", "expires_at")

    def __init__(self, device_public_key: str, connection: Connection, expires_at: float) -> None:
        self.device_public_key = device_public_key
        self.connection = connection
        self.expires_at = expires_at


class Connection:
    """一条已完成加密握手的逻辑连接。``send`` 必须是线程安全的。

    旧手机只有控制面 ``send``。新手机附着数据面后，大历史与终端帧走
    ``data_send``；未附着时全部仍走 ``send``，行为与今天完全一致。
    """

    def __init__(self, device_public_key: str, send, *, address: str = "") -> None:
        self.device_public_key = device_public_key
        self.send = send
        self.data_send = None  # 可选：数据面 writer；未附着则为 None
        self.address = address
        self.paired = False
        self.device_name = ""
        self.device_id = ""
        self.access = "full"
        self.channels: set[str] = set()
        self.closed = False
        self.compression_enabled = False
        self.command_receipts = False  # hello 协商 want_command_receipts 后打开
        self.chat_streaming = False    # hello 协商 want_chat_streaming 后打开
        self.close_hook = None  # 可选：() -> None，用于踢掉控制面底层传输
        self.data_close_hook = None  # 可选：() -> None，只关数据面
        self.data_channel = None  # 数据面 HostChannel 身份，供拆绑时对号入座
        # Per-process client instance (`ci` on every request). Empty for legacy clients.
        self.instance_id = ""
        self.attached_at = 0.0
        self.terminal_theme: bytes | None = None
        self.terminal_prompt_requests: dict[str, str] = {}
        # Pending session.watch generations, guarded by RemoteService._lock.
        # A late worker may return its snapshot but must never resurrect a
        # subscription retired by a newer watch, unwatch or disconnect.
        self.session_watch_epochs: dict[str, int] = {}
        self.session_watch_pending: set[str] = set()
        # Bounded slots for this connection's slow read-only RPCs (dispatch()).
        # Per connection, so one device's cold history read cannot make another
        # device's `projects.list` or `terminal.peek` retry.
        self.read_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_READS)
        self.lifecycle_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_LIFECYCLE)
        # Ordered snapshot handoff for one channel. A `session.watch` response is
        # the baseline its following ephemeral frames apply to, so events for
        # that channel are queued while the response is built and written, then
        # flushed against that baseline in order. `_channel_gates` serialises
        # concurrent watch responses per channel; `_held_events` is a per-channel
        # FIFO guarded by `_event_lock`. Other channels and other connections are
        # never gated.
        self._event_lock = threading.RLock()
        self._channel_gates: dict[str, tuple[threading.RLock, int]] = {}
        self._held_events: dict[str, _HeldEventQueue] = {}

    def emit(self, message: dict, *, data: bool = False) -> None:
        """按平面发一帧。数据面未附着或 ``data=False`` 时走控制面。"""
        writer = self.data_send if data and self.data_send is not None else self.send
        writer(message)

    def _channel_gate(self, channel: str) -> threading.RLock:
        with self._event_lock:
            existing = self._channel_gates.get(channel)
            gate, users = existing if existing is not None else (threading.RLock(), 0)
            self._channel_gates[channel] = (gate, users + 1)
            return gate

    def _release_channel_gate(self, channel: str) -> None:
        with self._event_lock:
            gate, users = self._channel_gates[channel]
            if users == 1:
                del self._channel_gates[channel]
            else:
                self._channel_gates[channel] = (gate, users - 1)

    @contextlib.contextmanager
    def channel_baseline(self, channel: str):
        """Hold a channel's events across one snapshot response and its write.

        The caller reads the snapshot and writes the response inside this
        context, records what the response actually carries with
        ``baseline.snapshot(payload)``, and the flush then resolves the queued
        frames against exactly that baseline. Concurrent watch workers are
        serialised per channel; callers must not nest one baseline for the same
        channel.
        """
        gate = self._channel_gate(channel)
        try:
            with gate:
                with self._event_lock:
                    self._held_events[channel] = _HeldEventQueue()
                baseline = _ChannelBaseline()
                try:
                    yield baseline
                finally:
                    self._flush_held_events(channel, baseline)
        finally:
            self._release_channel_gate(channel)

    def emit_event(self, channel: str, message: dict, *, data: bool = False) -> None:
        """Deliver a pushed event, or queue it behind an active channel baseline."""
        if channel.startswith("session:"):
            with self._event_lock:
                held = self._held_events.get(channel)
                if held is not None:
                    held.append(message, data)
                else:
                    # Keep the admission check and writer handoff atomic with
                    # installing a snapshot gate. Otherwise an earlier event
                    # can be delayed until after the watch response.
                    self.emit(message, data=data)
            return
        self.emit(message, data=data)

    def _flush_held_events(self, channel: str, baseline: _ChannelBaseline) -> None:
        with self._event_lock:
            pending = self._held_events.pop(channel, None)
            if pending is None:
                return
            if pending.overflowed:
                # The batch may have lost durable as well as ephemeral frames.
                # One explicit gap instructs the client to fetch a fresh tail.
                try:
                    self.emit(protocol.event(channel, {"resync": True}))
                except Exception:
                    pass
                return
            held = pending.frames
            if not baseline.written:
                # No baseline reached the client: durable frames still have to
                # be delivered, but a stream frame would be applied without
                # one, so it waits for the next watch response instead.
                held = [frame for frame in held if not frame.stream_id]
            # Keep the lock across the writes: an event admitted after this
            # pop must reach the writer after the queued frames, not before.
            for frame in _rebase_held_frames(held, baseline.streams):
                try:
                    self.emit(frame.message, data=frame.lane)
                except Exception:
                    continue


# A request that needs session data while the host's first scan is still
# loading waits this long (client RPC timeout is 20 s), then gets a retryable
# `unavailable` instead of a half-loaded store.
_HUB_READY_WAIT = 15.0
# Startup queries wait independently, never in the serial encrypted-channel
# worker or an unbounded executor queue. Writes remain retryable until ready.
_MAX_STARTUP_QUERIES = 8
_INDEX_INDEPENDENT_METHODS = frozenset({
    protocol.M_HELLO, protocol.M_PAIR, protocol.M_RUNTIMES_LIST,
    protocol.M_QUOTAS_SNAPSHOT, protocol.M_QUOTAS_WATCH, protocol.M_QUOTAS_UNWATCH,
    protocol.M_PLUGIN_LIST, protocol.M_PLUGIN_WATCH, protocol.M_PLUGIN_UNWATCH,
    protocol.M_PLUGIN_SET_ENABLED, protocol.M_PLUGIN_INSTALL, protocol.M_PLUGIN_UPGRADE,
    protocol.M_PLUGIN_REMOVE, protocol.M_PLUGIN_DOCTOR,
})

# Concurrent control planes one device key may hold (several app instances on
# one machine, e.g. the installed Mac app plus a Debug build).
_MAX_CONTROL_PLANES_PER_DEVICE = 4


def _superseded_by(connection: Connection, existing) -> list[Connection]:
    """Older control planes the new one replaces.

    A reconnect from the same client instance (path change, socket the client
    already abandoned) replaces its predecessor; keeping it would leave the
    device counted online and burn a channel slot. Different instances of the
    same device key coexist, so two app copies never evict each other in a
    loop. Clients without an instance id keep the legacy one-per-key rule.
    """
    same_key = [
        other
        for other in existing
        if other is not connection and other.device_public_key == connection.device_public_key
    ]
    superseded = [
        other
        for other in same_key
        if not connection.instance_id
        or not other.instance_id
        or other.instance_id == connection.instance_id
    ]
    survivors = sorted(
        (other for other in same_key if other not in superseded),
        key=lambda other: other.attached_at,
    )
    overflow = len(survivors) + 1 - _MAX_CONTROL_PLANES_PER_DEVICE
    if overflow > 0:
        superseded.extend(survivors[:overflow])
    return superseded


class RemoteService:
    def __init__(
        self,
        hub: SessionHub | None = None,
        *,
        quotas: QuotaHub | None = None,
        plugins_hub: PluginHub | None = None,
    ) -> None:
        self.hub = hub or SessionHub(
            on_event=self._dispatch_event,
            title_spawn_fn=default_title_spawn_fn,
        )
        if hub is not None:
            hub._on_event = self._dispatch_event
        self._explicit_quotas = quotas is not None
        self.quotas = quotas or QuotaHub(on_event=self._dispatch_event)
        if quotas is not None:
            quotas._on_event = self._dispatch_event
        self.plugins_hub = plugins_hub or PluginHub(
            on_event=self._dispatch_event,
            on_capabilities_changed=self._broadcast_plugin_capabilities,
        )
        if plugins_hub is not None:
            plugins_hub._on_event = self._dispatch_event
            plugins_hub._on_capabilities_changed = self._broadcast_plugin_capabilities
        self._plugin_rpc = PluginRpcManager(on_event=self._dispatch_event)
        self.state = remote_config.load_state()
        # 服务自持「上次加载」mtime：模块全局会被同进程的 remove_device 写脏，
        # 不能用来判断「磁盘是否相对我这份快照变了」。
        self._state_mtime = remote_config.state_mtime()
        self._lock = threading.Lock()
        self._connections: set[Connection] = set()
        self._subscribers: dict[str, set[Connection]] = {}
        self._audit: list[dict] = []  # 最近远程操作，供 status 展示
        self._data_binds: dict[str, _DataBind] = {}
        self.host_run_id = new_host_run_id()
        self.receipts = CommandReceiptStore(self.host_run_id)
        self._input_slots = threading.BoundedSemaphore(32)
        self._prompt_slots = threading.BoundedSemaphore(4)
        self._quota_slots = threading.BoundedSemaphore(4)
        self._startup_slots = threading.BoundedSemaphore(_MAX_STARTUP_QUERIES)
        self._lifecycle_lock = threading.Lock()
        self._lifecycle_queues: dict[str, deque[Callable[[], None]]] = {}
        # Process-wide admission for generated-history/image/search reads.
        # Saturation refuses immediately; no waiter queue is created.
        self._history_read_slots = threading.BoundedSemaphore(
            _MAX_GLOBAL_HISTORY_READS
        )
        self._input_targets: set[str] = set()
        self._input_lock = threading.Lock()
        self._input_target_free = threading.Condition(self._input_lock)
        self._file_uploads_lock = threading.Lock()
        self._file_uploads: dict[tuple[int, str], dict] = {}
        self._last_reconcile_at = float("-inf")
        self._last_terminal_theme: bytes | None = None

    def _remember_theme(self, connection: Connection, params: dict) -> bytes | None:
        """Record a writable client's theme and return the best known OSC report."""
        if connection.access == "readonly":
            return None
        explicit = _terminal_theme(params)
        if explicit:
            connection.terminal_theme = explicit
            self._last_terminal_theme = explicit
            note = getattr(self.hub, "note_terminal_theme", None)
            if callable(note):
                note(explicit)
        return explicit or connection.terminal_theme or self._last_terminal_theme

    # -- 状态同步 ---------------------------------------------------------

    def refresh_state(self) -> remote_config.RemoteState:
        """从磁盘重载；另一进程的 unpair / 轮换 token 靠这个被看见。"""
        self.state = remote_config.reload_state_if_changed(
            self.state, known_mtime=self._state_mtime
        )
        self._state_mtime = remote_config.state_mtime()
        return self.state

    def _sync_state_mtime(self) -> None:
        """本服务刚写过盘（配对 / touch）后对齐自持 mtime。"""
        self._state_mtime = remote_config.state_mtime()

    def reconcile_devices(self) -> int:
        """踢掉已不在磁盘清单里的连接。返回被踢数量。"""
        self._last_reconcile_at = time.monotonic()
        self.refresh_state()
        known = {d.public_key for d in self.state.devices}
        kicked = 0
        with self._lock:
            targets = [c for c in self._connections if c.paired and c.device_public_key not in known]
        for connection in targets:
            observe.event("remote_device_revoked", device=connection.device_name or connection.device_id)
            self._kick(connection)
            kicked += 1
        return kicked

    def _kick(self, connection: Connection) -> None:
        connection.paired = False
        connection.closed = True
        hook = connection.close_hook
        self.detach(connection)
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def kick_device(self, device_id: str = "", *, public_key: str = "") -> int:
        """按设备 id 或公钥断开在线连接。unpair 后由 daemon 对账即可，此方法供测试。"""
        with self._lock:
            targets = [
                c
                for c in self._connections
                if (device_id and c.device_id == device_id)
                or (public_key and c.device_public_key == public_key)
            ]
        for connection in targets:
            self._kick(connection)
        return len(targets)

    def online_devices(self) -> list[dict]:
        self.refresh_state()
        with self._lock:
            connections = list(self._connections)
        result = []
        for connection in connections:
            if connection.closed or not connection.paired:
                continue
            result.append(
                {
                    "id": connection.device_id,
                    "name": connection.device_name,
                    "access": connection.access,
                    "address": connection.address,
                    "public_key": connection.device_public_key[:16] + "…",
                }
            )
        return result

    def recent_audit(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return list(self._audit[-limit:])

    def record_rpc_timing(
        self,
        connection: Connection,
        method: str,
        duration_ms: int,
        *,
        plane: str,
        ok: bool,
        req_id: int = 0,
    ) -> None:
        """Slice0 分段计时：服务端业务耗时进 audit，供 status/快照展示。

        只记低基数事实（方法、耗时、平面、成败），不记会话 key、正文与参数，
        与 observe 脱敏口径一致。失败请求（鉴权/参数/内部错误）不记，
        由 remote_method_failed / remote_response_send_failed 覆盖。
        """
        entry = {
            "ts": time.time(),
            "method": method,
            "device": connection.device_name or connection.device_id or "?",
            "access": connection.access,
            "duration_ms": max(0, int(duration_ms)),
            "plane": plane,
            "ok": bool(ok),
            "req_id": int(req_id),
        }
        with self._lock:
            self._audit.append(entry)
            if len(self._audit) > 100:
                self._audit = self._audit[-100:]

    # NOTE: _audit_event 已删除（audit 只收 record_rpc_timing 的成功耗时条目；
    # 失败请求由 remote_method_failed / remote_response_send_failed 覆盖）。

    # -- 配对 -------------------------------------------------------------

    def begin_pairing(self, ttl: float = _PAIRING_TTL, *, mode: str = "full") -> str:
        code = crypto.new_pairing_code()
        remote_config.write_pairing(code, ttl, mode=mode)
        return code

    def pairing_open(self) -> bool:
        return remote_config.read_pairing() is not None

    def is_known_device(self, device_public_key: str) -> bool:
        self.refresh_state()
        return remote_config.find_device(self.state, device_public_key) is not None

    def device_access(self, device_public_key: str) -> str:
        self.refresh_state()
        device = remote_config.find_device(self.state, device_public_key)
        return device.access if device is not None else "full"

    def accepts(self, device_public_key: str) -> bool:
        """握手阶段的准入判断：已配对设备随时可进，陌生设备只在配对窗口内放行。"""
        return self.is_known_device(device_public_key) or self.pairing_open()

    # -- 连接生命周期 -----------------------------------------------------

    def attach(self, connection: Connection) -> None:
        self.refresh_state()
        device = remote_config.find_device(self.state, connection.device_public_key)
        connection.paired = device is not None
        if device is not None:
            connection.device_name = device.name
            connection.device_id = device.id
            connection.access = device.access
            remote_config.touch_device(self.state, connection.device_public_key)
            self._sync_state_mtime()
        connection.attached_at = time.monotonic()
        with self._lock:
            superseded = _superseded_by(connection, self._connections)
            self._connections.add(connection)
        for old in superseded:
            observe.event(
                "remote_device_superseded",
                device=old.device_name or old.device_id,
                address=old.address,
            )
            self._supersede(old)
        observe.event(
            "remote_device_attached",
            device=connection.device_name or connection.device_id,
            reason="控制面连接",
        )

    def _supersede(self, connection: Connection) -> None:
        hook = connection.close_hook
        connection.close_hook = None
        self.detach(connection, reason="被同一设备的新控制面取代")
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def detach(self, connection: Connection, *, reason: str = "控制面断开") -> None:
        """控制面断开：设备离线，退订，并关掉已附着的数据面。"""
        connection.closed = True
        data_hook = connection.data_close_hook
        connection.data_close_hook = None
        connection.data_send = None
        connection.data_channel = None
        with self._lock:
            for key in list(connection.session_watch_pending):
                connection.session_watch_epochs[key] = (
                    connection.session_watch_epochs.get(key, 0) + 1
                )
            connection.session_watch_pending.clear()
            was_attached = connection in self._connections
            self._connections.discard(connection)
            stale = [token for token, bind in self._data_binds.items() if bind.connection is connection]
            for token in stale:
                self._data_binds.pop(token, None)
            channels = list(connection.channels)
            for channel in channels:
                subscribers = self._subscribers.get(channel)
                if subscribers is not None:
                    subscribers.discard(connection)
                    if not subscribers:
                        self._subscribers.pop(channel, None)
            connection.channels.clear()
        for channel in channels:
            self._release_channel(channel, connection)
        conn_id = id(connection)
        with self._file_uploads_lock:
            stale_uploads = [k for k in self._file_uploads if k[0] == conn_id]
            for k in stale_uploads:
                self._file_uploads.pop(k, None)
        if data_hook is not None:
            try:
                data_hook()
            except Exception:
                pass
        if was_attached:
            observe.event(
                "remote_device_detached",
                device=connection.device_name or connection.device_id,
                reason=reason,
            )

    def attach_data_plane(self, token: str, device_public_key: str, send, close_hook, channel) -> Connection | None:
        """把第二条物理连接附着到已有逻辑 Connection。校验失败返回 None，不得踢控制面。"""
        now = time.time()
        with self._lock:
            bind = self._data_binds.get(token)
            if bind is None:
                return None
            if bind.expires_at <= now:
                self._data_binds.pop(token, None)
                return None
            if bind.device_public_key != device_public_key:
                return None
            connection = bind.connection
            if connection.closed or connection not in self._connections:
                self._data_binds.pop(token, None)
                return None
            self._data_binds.pop(token, None)
        old_hook = connection.data_close_hook
        old_channel = connection.data_channel
        connection.data_close_hook = None
        if old_hook is not None and old_channel is not channel:
            try:
                old_hook()
            except Exception:
                pass
        connection.data_send = send
        connection.data_close_hook = close_hook
        connection.data_channel = channel
        observe.event(
            "remote_data_plane_attached",
            device=connection.device_name or connection.device_id,
            reason="数据面连接",
        )
        return connection

    def detach_data_plane(self, connection: Connection, channel) -> None:
        """仅数据面断开：控制面保持，允许之后重新签发 data_bind。"""
        if connection.data_channel is not channel:
            return
        connection.data_send = None
        connection.data_close_hook = None
        connection.data_channel = None
        observe.event(
            "remote_data_plane_detached",
            device=connection.device_name or connection.device_id,
            reason="数据面断开",
        )

    def _purge_data_binds(self) -> None:
        now = time.time()
        with self._lock:
            stale = [token for token, bind in self._data_binds.items() if bind.expires_at <= now]
            for token in stale:
                self._data_binds.pop(token, None)

    def _issue_data_bind(self, connection: Connection) -> str:
        self._purge_data_binds()
        token = crypto.random_id(16)
        bind = _DataBind(
            device_public_key=connection.device_public_key,
            connection=connection,
            expires_at=time.time() + protocol.DATA_BIND_TTL_SEC,
        )
        with self._lock:
            self._data_binds[token] = bind
        observe.event("remote_data_bind_issued", device=connection.device_name or connection.device_id)
        return token

    def _subscribe_locked(self, connection: Connection, channel: str) -> bool:
        """Subscribe while the caller owns ``_lock`` (watch finalization)."""
        if channel in connection.channels:
            return False
        connection.channels.add(channel)
        self._subscribers.setdefault(channel, set()).add(connection)
        return True

    def _subscribe(self, connection: Connection, channel: str) -> bool:
        with self._lock:
            return self._subscribe_locked(connection, channel)

    def _unsubscribe(self, connection: Connection, channel: str) -> bool:
        with self._lock:
            if channel not in connection.channels:
                return False
            connection.channels.discard(channel)
            subscribers = self._subscribers.get(channel)
            if subscribers is not None:
                subscribers.discard(connection)
                if not subscribers:
                    self._subscribers.pop(channel, None)
        return True

    def _release_channel(self, channel: str, connection: Connection) -> None:
        """连接断开时把中枢侧的订阅计数减回去，别让后台白抓帧。"""
        if channel == protocol.CH_SESSIONS:
            self.hub.unwatch_sessions()
        elif channel == protocol.CH_LAYOUT:
            self.hub.unwatch_layout()
        elif channel == protocol.CH_QUOTAS:
            self.quotas.unwatch()
        elif channel == "workflows" or channel.startswith("workflow:"):
            with self._lock:
                still_watched = bool(self._subscribers.get(channel))
            if not still_watched:
                self._plugin_rpc.notify_channel_empty(channel)
        elif channel.startswith("screen:"):
            self.hub.unwatch_screen(channel[len("screen:") :])
        elif channel.startswith("term:"):
            self.hub.terminal_detach(channel[len("term:") :], _terminal_viewer(connection))
        elif channel.startswith("session:"):
            self.hub.unwatch_conversation(channel[len("session:") :])

    def _dispatch_event(self, channel: str, data) -> None:
        with self._lock:
            has_targets = bool(self._subscribers.get(channel))
        if not has_targets:
            return
        # 事件推送前顺手对账一次，避免已解绑设备还在收画面；高频终端帧复用 0.5 s 窗口。
        if (time.monotonic() - self._last_reconcile_at) >= _EVENT_RECONCILE_MIN_INTERVAL:
            self.reconcile_devices()
        with self._lock:
            targets = list(self._subscribers.get(channel, ()))
        if not targets:
            return
        is_stream_event = isinstance(data, dict) and data.get("kind") == "stream"
        message = protocol.event(channel, data)
        # Keep ephemeral stream frames on the control lane for strict FIFO order
        # with durable `messages` and `history_reset` events.
        via_data = channel.startswith(("screen:", "term:"))
        for connection in targets:
            if connection.closed:
                continue
            if is_stream_event and not connection.chat_streaming:
                continue
            try:
                connection.emit_event(channel, message, data=via_data)
            except Exception:
                continue

    # -- 消息处理 ---------------------------------------------------------

    def dispatch(self, connection: Connection, message: dict, *, reply=None) -> None:
        """Transport entry: keep slow read-only RPCs off the serial channel worker.

        A decrypted frame normally runs through `handle` on the channel's reader
        thread, which keeps input/attach/mutation ordering. A whitelisted read
        instead takes one of this connection's bounded slots and runs on its own
        daemon thread, so the next frame (typing, mark-read, terminal attach)
        never waits behind a cold multi-MB parse. Saturation returns the
        retryable `unavailable` code immediately; nothing is queued and no
        client timeout is lengthened.

        Admission, startup readiness, device/read-only checks and handler
        validation still run through `handle` → `_invoke`.

        sessions.watch and session.watch are split: subscription retirement
        stays ordered while expensive payloads run on read workers. Async
        completions never re-enter the ordinary handlers or resurrect an
        unsubscribed watch. A per-key session-watch epoch balances the hub
        reference when unwatch/disconnect wins the race with a cold read.
        """
        method = str(message.get("m") or "")
        if message.get("t") == "req" and method == protocol.M_SESSIONS_WATCH:
            self._dispatch_sessions_watch(connection, message, reply=reply)
            return
        if message.get("t") == "req" and method == protocol.M_SESSION_WATCH:
            self._dispatch_session_watch(connection, message, reply=reply)
            return
        if message.get("t") == "req" and method in _CONCURRENT_LIFECYCLE_METHODS:
            self._dispatch_lifecycle(connection, message, reply=reply)
            return
        if message.get("t") != "req" or method not in _CONCURRENT_READ_METHODS:
            self.handle(connection, message, reply=reply)
            return
        inbound = reply if reply is not None else connection.send
        req_id = int(message.get("id") or 0)
        if not connection.read_slots.acquire(blocking=False):
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return
        global_slot = method in _GLOBAL_HISTORY_READ_METHODS
        if global_slot and not self._history_read_slots.acquire(blocking=False):
            connection.read_slots.release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return

        def release() -> None:
            connection.read_slots.release()
            if global_slot:
                self._history_read_slots.release()

        def run() -> None:
            try:
                if connection.closed:
                    return
                # Re-enters the normal dispatcher: a request that still needs
                # the first index scan is handed to the bounded startup waiter
                # and releases this read slot immediately.
                self.handle(connection, message, reply=inbound)
            except Exception as exc:
                # _handle_request already reports handler failures; this covers
                # admission-level faults (readiness hook, malformed request) so
                # the client gets a retryable error instead of a silent gap.
                observe.event("remote_method_failed", method=method, error=str(exc))
                try:
                    inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
                except Exception:
                    pass
            finally:
                release()

        try:
            threading.Thread(target=run, daemon=True, name="remote-read-rpc").start()
        except RuntimeError:
            release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))

    def _dispatch_lifecycle(self, connection: Connection, message: dict, *, reply=None) -> None:
        """Queue at admission, before a worker can overtake an earlier request."""
        method = str(message.get("m") or "")
        inbound = reply if reply is not None else connection.send
        req_id = int(message.get("id") or 0)
        if not connection.lifecycle_slots.acquire(blocking=False):
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return

        params = message.get("p")
        raw_key = params.get("key") if isinstance(params, dict) else None
        key = raw_key.strip() if isinstance(raw_key, str) and method != protocol.M_SESSION_NEW else ""
        resolver = getattr(self.hub, "resolve_session_key", None)
        if key and connection.paired and resolver is not None:
            try:
                key = resolver(key) or key
            except Exception:
                # The ordinary handler still validates and resolves the target.
                pass

        def run() -> None:
            try:
                if not connection.closed:
                    self.handle(connection, message, reply=inbound)
            except Exception as exc:
                observe.event("remote_method_failed", method=method, error=str(exc))
                with contextlib.suppress(Exception):
                    inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
            finally:
                connection.lifecycle_slots.release()

        try:
            if not key or not connection.paired:
                threading.Thread(target=run, daemon=True, name="remote-lifecycle-rpc").start()
                return
            with self._lifecycle_lock:
                queue = self._lifecycle_queues.get(key)
                if queue is not None:
                    queue.append(run)
                    return
                self._lifecycle_queues[key] = deque([run])
                try:
                    threading.Thread(target=self._drain_lifecycle, args=(key,), daemon=True,
                                     name="remote-lifecycle-rpc").start()
                except RuntimeError:
                    del self._lifecycle_queues[key]
                    raise
        except RuntimeError:
            connection.lifecycle_slots.release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))

    def _drain_lifecycle(self, key: str) -> None:
        while True:
            with self._lifecycle_lock:
                queue = self._lifecycle_queues[key]
                if not queue:
                    del self._lifecycle_queues[key]
                    return
                run = queue.popleft()
            run()

    def _check_access(self, connection: Connection, method: str, params: dict) -> None:
        """Shared pre-handler admission: revocation, pairing, readiness, readonly.

        Used by both the serial `_invoke` path and the split sessions.watch
        dispatch so the watch keeps exactly the same authorization without a
        second protocol dispatcher. Raises ActionError on denial.
        """
        if connection.paired and not self.is_known_device(connection.device_public_key):
            self._kick(connection)
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.device_unpaired"))
        if connection.paired:
            connection.access = self.device_access(connection.device_public_key)
        if method == protocol.M_PAIR or method == protocol.M_HELLO:
            return
        if not connection.paired:
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.device_not_paired"))
        wait_ready = getattr(self.hub, "wait_ready", None)
        if (
            method not in _INDEX_INDEPENDENT_METHODS
            and not self._plugin_rpc.handles(method)
            and wait_ready is not None
            and not wait_ready(0)
        ):
            raise ActionError(protocol.E_UNAVAILABLE, t("remote.err.host_starting"))
        if connection.access == "readonly" and (
            (method not in _READONLY_METHODS and not self._plugin_rpc.is_readonly_method(method))
            or shell_terminal.is_shell_key(params.get("key"))
        ):
            code = protocol.E_FORBIDDEN if method.startswith("plugin.") else protocol.E_UNAUTHORIZED
            raise ActionError(code, t("remote.err.readonly"))
        _reject_misplaced_shell_keys(method, params)
        if method in _CONFIRM_METHODS and not bool(params.get("confirm")):
            raise ActionError(
                protocol.E_USAGE,
                t("remote.err.need_confirm"),
            )

    def _send_success(
        self,
        connection: Connection,
        method: str,
        message: dict,
        data,
        inbound,
        started: float,
    ) -> bool:
        """Shared success serialization: timing audit, writer, compression.

        Used by both the serial `_handle_request` path and the split
        sessions.watch payload worker so large list responses share response
        routing instead of growing a second sender. Returns whether the
        response reached the writer: a failed write must not be treated as a
        delivered `session.watch` baseline.
        """
        duration_ms = int((time.perf_counter() - started) * 1000)
        writer = self._writer_for_response(connection, method, inbound)
        data_send = connection.data_send
        plane = "data" if (data_send is not None and writer is data_send) else "control"
        self.record_rpc_timing(
            connection, method, duration_ms, plane=plane, ok=True,
            req_id=int(message.get("id") or 0),
        )
        response = protocol.response(int(message.get("id") or 0), data)
        negotiate_compression = (
            not connection.compression_enabled and self._requests_compression(message)
        )
        if negotiate_compression:
            response["wire"] = {"version": 1, "compression": "deflate"}
        writer = self._writer_for_response(connection, method, inbound)
        try:
            writer(response)
        except Exception as exc:
            observe.event("remote_response_send_failed", method=method, error=str(exc))
            try:
                connection.send(protocol.error(
                    int(message.get("id") or 0), protocol.E_INTERNAL, t("remote.err.internal"),
                ))
            except Exception:
                return False
            return False
        if negotiate_compression:
            connection.compression_enabled = True
        return True

    def _dispatch_sessions_watch(self, connection: Connection, message: dict, *, reply=None) -> None:
        """Split sessions.watch: subscribe inline, payload off-thread.

        Authorization/startup validation and the subscribe/watch-count effect
        run here on the channel's serial reader thread, in arrival order.
        Only the expensive `_sessions_list_payload` runs on a bounded
        per-connection read worker. The async completion sends the payload
        with the shared success serializer and never touches subscription
        state, so unwatch/disconnect races cannot gain a late subscription.
        """
        method = protocol.M_SESSIONS_WATCH
        inbound = reply if reply is not None else connection.send
        req_id = int(message.get("id") or 0)
        params = message.get("p") if isinstance(message.get("p"), dict) else {}
        started = time.perf_counter()
        # Startup readiness defers exactly like handle(): no subscription, no
        # slot taken, bounded waiter instead of blocking this channel.
        if connection.paired:
            wait_ready = getattr(self.hub, "wait_ready", None)
            if wait_ready is not None and not wait_ready(0):
                self._defer_startup_query(connection, message, wait_ready, reply=reply)
                return
        if not connection.read_slots.acquire(blocking=False):
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return

        def release() -> None:
            connection.read_slots.release()

        try:
            self._check_access(connection, method, params)
        except ActionError as exc:
            release()
            inbound(protocol.error(req_id, exc.code, exc.message))
            return
        except Exception as exc:
            release()
            observe.event("remote_method_failed", method=method, error=str(exc))
            inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
            return
        try:
            if self._subscribe(connection, protocol.CH_SESSIONS):
                self.hub.watch_sessions()
        except Exception as exc:
            release()
            observe.event("remote_method_failed", method=method, error=str(exc))
            inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
            return

        def run() -> None:
            try:
                if connection.closed:
                    return
                try:
                    payload = self._sessions_list_payload(dict(params))
                except ActionError as exc:
                    try:
                        inbound(protocol.error(req_id, exc.code, exc.message))
                    except Exception:
                        pass
                    return
                except Exception as exc:
                    observe.event("remote_method_failed", method=method, error=str(exc))
                    try:
                        inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
                    except Exception:
                        pass
                    return
                # Never re-subscribe here: watch/unwatch/disconnect may have
                # run on the reader thread while this payload was in flight.
                # Subscription state and hub counts were settled inline above.
                try:
                    self._send_success(connection, method, message, payload, inbound, started)
                except Exception as exc:
                    observe.event("remote_method_failed", method=method, error=str(exc))
                    try:
                        inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
                    except Exception:
                        pass
            finally:
                release()

        try:
            threading.Thread(target=run, daemon=True, name="remote-watch-rpc").start()
        except RuntimeError:
            release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))

    def _dispatch_session_watch(self, connection: Connection, message: dict, *, reply=None) -> None:
        """Load a conversation off-thread without letting a late watch resurrect.

        The first hub call owns one temporary watcher reference but is not yet
        on this connection's channel. If unwatch/disconnect/a newer watch wins,
        that reference is dropped instead of being subscribed late. Once the
        channel is attached, a second cheap page closes the pre-subscription
        gap and includes any replay deltas that arrived during the cold read.
        """
        method = protocol.M_SESSION_WATCH
        inbound = reply if reply is not None else connection.send
        req_id = int(message.get("id") or 0)
        params = message.get("p") if isinstance(message.get("p"), dict) else {}
        started = time.perf_counter()
        if connection.paired:
            wait_ready = getattr(self.hub, "wait_ready", None)
            if wait_ready is not None and not wait_ready(0):
                self._defer_startup_query(connection, message, wait_ready, reply=reply)
                return
        if not connection.read_slots.acquire(blocking=False):
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return
        if not self._history_read_slots.acquire(blocking=False):
            connection.read_slots.release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return

        def release() -> None:
            connection.read_slots.release()
            self._history_read_slots.release()

        key = ""
        channel = ""
        epoch = 0
        needs_hub_watch = False
        try:
            self._check_access(connection, method, params)
            key = _key(params)
            limit = _int_param(params, "limit", MESSAGE_PAGE_LIMIT, max_value=MESSAGE_PAGE_LIMIT_MAX)
            after_seq = _optional_int_param(params, "after_seq")
            generation = _optional_int_param(params, "generation")
            channel = protocol.session_channel(key)
            with self._lock:
                needs_hub_watch = channel not in connection.channels
                if needs_hub_watch:
                    epoch = connection.session_watch_epochs.get(key, 0) + 1
                    connection.session_watch_epochs[key] = epoch
                    connection.session_watch_pending.add(key)
                else:
                    epoch = connection.session_watch_epochs.get(key, 0)
        except ActionError as exc:
            release()
            inbound(protocol.error(req_id, exc.code, exc.message))
            return
        except Exception as exc:
            release()
            observe.event("remote_method_failed", method=method, error=str(exc))
            inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
            return

        def run() -> None:
            registered = False
            adopted = False
            initial: dict | None = None

            def discard_temporary_watch() -> None:
                nonlocal registered
                if not registered or adopted:
                    return
                try:
                    self.hub.unwatch_conversation(key)
                except Exception as exc:
                    observe.event("remote_method_failed", method=method, error=str(exc))
                registered = False

            try:
                if connection.closed:
                    return
                try:
                    if needs_hub_watch:
                        # The cold read needs no gate: nothing can be delivered
                        # before this channel is attached.
                        initial = self.hub.watch_conversation(
                            key, limit=limit, after_seq=after_seq, generation=generation,
                        )
                        registered = True
                    # A stream-enabled client applies this response as the
                    # baseline for the frames that follow. Hold the channel and
                    # serialise with other watch responses until the write has
                    # completed, so no newer delta can overtake the baseline.
                    gate = (
                        connection.channel_baseline(channel)
                        if connection.chat_streaming
                        else contextlib.nullcontext()
                    )
                    with gate as baseline:
                        if needs_hub_watch:
                            with self._lock:
                                if (
                                    not connection.closed
                                    and connection.session_watch_epochs.get(key, 0) == epoch
                                    and channel not in connection.channels
                                ):
                                    adopted = self._subscribe_locked(connection, channel)
                                if connection.session_watch_epochs.get(key, 0) == epoch:
                                    connection.session_watch_pending.discard(key)
                            if not adopted:
                                discard_temporary_watch()
                        with self._lock:
                            attached = channel in connection.channels and not connection.closed
                        if attached:
                            # Fresh page: closes the pre-attach gap, replays buffered
                            # deltas, and never returns a baseline older than a frame
                            # this connection has already received.
                            payload = self.hub.conversation_watch_page(
                                key, limit=limit, after_seq=after_seq, generation=generation,
                            )
                        elif initial is not None:
                            payload = initial
                        else:
                            payload = self.hub.conversation_watch_page(
                                key, limit=limit, after_seq=after_seq, generation=generation,
                            )
                        payload = _filter_stream_snapshot(connection, payload)
                        # The flush resolves held stream frames against the
                        # revisions this response actually carries, so a chunk
                        # the snapshot already reflects is dropped instead of
                        # reapplied on top of it. A failed write records no
                        # baseline, and the flush then withholds stream frames.
                        delivered = self._send_success(
                            connection, method, message, payload, inbound, started,
                        )
                        if baseline is not None and delivered:
                            baseline.snapshot(payload)
                except ActionError as exc:
                    discard_temporary_watch()
                    try:
                        inbound(protocol.error(req_id, exc.code, exc.message))
                    except Exception:
                        pass
                    return
                except Exception as exc:
                    discard_temporary_watch()
                    observe.event("remote_method_failed", method=method, error=str(exc))
                    try:
                        inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
                    except Exception:
                        pass
                    return
            finally:
                if needs_hub_watch:
                    with self._lock:
                        if connection.session_watch_epochs.get(key, 0) == epoch:
                            connection.session_watch_pending.discard(key)
                release()

        try:
            threading.Thread(target=run, daemon=True, name="remote-session-watch").start()
        except RuntimeError:
            with self._lock:
                if connection.session_watch_epochs.get(key, 0) == epoch:
                    connection.session_watch_pending.discard(key)
            release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))

    def handle(self, connection: Connection, message: dict, *, reply=None) -> None:
        method = str(message.get("m") or "")
        if (message.get("t") == "req" and connection.paired
                and method in _READONLY_METHODS and method not in _INDEX_INDEPENDENT_METHODS):
            wait_ready = getattr(self.hub, "wait_ready", None)
            if wait_ready is not None and not wait_ready(0):
                self._defer_startup_query(connection, message, wait_ready, reply=reply)
                return
        params = message.get("p")
        if (message.get("t") == "req" and isinstance(params, dict)
                and (method == protocol.M_TERMINAL_LATEST
                     or (method == protocol.M_TERMINAL_PROMPT and params.get("native") is True))):
            inbound = reply if reply is not None else connection.send
            if not self._prompt_slots.acquire(blocking=False):
                inbound(protocol.error(int(message.get("id") or 0), "unavailable", t("remote.err.prompt_unavailable")))
                return

            # Admit latest in wire order, before its worker can wait on the
            # input lock. An older native prompt phase must not replace it.
            if method == protocol.M_TERMINAL_LATEST and connection.paired and connection.access != "readonly":
                key, request = params.get("key"), params.get("navigation")
                if isinstance(key, str) and isinstance(request, str) and 1 <= len(request) <= 128:
                    connection.terminal_prompt_requests[key] = request

            def locate():
                try:
                    self._handle_request(connection, message, reply=inbound)
                finally:
                    self._prompt_slots.release()

            try:
                threading.Thread(target=locate, daemon=True, name="terminal-prompt").start()
            except RuntimeError:
                self._prompt_slots.release()
                inbound(protocol.error(int(message.get("id") or 0), "unavailable", t("remote.err.prompt_unavailable")))
            return
        if (message.get("t") == "req" and isinstance(params, dict)
                and method == protocol.M_QUOTAS_SNAPSHOT and bool(params.get("refresh"))):
            inbound = reply if reply is not None else connection.send
            req_id = int(message.get("id") or 0)
            if not self._quota_slots.acquire(blocking=False):
                inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
                return

            def run_quota_refresh():
                try:
                    self._handle_request(connection, message, reply=inbound)
                finally:
                    self._quota_slots.release()

            try:
                threading.Thread(target=run_quota_refresh, daemon=True, name="remote-quota-snapshot").start()
            except RuntimeError:
                self._quota_slots.release()
                inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.action_rate_limited")))
            return
        self._handle_request(connection, message, reply=reply)

    def _defer_startup_query(self, connection: Connection, message: dict, wait_ready, *, reply=None) -> None:
        """Bound startup waiting without blocking later frames on this channel."""
        inbound = reply if reply is not None else connection.send
        req_id = int(message.get("id") or 0)
        if not self._startup_slots.acquire(blocking=False):
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.host_starting")))
            return

        def wait_then_handle() -> None:
            try:
                ready = wait_ready(_HUB_READY_WAIT)
                if not connection.closed:
                    # Re-enter admission too (native prompt requests have their
                    # own bound, and history reads must take the per-connection
                    # and process-wide slots that the original dispatch
                    # released). A timeout never queues another wait or exposes
                    # a partial catalog, even if readiness changes just after it.
                    if ready:
                        self.dispatch(connection, message, reply=inbound)
                    else:
                        inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.host_starting")))
            finally:
                self._startup_slots.release()

        try:
            threading.Thread(target=wait_then_handle, daemon=True, name="remote-startup-rpc").start()
        except RuntimeError:
            self._startup_slots.release()
            inbound(protocol.error(req_id, protocol.E_UNAVAILABLE, t("remote.err.host_starting")))

    def _handle_request(self, connection: Connection, message: dict, *, reply=None) -> None:
        inbound = reply if reply is not None else connection.send
        if message.get("t") != "req":
            return
        req_id = int(message.get("id") or 0)
        method = str(message.get("m") or "")
        params = message.get("p") if isinstance(message.get("p"), dict) else {}
        started = time.perf_counter()
        try:
            data = self._invoke(connection, method, params)
        except ActionError as exc:
            inbound(protocol.error(req_id, exc.code, exc.message))
            return
        except NotImplementedError:
            inbound(protocol.error(req_id, protocol.E_USAGE, t("remote.err.unsupported_method", method=method)))
            return
        except Exception as exc:
            observe.event("remote_method_failed", method=method, error=str(exc))
            inbound(protocol.error(req_id, protocol.E_INTERNAL, t("remote.err.internal")))
            return
        self._send_success(connection, method, message, data, inbound, started)

    @staticmethod
    def _writer_for_response(connection: Connection, method: str, inbound):
        """大历史与终端帧走数据面；其余（含数据面自己的 hello）原路返回。

        未附着数据面时全部走 ``inbound``（旧手机即现有唯一 ``send``）。
        开在「错误平面」上的调用仍处理，只是大包优先改走数据面写出。

        ``session.watch`` is the baseline for the ephemeral stream frames that
        follow it. A stream-enabled client receives those frames on the control
        lane, so its snapshot must share that ordered lane too; a data-plane
        response can otherwise arrive after a newer delta and overwrite the
        client's draft. Clients without chat streaming never receive stream
        frames and keep the data-plane response.
        """
        if method in _DATA_PAYLOAD_METHODS and connection.data_send is not None:
            if method == protocol.M_SESSION_WATCH and connection.chat_streaming:
                return connection.send
            return connection.data_send
        return inbound

    @staticmethod
    def _requests_compression(message: dict) -> bool:
        caps = message.get("caps")
        if not isinstance(caps, dict):
            return False
        compression = caps.get("compression")
        return isinstance(compression, list) and "deflate" in compression

    def _invoke(self, connection: Connection, method: str, params: dict):
        # 每次请求都以磁盘为准：解绑立刻生效（共享 _check_access）。
        if method == protocol.M_PAIR:
            self._check_access(connection, method, params)
            return self._pair(connection, params)
        if method == protocol.M_HELLO:
            self._check_access(connection, method, params)
            return self._hello(connection, params)
        self._check_access(connection, method, params)
        handler = _HANDLERS.get(method)
        if handler is None:
            if self._plugin_rpc.handles(method):
                return self._invoke_plugin_rpc(connection, method, params)
            raise NotImplementedError(method)
        return handler(self, connection, params)

    def _invoke_plugin_rpc(self, connection: Connection, method: str, params: dict):
        readonly = connection.access == "readonly"
        data = self._plugin_rpc.call(method, params, readonly=readonly)
        sub = self._plugin_rpc.subscription_action(method, params)
        if sub is not None:
            kind, channel = sub
            if kind == "subscribe":
                self._subscribe(connection, channel)
            elif kind == "unsubscribe":
                self._unsubscribe(connection, channel)
                with self._lock:
                    still_watched = bool(self._subscribers.get(channel))
                if not still_watched:
                    self._plugin_rpc.notify_channel_empty(channel)
        return data

    # -- 具体方法 ---------------------------------------------------------

    def _pair(self, connection: Connection, params: dict):
        key = connection.device_public_key or "anon"
        pairing_mode, reason = remote_config.consume_pairing(str(params.get("code") or ""))
        if reason == "expired":
            self._note_pair_failure(key)
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.pairing_expired"))
        if reason == "wrong":
            self._note_pair_failure(key)
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.pairing_wrong"))
        access = str(params.get("access") or "").strip().lower()
        # 开发机 `pair --readonly` 写入的窗口模式优先，防止手机端自行申请 full
        if pairing_mode == "readonly":
            access = "readonly"
        elif access not in ("full", "readonly"):
            access = "full"
        device = remote_config.PairedDevice(
            id=crypto.random_id(8),
            name=remote_config.sanitize_display_name(str(params.get("name") or "iPhone")),
            public_key=connection.device_public_key,
            paired_at=time.time(),
            last_seen_at=time.time(),
            platform=remote_config.sanitize_display_name(
                str(params.get("platform") or "ios"), max_len=20, fallback="ios"
            ),
            access=access,
        )
        remote_config.add_device(self.state, device)
        self._sync_state_mtime()
        connection.paired = True
        connection.device_name = device.name
        connection.device_id = device.id
        connection.access = device.access
        observe.event("remote_paired", device=device.name, access=device.access)
        return {
            "device_id": device.id,
            "host_name": self.state.host_name,
            "access": device.access,
        }

    @staticmethod
    def _note_pair_failure(key: str) -> None:
        """只对失败的配对尝试计数；成功配对不占配额。"""
        if not ratelimit.PAIR_ATTEMPTS.allow_request(key) or not ratelimit.PAIR_ATTEMPTS_HOURLY.allow_request(
            key
        ):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.pairing_rate_limited"))

    def _remote_plugin_capabilities(self) -> dict:
        try:
            from corral import plugins

            return plugins.remote_capabilities()
        except Exception:  # noqa: BLE001 - capability probe must never break hello
            return {}

    def _hello(self, connection: Connection, params: dict):
        connection.device_name = remote_config.sanitize_display_name(
            str(params.get("name") or ""), fallback=connection.device_name or ""
        )
        self.refresh_state()
        # 未配对也返回中继/局域网开关，便于旧配对手机补上中继地址、不必重新扫码。
        # local_hints 同理：手机配对后 IP 变化也能自愈。旧客户端忽略未知字段。
        from corral.remote.lan import effective_local_port, local_hints

        payload = {
            "protocol": protocol_version(),
            "corral_version": __version__,
            "host_id": self.state.host_id,
            "host_name": self.state.host_name,
            "host_run_id": self.host_run_id,
            "paired": connection.paired,
            "pairing_open": self.pairing_open(),
            "access": connection.access if connection.paired else "",
            "runtimes": self.hub.runtimes() if connection.paired else [],
            "relay_url": self.state.relay_url if self.state.relay_enabled else "",
            "relay_enabled": self.state.relay_enabled,
            "local_enabled": self.state.local_enabled,
            "local_hints": (
                local_hints(effective_local_port(self.state))
                if self.state.local_enabled
                else []
            ),
            "capabilities": {
                "compression": ["deflate"],
                "message_page_limit": MESSAGE_PAGE_LIMIT,
                "message_page_limit_max": MESSAGE_PAGE_LIMIT_MAX,
                "planes": list(protocol.CAPABILITY_PLANES),
                protocol.CAPABILITY_COMMAND_RECEIPTS: True,
                protocol.CAPABILITY_TOOL_DETAIL: True,
                protocol.CAPABILITY_COMPLETION_NOTIFY: True,
                protocol.CAPABILITY_TRANSIENT_NOTIFY: True,
                protocol.CAPABILITY_MEDIA_IMAGE: True,
                protocol.CAPABILITY_MEDIA_FILE: True,
                protocol.CAPABILITY_INPUT_FILE: True,
                protocol.CAPABILITY_SESSION_RESTART: True,
                protocol.CAPABILITY_SESSION_INTERRUPT: True,
                protocol.CAPABILITY_SESSION_CREATE_RECEIPTS: True,
                protocol.CAPABILITY_DESKTOP_LAYOUT: True,
                protocol.CAPABILITY_TERMINAL_STREAM: True,
                protocol.CAPABILITY_TERMINAL_PROMPT: True,
                protocol.CAPABILITY_TERMINAL_PROMPT_DIRECT: True,
                protocol.CAPABILITY_TERMINAL_LATEST: True,
                protocol.CAPABILITY_USER_PROMPTS: True,
                protocol.CAPABILITY_PROJECT_SHELL: True,
                protocol.CAPABILITY_SESSION_EXPORT: True,
                protocol.CAPABILITY_CHAT_STREAMING: True,
                protocol.CAPABILITY_QUOTAS: self._subswap_plugin_enabled(),
                protocol.CAPABILITY_PLUGIN_MANAGEMENT: True,
                protocol.CAPABILITY_COMPOSER_COMPLETIONS: True,
                protocol.CAPABILITY_SESSION_MODEL_SWITCH: True,
                "plugins": self._remote_plugin_capabilities(),
            },
        }
        # 数据面 hello 只做附着确认，不再签发新令牌。
        if str(params.get("plane") or "") == protocol.PLANE_DATA:
            return payload
        self._remember_theme(connection, params)
        # 旧客户端不带该字段，不发 token，行为与今天完全一致。
        if params.get("want_data_plane") is True:
            payload["data_bind"] = self._issue_data_bind(connection)
        # 回执能力：主机已在 capabilities 声明；客户端显式 opt-in 后本连接启用。
        if params.get("want_command_receipts") is True:
            connection.command_receipts = True
        if params.get("want_chat_streaming") is True:
            connection.chat_streaming = True
        return payload

    def _sessions_list_payload(self, params: dict) -> dict:
        query = str(params.get("q") or "")
        limit = _int_param(params, "limit", 0)
        since_version = str(params.get("since_version") or "")
        snapshot = getattr(self.hub, "list_snapshot", None)
        if callable(snapshot):
            retained = {"retained_keys": params["retained_keys"]} if "retained_keys" in params else {}
            return snapshot(query=query, limit=limit, since_version=since_version, **retained)
        return {
            "sessions": self.hub.list_sessions(query=query, limit=limit),
        }

    def _sessions_list(self, connection: Connection, params: dict):
        return self._sessions_list_payload(params)

    def _sessions_watch(self, connection: Connection, params: dict):
        if self._subscribe(connection, protocol.CH_SESSIONS):
            self.hub.watch_sessions()
        return self._sessions_list_payload(params)

    def _sessions_unwatch(self, connection: Connection, params: dict):
        if self._unsubscribe(connection, protocol.CH_SESSIONS):
            self.hub.unwatch_sessions()
        return {"ok": True}

    # -- 桌面布局（Mac 客户端与 TUI 共用分屏组）---------------------------------

    def _layout_watch(self, connection: Connection, params: dict):
        if self._subscribe(connection, protocol.CH_LAYOUT):
            self.hub.watch_layout()
        return self.hub.layout_snapshot()

    def _layout_unwatch(self, connection: Connection, params: dict):
        if self._unsubscribe(connection, protocol.CH_LAYOUT):
            self.hub.unwatch_layout()
        return {"ok": True}

    def _layout_set_group(self, connection: Connection, params: dict):
        keys = params.get("keys")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ActionError(protocol.E_USAGE, t("remote.err.layout_group_size"))
        focus = params.get("focus")
        return self.hub.layout_set_group(
            str(params.get("project") or ""), keys, focus if isinstance(focus, str) else None
        )

    def _layout_remove(self, connection: Connection, params: dict):
        return self.hub.layout_remove_session(_key(params))

    def _layout_focus(self, connection: Connection, params: dict):
        return self.hub.layout_set_focus(str(params.get("project") or ""), _key(params))

    def _layout_pin(self, connection: Connection, params: dict):
        return self.hub.layout_toggle_pin(_key(params))

    def _layout_pin_group(self, connection: Connection, params: dict):
        return self.hub.layout_toggle_group_pin(str(params.get("group_id") or ""))

    def _layout_collapse(self, connection: Connection, params: dict):
        return self.hub.layout_set_collapsed(
            str(params.get("group_id") or ""), bool(params.get("collapsed"))
        )

    def _session_get(self, connection: Connection, params: dict):
        return self.hub.session_detail(_key(params))

    def _session_messages(self, connection: Connection, params: dict):
        before_raw = params.get("before_seq")
        before_seq = (
            None
            if before_raw is None or before_raw == ""
            else _int_param(params, "before_seq", 0)
        )
        return self.hub.message_page(
            _key(params),
            limit=_int_param(
                params,
                "limit",
                MESSAGE_PAGE_LIMIT,
                max_value=MESSAGE_PAGE_LIMIT_MAX,
            ),
            before_seq=before_seq,
        )

    def _session_prompts(self, connection: Connection, params: dict):
        return {"prompts": self.hub.prompts(_key(params))}

    def _session_user_prompts(self, connection: Connection, params: dict):
        return self.hub.user_prompts(_key(params))

    def _session_skills(self, connection: Connection, params: dict):
        return self.hub.session_skills(
            _key(params),
            query=str(params.get("q") or ""),
            limit=_int_param(params, "limit", 50, max_value=200),
        )

    def _session_files(self, connection: Connection, params: dict):
        return self.hub.session_files(
            _key(params),
            query=str(params.get("q") or ""),
            limit=_int_param(params, "limit", 20, max_value=100),
        )

    def _session_models(self, connection: Connection, params: dict):
        return self.hub.session_models(_key(params))

    def _session_set_model(self, connection: Connection, params: dict):
        model_raw = params.get("model")
        effort_raw = params.get("effort")
        model = None if model_raw is None else str(model_raw)
        effort = None if effort_raw is None else str(effort_raw)
        osc_report = self._connection_osc_report(connection)
        return self.hub.set_session_model(
            _key(params),
            model=model,
            effort=effort,
            **_optional_osc_kwargs(self.hub.set_session_model, osc_report),
        )

    def _session_tool_detail(self, connection: Connection, params: dict):
        tool_raw = params.get("tool_id")
        tool_id = None if tool_raw is None or tool_raw == "" else str(tool_raw)
        return self.hub.tool_detail(
            _key(params),
            seq=_int_param(params, "seq", 0),
            tool_id=tool_id,
            offset=_int_param(params, "offset", 0),
            limit=_int_param(params, "limit", 32, max_value=32),
        )

    def _media_image(self, connection: Connection, params: dict):
        return self.hub.image_preview(
            _key(params),
            seq=_int_param(params, "seq", 0, max_value=10_000_000),
            ref=str(params.get("ref") or ""),
            max_px=_int_param(params, "max_px", 0),
            quality=_int_param(params, "quality", 0, max_value=100),
        )

    def _media_file(self, connection: Connection, params: dict):
        via = params.get("via")
        if via is not None and (not isinstance(via, list) or not all(isinstance(item, str) for item in via)):
            raise ActionError(protocol.E_USAGE, t("remote.err.file_not_found"))
        return self.hub.file_slice(
            _key(params),
            seq=_int_param(params, "seq", 0, max_value=10_000_000),
            ref=str(params.get("ref") or ""),
            via=via,
            offset=_int_param(params, "offset", 0, max_value=100_000_000),
            max_bytes=_optional_int_param(params, "max_bytes", max_value=10_000_000),
        )

    def _session_watch(self, connection: Connection, params: dict):
        key = _key(params)
        channel = protocol.session_channel(key)
        limit = _int_param(
            params,
            "limit",
            MESSAGE_PAGE_LIMIT,
            max_value=MESSAGE_PAGE_LIMIT_MAX,
        )
        after_seq = _optional_int_param(params, "after_seq")
        generation = _optional_int_param(params, "generation")
        if self._subscribe(connection, channel):
            payload = self.hub.watch_conversation(
                key,
                limit=limit,
                after_seq=after_seq,
                generation=generation,
            )
        else:
            payload = self.hub.conversation_page(key, limit=limit)
        return _filter_stream_snapshot(connection, payload)

    def _session_unwatch(self, connection: Connection, params: dict):
        key = _key(params)
        with self._lock:
            connection.session_watch_epochs[key] = connection.session_watch_epochs.get(key, 0) + 1
            connection.session_watch_pending.discard(key)
        if self._unsubscribe(connection, protocol.session_channel(key)):
            self.hub.unwatch_conversation(key)
        return {"ok": True}

    def _screen_watch(self, connection: Connection, params: dict):
        key = _key(params)
        channel = protocol.screen_channel(key)
        if self._subscribe(connection, channel):
            frame = self.hub.watch_screen(key)
        else:
            frame = self.hub.resync_screen(key)
        return {"frame": frame}

    def _screen_unwatch(self, connection: Connection, params: dict):
        key = _key(params)
        if self._unsubscribe(connection, protocol.screen_channel(key)):
            self.hub.unwatch_screen(key)
        return {"ok": True}

    def _screen_scroll(self, connection: Connection, params: dict):
        return {"frame": self.hub.scroll_screen(_key(params), _int_param(params, "offset", 0))}

    def _terminal_attach(self, connection: Connection, params: dict):
        key = _key(params)
        viewer = _terminal_viewer(connection)
        cols, rows = _terminal_grid(params)
        explicit_theme = _terminal_theme(params) if connection.access != "readonly" else None
        theme = self._remember_theme(connection, params)
        vote = connection.access != "readonly"
        active = _terminal_active(params)
        # Readonly watches only: never natively resume a stopped session.
        allow_resume = connection.access != "readonly"
        if not self._subscribe(connection, protocol.terminal_channel(key)):
            # Already attached on this connection: a size update plus a fresh snapshot.
            # A stopped session must resume here too, otherwise Retry (which reuses
            # this branch) waits for a snapshot that can never arrive (host_timeout).
            if allow_resume:
                ensure = getattr(self.hub, "ensure_terminal_hosted", None)
                if callable(ensure):
                    try:
                        ensure(key, **_optional_osc_kwargs(ensure, theme))
                    except Exception:
                        pass
            size = self.hub.terminal_resize(key, viewer, cols, rows, vote=vote, active=active)
            self.hub.terminal_resync(key)
        else:
            try:
                size = self.hub.terminal_attach(
                    key, viewer, cols, rows, vote=vote, active=active,
                    **_optional_osc_kwargs(self.hub.terminal_attach, theme),
                )
            except Exception:
                self._unsubscribe(connection, protocol.terminal_channel(key))
                raise
        if explicit_theme:
            self.hub.terminal_theme(key, explicit_theme)
        return size

    def _terminal_resize(self, connection: Connection, params: dict):
        cols, rows = _terminal_grid(params)
        return self.hub.terminal_resize(
            _key(params), _terminal_viewer(connection), cols, rows,
            vote=connection.access != "readonly", active=_terminal_active(params),
        )

    def _terminal_resync(self, connection: Connection, params: dict):
        history = _int_param(params, "history", 1500, max_value=10_000)
        if "history" in params:
            self.hub.terminal_resync(_key(params), history_lines=history)
        else:
            self.hub.terminal_resync(_key(params))
        return {"ok": True}

    def _terminal_input(self, connection: Connection, params: dict):
        if not ratelimit.TERMINAL_TYPING.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        import base64
        import binascii

        try:
            data = base64.b64decode(str(params.get("data") or ""), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_content")) from exc
        if len(data) > _TERMINAL_INPUT_MAX:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_content"))
        key = _key(params)
        if data and params.get("passive") is not True:
            connection.terminal_prompt_requests.pop(key, None)
        self.hub.terminal_input(key, data, _terminal_viewer(connection),
                                passive=params.get("passive") is True)
        return {"ok": True}

    def _terminal_theme(self, connection: Connection, params: dict):
        theme = _terminal_theme(params)
        if not theme:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_content"))
        self._remember_theme(connection, params)
        self.hub.terminal_theme(_key(params), theme)
        return {"ok": True}

    def _terminal_detach(self, connection: Connection, params: dict):
        key = _key(params)
        connection.terminal_prompt_requests.pop(key, None)
        if self._unsubscribe(connection, protocol.terminal_channel(key)):
            self.hub.terminal_detach(key, _terminal_viewer(connection))
        return {"ok": True}

    def _terminal_prompt(self, connection: Connection, params: dict):
        native = params.get("native", False)
        if not isinstance(native, bool):
            raise ActionError(protocol.E_USAGE, t("remote.err.prompt_unavailable"))
        if native and connection.access == "readonly":
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.readonly"))
        key = _key(params)
        request = params.get("navigation")
        if request is not None and (not isinstance(request, str) or not 1 <= len(request) <= 128):
            raise ActionError(protocol.E_USAGE, t("remote.err.prompt_unavailable"))
        if request is not None:
            if native and connection.terminal_prompt_requests.get(key) != request:
                raise ActionError("stale", t("remote.err.prompt_stale"))
            connection.terminal_prompt_requests[key] = request
        def current():
            return not connection.closed and connection.terminal_prompt_requests.get(key) == request
        return self.hub.terminal_prompt(
            key, _int_param(params, "seq", 0, max_value=1_000_000_000),
            _int_param(params, "generation", 0, max_value=1_000_000_000_000_000_000),
            native=native,
            **({"is_current": current} if request is not None else {}),
        )

    def _terminal_latest(self, connection: Connection, params: dict):
        if connection.access == "readonly":
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.readonly"))
        key, request = _key(params), params.get("navigation")
        if not isinstance(request, str) or not 1 <= len(request) <= 128:
            raise ActionError(protocol.E_USAGE, t("remote.err.prompt_unavailable"))
        def current():
            return not connection.closed and connection.terminal_prompt_requests.get(key) == request
        if not current():
            raise ActionError("stale", t("remote.err.prompt_stale"))
        return self.hub.terminal_latest(key, is_current=current)

    def _terminal_peek(self, connection: Connection, params: dict):
        return self.hub.terminal_peek(_key(params))

    # -- project shells ---------------------------------------------------

    def _shell_list(self, connection: Connection, params: dict):
        return {"shells": shell_terminal.list_shells()}

    def _shell_open(self, connection: Connection, params: dict):
        if not ratelimit.INPUT_ACTIONS.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        cols = _int_param(params, "cols", 100, max_value=1000) or 100
        rows = _int_param(params, "rows", 30, max_value=500) or 30
        theme = self._remember_theme(connection, params)
        try:
            shell = shell_terminal.open_shell(
                str(params.get("cwd") or ""), cols, rows,
                **_optional_osc_kwargs(shell_terminal.open_shell, theme),
            )
        except shell_terminal.ShellError as exc:
            code, message = {
                "folder_missing": (protocol.E_NOT_FOUND, t("remote.err.shell_folder_missing")),
                "limit": (protocol.E_UNAVAILABLE, t("remote.err.shell_limit")),
            }.get(exc.code, (protocol.E_UNAVAILABLE, t("remote.err.shell_start_failed", detail=exc.detail)))
            raise ActionError(code, message) from exc
        observe.event("remote_shell_open", key=shell["key"])
        return {"shell": shell}

    def _shell_close(self, connection: Connection, params: dict):
        key = _key(params)
        if not shell_terminal.name_for_key(key):
            raise ActionError(protocol.E_USAGE, t("remote.err.missing_session_key"))
        shell_terminal.close_shell(key)
        return {"ok": True}

    def _input_text(self, connection: Connection, params: dict):
        submit = bool(params.get("submit", True))
        limiter = ratelimit.INPUT_ACTIONS if submit else ratelimit.TERMINAL_TYPING
        if not limiter.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        text = str(params.get("text") or "")
        if not text and not submit:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_content"))
        key = _key(params)
        terminal_used = getattr(self.hub, "terminal_used", None)
        if callable(terminal_used):
            # A paste from this connection's terminal view is use of that view.
            terminal_used(key, _terminal_viewer(connection))
        if not connection.command_receipts:
            self.hub.send_text(key, text, submit)
            return {"ok": True}
        digest = digest_for_text(key=key, text=text, submit=submit)
        prepare = getattr(self.hub, "prepare_text_delivery", None)
        # Option B (2026-10-15): submitted text keeps the async worker with the
        # startup/dead-binding preflight, but delivery no longer waits for the
        # native history record — injection into a live pane is the proof.
        needs_preflight = bool(text.strip() and submit and callable(prepare))
        return self._run_receipted_input(
            connection,
            params,
            method=protocol.M_INPUT_TEXT,
            target_key=key,
            digest=digest,
            side_effect=lambda: self.hub.send_text(key, text, submit),
            prepare=(lambda deadline: prepare(key, deadline)) if needs_preflight else None,
        )

    def _input_keys(self, connection: Connection, params: dict):
        if not ratelimit.TERMINAL_TYPING.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        keys = params.get("keys")
        if not isinstance(keys, list):
            raise ActionError(protocol.E_USAGE, t("remote.err.no_keys"))
        cleaned = []
        for raw in keys:
            key = str(raw).strip()
            if not key:
                continue
            if not _TMUX_KEY_RE.match(key):
                raise ActionError(
                    protocol.E_USAGE,
                    t("remote.err.unsupported_key").format(key=key[:32]),
                )
            cleaned.append(key)
        if not cleaned:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_keys"))
        session_key = _key(params)
        if not connection.command_receipts:
            self.hub.send_keys(session_key, cleaned)
            return {"ok": True}
        digest = digest_for_keys(key=session_key, keys=cleaned)
        return self._run_receipted_input(
            connection,
            params,
            method=protocol.M_INPUT_KEYS,
            target_key=session_key,
            digest=digest,
            side_effect=lambda: self.hub.send_keys(session_key, cleaned),
        )

    def _input_question(self, connection: Connection, params: dict):
        if not ratelimit.INPUT_ACTIONS.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        return self.hub.answer_question(
            _key(params),
            str(params.get("request_id") or ""),
            params.get("answers"),
        )

    def _finish_receipted_paste(
        self,
        connection: Connection,
        params: dict,
        *,
        method: str,
        target_key: str,
        digest: str,
        send_fn,
    ):
        if not connection.command_receipts:
            return {"path": send_fn()}
        path_box: dict[str, str] = {}

        def _send() -> None:
            path_box["path"] = send_fn()

        receipt = self._run_receipted_input(
            connection,
            params,
            method=method,
            target_key=target_key,
            digest=digest,
            side_effect=_send,
        )
        if "path" in path_box:
            receipt = {**receipt, "path": path_box["path"]}
        return receipt

    def _input_image(self, connection: Connection, params: dict):
        if not ratelimit.INPUT_ACTIONS.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        import base64
        import binascii

        encoded = str(params.get("data") or "").strip()
        if not encoded:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_image"))
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ActionError(protocol.E_USAGE, t("remote.err.image_incomplete")) from exc
        if not raw:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_image"))
        session_key = _key(params)
        return self._finish_receipted_paste(
            connection,
            params,
            method=protocol.M_INPUT_IMAGE,
            target_key=session_key,
            digest=digest_for_image(key=session_key, image_bytes=raw),
            send_fn=lambda: self.hub.send_image(session_key, raw),
        )

    def _input_file(self, connection: Connection, params: dict):
        import base64
        import binascii

        session_key = _key(params)
        filename = str(params.get("filename") or "").strip() or "attachment"
        encoded = str(params.get("data") or "").strip()
        if not encoded:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_file"))
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ActionError(protocol.E_USAGE, t("remote.err.file_incomplete")) from exc
        if not chunk:
            raise ActionError(protocol.E_USAGE, t("remote.err.no_file"))

        max_bytes = 20 * 1024 * 1024
        try:
            chunk_count = int(params.get("chunk_count") or 1)
            chunk_index = int(params.get("chunk_index") or 0)
        except (TypeError, ValueError) as exc:
            raise ActionError(protocol.E_USAGE, t("remote.err.file_incomplete")) from exc
        if chunk_count < 1 or chunk_count > 32 or chunk_index < 0 or chunk_index >= chunk_count:
            raise ActionError(protocol.E_USAGE, t("remote.err.file_incomplete"))

        if chunk_count == 1:
            raw = chunk
            effective_name = filename
        else:
            upload_id = str(params.get("upload_id") or "").strip()
            if not upload_id:
                raise ActionError(protocol.E_USAGE, t("remote.err.file_incomplete"))
            now = time.monotonic()
            conn_id = id(connection)
            slot = (conn_id, upload_id)
            with self._file_uploads_lock:
                expired = [
                    k for k, entry in self._file_uploads.items()
                    if now - float(entry["updated_at"]) > 300.0
                ]
                for k in expired:
                    self._file_uploads.pop(k, None)
                entry = self._file_uploads.get(slot)
                if entry is None:
                    active_for_conn = sum(1 for k in self._file_uploads if k[0] == conn_id)
                    if active_for_conn >= 8:
                        raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
                    entry = {
                        "key": session_key,
                        "filename": filename,
                        "chunk_count": chunk_count,
                        "chunks": {},
                        "total_bytes": 0,
                        "updated_at": now,
                    }
                    self._file_uploads[slot] = entry
                elif entry["chunk_count"] != chunk_count or entry["key"] != session_key:
                    self._file_uploads.pop(slot, None)
                    raise ActionError(protocol.E_USAGE, t("remote.err.file_incomplete"))

                chunks: dict[int, bytes] = entry["chunks"]
                prev = chunks.get(chunk_index)
                new_total = int(entry["total_bytes"]) - (len(prev) if prev is not None else 0) + len(chunk)
                if new_total > max_bytes:
                    self._file_uploads.pop(slot, None)
                    raise ActionError(protocol.E_USAGE, t("remote.err.file_paste_too_large"))
                chunks[chunk_index] = chunk
                entry["total_bytes"] = new_total
                entry["updated_at"] = now
                if len(chunks) < chunk_count:
                    return {"status": "partial", "received": len(chunks), "chunk_count": chunk_count}
                raw = b"".join(chunks[i] for i in range(chunk_count))
                effective_name = str(entry["filename"])
                self._file_uploads.pop(slot, None)

        if len(raw) > max_bytes:
            raise ActionError(protocol.E_USAGE, t("remote.err.file_paste_too_large"))
        if not ratelimit.INPUT_ACTIONS.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.send_rate_limited"))
        return self._finish_receipted_paste(
            connection,
            params,
            method=protocol.M_INPUT_FILE,
            target_key=session_key,
            digest=digest_for_file(key=session_key, filename=effective_name, file_bytes=raw),
            send_fn=lambda: self.hub.send_file(session_key, effective_name, raw),
        )

    def _command_status(self, connection: Connection, params: dict):
        command_id = str(params.get("command_id") or "").strip()
        if not command_id:
            raise ActionError(protocol.E_USAGE, t("remote.err.missing_command_id"))
        return self.receipts.status(connection.device_public_key, command_id)

    def _run_receipted_input(
        self,
        connection: Connection,
        params: dict,
        *,
        method: str,
        target_key: str,
        digest: str,
        side_effect,
        prepare=None,
        confirm=None,
    ) -> dict:
        command_id = str(params.get("command_id") or "").strip()
        if not command_id:
            raise ActionError(protocol.E_USAGE, t("remote.err.missing_command_id"))
        client_digest = str(params.get("payload_digest") or "").strip()
        if client_digest and client_digest.lower() != digest.lower():
            raise ActionError(protocol.E_USAGE, t("remote.err.digest_mismatch"))
        lease_sec = DEFAULT_LEASE_SEC
        if "lease_sec" in params:
            lease_sec = _int_param(params, "lease_sec", DEFAULT_LEASE_SEC, max_value=MAX_LEASE_SEC)
            if lease_sec < 1:
                lease_sec = 1
        # Receipts record the canonical target: the phone may still hold a
        # retired placeholder key while the host dispatches to the formal one.
        # Retries must never retarget a different session.
        resolve = getattr(self.hub, "resolve_session_key", None)
        canonical_key = resolve(target_key) if callable(resolve) else target_key
        try:
            receipt, is_new = self.receipts.begin(
                device_key=connection.device_public_key,
                command_id=command_id,
                payload_digest=digest,
                target_key=canonical_key,
                method=method,
                lease_sec=float(lease_sec),
            )
        except ValueError as exc:
            raise ActionError(protocol.E_USAGE, str(exc)) from exc
        if not is_new:
            return receipt.to_wire()
        if prepare is not None:
            binding = getattr(self.hub, "delivery_binding", None)
            try:
                active_target = binding(canonical_key) if callable(binding) else canonical_key
            except ActionError as exc:
                return self.receipts.mark_rejected(
                    receipt, reason=exc.code, retryable=False, detail=_receipt_detail(exc.message),
                ).to_wire()
            # Bound worker threads globally; one target's inputs wait in turn below.
            if not self._input_slots.acquire(False):
                return self.receipts.mark_rejected(
                    receipt, reason="capacity", retryable=True,
                    detail=t("remote.err.delivery_capacity"),
                ).to_wire()

            def release_slot(holds_target: bool) -> None:
                with self._input_target_free:
                    if holds_target:
                        self._input_targets.discard(active_target)
                        self._input_target_free.notify_all()
                    self._input_slots.release()

            def claim_target() -> bool:
                # Another device's input may still be confirming on this target:
                # wait within this command's own lease instead of refusing it.
                with self._input_target_free:
                    while active_target in self._input_targets:
                        remaining = receipt.lease_expires_mono - time.monotonic()
                        if remaining <= 0:
                            return False
                        self._input_target_free.wait(min(remaining, 1.0))
                    self._input_targets.add(active_target)
                    return True

            def execute() -> None:
                holds_target = False
                try:
                    holds_target = claim_target()
                    if not holds_target:
                        raise ActionError("unavailable", t("remote.err.delivery_not_started"))
                    baseline = prepare(receipt.lease_expires_mono)
                    state = self.refresh_state()
                    if not any(
                        d.public_key == connection.device_public_key and d.access == "full"
                        for d in state.devices
                    ):
                        raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.device_revoked"))
                    # Option B (2026-10-15): delivery is proven injection into a
                    # live pane. The native history record follows as eventual
                    # consistency (busy agents persist it when their run ends),
                    # so the receipt no longer blocks on it. A passed legacy
                    # ``confirm`` is intentionally ignored here; only the
                    # post-injection liveness gate can still turn success into
                    # ``unknown`` (proven-dead pane right after injection).
                    verify = getattr(self.hub, "verify_text_injected", None)

                    def _post_inject() -> None:
                        if callable(verify):
                            verify(canonical_key, baseline)

                    self._dispatch_receipted_input(
                        connection, receipt, method, target_key, side_effect,
                        confirm=_post_inject,
                    )
                except ActionError as exc:
                    self.receipts.mark_rejected(
                        receipt, reason=exc.code, retryable=True, detail=_receipt_detail(exc.message),
                    )
                except Exception:
                    if receipt.status == STATUS_DISPATCHING:
                        self.receipts.mark_unknown(
                            receipt, reason="ambiguous", detail=t("remote.err.native_unconfirmed"),
                        )
                    else:
                        self.receipts.mark_rejected(
                            receipt, reason="preflight_failed", retryable=True,
                            detail=t("remote.err.delivery_not_started"),
                        )
                finally:
                    release_slot(holds_target)

            pending_wire = receipt.to_wire()
            try:
                threading.Thread(target=execute, name="corral-input-confirmation", daemon=True).start()
            except RuntimeError:
                release_slot(False)
                return self.receipts.mark_rejected(
                    receipt, reason="worker_unavailable", retryable=True,
                    detail=t("remote.err.delivery_not_started"),
                ).to_wire()
            return pending_wire
        return self._dispatch_receipted_input(connection, receipt, method, target_key, side_effect)

    def _dispatch_receipted_input(
        self, connection, receipt, method, target_key, side_effect, *, confirm=None,
    ) -> dict:
        receipt = self.receipts.mark_dispatching(receipt)
        if receipt.status != STATUS_DISPATCHING:
            if receipt.reason == "lease_expired":
                receipt = self.receipts.mark_rejected(
                    receipt, reason="lease_expired", retryable=False,
                    detail=t("remote.err.delivery_not_started"),
                )
            return receipt.to_wire()
        started_mono = time.perf_counter()
        try:
            side_effect()
            if confirm is not None:
                confirm()
        except PartialInjectionError as exc:
            # Paste may have landed; Enter (or a later step) did not — do not claim delivered.
            receipt = self.receipts.mark_unknown(
                receipt, reason="partial_injection", detail=_receipt_detail(exc.message)
            )
            _observe_receipt_outcome(
                connection, receipt, method, target_key,
                duration_ms=_receipt_ms(started_mono),
                detail=_receipt_detail(exc.message),
            )
            return receipt.to_wire()
        except ActionError as exc:
            receipt = self.receipts.mark_rejected(
                receipt,
                reason=exc.code or "action_error",
                retryable=exc.code in (protocol.E_UNAVAILABLE, protocol.E_RATE_LIMITED),
                detail=_receipt_detail(exc.message),
            )
            _observe_receipt_outcome(
                connection, receipt, method, target_key,
                duration_ms=_receipt_ms(started_mono),
                detail=_receipt_detail(exc.message),
            )
            return receipt.to_wire()
        except Exception as exc:
            receipt = self.receipts.mark_unknown(
                receipt, reason="ambiguous", detail=_receipt_detail(t("remote.err.internal"))
            )
            _observe_receipt_outcome(
                connection, receipt, method, target_key,
                duration_ms=_receipt_ms(started_mono),
                detail=_receipt_detail(str(exc)),
            )
            return receipt.to_wire()
        # Only mark delivered when the adapter completed with proven success.
        receipt = self.receipts.mark_delivered(receipt)
        _observe_receipt_outcome(
            connection, receipt, method, target_key,
            duration_ms=_receipt_ms(started_mono), detail="",
        )
        return receipt.to_wire()

    def _screen_resize(self, connection: Connection, params: dict):
        # 手机与桌面共享同一保活窗格：即使误发也不改桌面窗口尺寸。
        raise ActionError(protocol.E_USAGE, t("remote.err.resize_forbidden"))

    def _session_mark_read(self, connection: Connection, params: dict):
        return {"attention": self.hub.mark_read(_key(params))}

    def _session_pin(self, connection: Connection, params: dict):
        return {"pinned": self.hub.toggle_pin(_key(params))}

    def _session_stop(self, connection: Connection, params: dict):
        self.hub.stop_session(_key(params))
        return {"ok": True}

    def _session_delete(self, connection: Connection, params: dict):
        self.hub.delete_session(_key(params))
        return {"ok": True}

    def _session_new(self, connection: Connection, params: dict):
        self.refresh_state()
        runtime = str(params.get("runtime") or "").strip()
        if not runtime:
            raise ActionError(protocol.E_USAGE, t("remote.err.pick_assistant"))
        cwd = params.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise ActionError(protocol.E_USAGE, t("remote.err.bad_project_path"))
        theme = self._remember_theme(connection, params)
        command_id = str(params.get("command_id") or "").strip()
        if not command_id:
            if not ratelimit.SESSION_CREATE.allow_request(connection.device_public_key):
                raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.new_session_rate_limited"))
            return {
                "session": self.hub.new_session(
                    runtime, cwd, whitelist=self.state.cwd_whitelist,
                    **_optional_osc_kwargs(self.hub.new_session, theme),
                )
            }
        receipt, is_new = self.receipts.begin(
            device_key=connection.device_public_key, command_id=command_id,
            payload_digest=digest_for_creation(runtime=runtime, cwd=cwd),
            target_key="", method=protocol.M_SESSION_NEW,
        )
        if is_new:
            if not ratelimit.SESSION_CREATE.allow_request(connection.device_public_key):
                receipt = self.receipts.mark_rejected(
                    receipt, reason="rate_limited", retryable=True,
                    detail=t("remote.err.new_session_rate_limited"),
                )
            else:
                receipt = self.receipts.mark_dispatching(receipt)
                if receipt.status == STATUS_DISPATCHING:
                    try:
                        session = self.hub.new_session(
                            runtime, cwd, whitelist=self.state.cwd_whitelist,
                            **_optional_osc_kwargs(self.hub.new_session, theme),
                        )
                        receipt = self.receipts.mark_delivered(receipt, result={"session": session})
                    except ActionError as exc:
                        receipt = self.receipts.mark_rejected(
                            receipt, reason=exc.code, retryable=True, detail=_receipt_detail(exc.message),
                        )
                    except Exception:
                        receipt = self.receipts.mark_unknown(
                            receipt, reason="creation_unconfirmed", detail=t("remote.err.creation_unknown"),
                        )
        return {**receipt.to_wire(), **(receipt.result or {})}

    def _session_resume(self, connection: Connection, params: dict):
        if not ratelimit.SESSION_CREATE.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.action_rate_limited"))
        theme = self._remember_theme(connection, params)
        return {
            "session": self.hub.resume_session(
                _key(params), **_optional_osc_kwargs(self.hub.resume_session, theme),
            )
        }

    def _session_restart(self, connection: Connection, params: dict):
        if not ratelimit.SESSION_CREATE.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.action_rate_limited"))
        theme = self._remember_theme(connection, params)
        return {
            "session": self.hub.restart_session(
                _key(params), **_optional_osc_kwargs(self.hub.restart_session, theme),
            )
        }

    def _session_interrupt(self, connection: Connection, params: dict):
        if not ratelimit.INPUT_ACTIONS.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.action_rate_limited"))
        self.hub.interrupt_session(_key(params))
        return {"ok": True}

    def _session_handoff(self, connection: Connection, params: dict):
        if not ratelimit.SESSION_CREATE.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.action_rate_limited"))
        theme = self._remember_theme(connection, params)
        return {
            "session": self.hub.handoff_session(
                _key(params), str(params.get("runtime") or ""),
                **_optional_osc_kwargs(self.hub.handoff_session, theme),
            )
        }

    def _session_copy(self, connection: Connection, params: dict):
        if not ratelimit.SESSION_CREATE.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.action_rate_limited"))
        theme = self._remember_theme(connection, params)
        return {
            "session": self.hub.copy_session(
                _key(params), **_optional_osc_kwargs(self.hub.copy_session, theme),
            )
        }

    def _session_export(self, connection: Connection, params: dict):
        export_format = params.get("format")
        if export_format not in (None, "path"):
            raise ActionError(protocol.E_USAGE, "Unsupported session export format.")
        return self.hub.export_session(_key(params), include_legacy_json=export_format is None)

    def _projects_list(self, connection: Connection, params: dict):
        return {"projects": self.hub.projects()}

    def stop(self) -> None:
        """Stop auxiliary hubs owned by RemoteService."""
        self.quotas.stop()
        self.plugins_hub.stop()
        self._plugin_rpc.stop()

    def _runtimes_list(self, connection: Connection, params: dict):
        return {"runtimes": self.hub.runtimes()}

    def _subswap_plugin_enabled(self) -> bool:
        if self._explicit_quotas:
            return True
        return "subswap" in self._remote_plugin_capabilities()

    def _quotas_snapshot(self, connection: Connection, params: dict):
        if not self._subswap_plugin_enabled():
            return {
                "available": False,
                "reason": "plugin_disabled",
                "error": "Subswap plugin is not enabled on this host.",
                "fetched_at": time.time(),
            }
        if params.get("refresh"):
            return self.quotas.snapshot(refresh=True)
        # The fast path starts dependency repair in the background when needed.
        return self.quotas.fast_snapshot()

    def _quotas_watch(self, connection: Connection, params: dict):
        if not self._subswap_plugin_enabled():
            return {
                "available": False,
                "reason": "plugin_disabled",
                "error": "Subswap plugin is not enabled on this host.",
                "fetched_at": time.time(),
            }
        with self._lock:
            if connection.closed:
                return {
                    "available": False,
                    "reason": "error",
                    "error": "Connection closed.",
                    "fetched_at": time.time(),
                }
            newly_subscribed = self._subscribe_locked(connection, protocol.CH_QUOTAS)
        want_refresh = bool(params.get("refresh"))
        if not newly_subscribed:
            return (
                self.quotas.snapshot(refresh=True)
                if want_refresh
                else self.quotas.fast_snapshot()
            )

        needs_refresh, cached = self.quotas.watch_subscribe()
        payload = cached if cached is not None else self.quotas.fast_snapshot()
        if payload.get("available") and (needs_refresh or want_refresh):
            self.quotas.trigger_background_refresh(prev_payload=payload)
        return payload

    def _quotas_unwatch(self, connection: Connection, params: dict):
        if self._unsubscribe(connection, protocol.CH_QUOTAS):
            self.quotas.unwatch()
        return {"ok": True}

    def _broadcast_plugin_capabilities(self, plugin_caps: dict) -> None:
        quotas_enabled = self._explicit_quotas or ("subswap" in plugin_caps)
        if not quotas_enabled:
            # Pause, never shut down: clients keep their quota channel
            # subscriptions, so re-enabling must resume the same watchers.
            self.quotas.suspend()
        message = protocol.event(
            protocol.CH_CAPABILITIES,
            {
                "capabilities": {
                    "plugins": plugin_caps,
                    protocol.CAPABILITY_QUOTAS: quotas_enabled,
                }
            },
        )
        with self._lock:
            targets = list(self._connections)
        for conn in targets:
            if conn.closed or not conn.paired:
                continue
            try:
                conn.emit(message, data=False)
            except Exception:
                continue
        if quotas_enabled:
            # Broadcast the capability first, then push a current snapshot to
            # the subscriptions that survived the pause.
            self.quotas.resume()

    def _plugin_list(self, connection: Connection, params: dict):
        del connection, params
        return self.plugins_hub.snapshot()

    def _plugin_watch(self, connection: Connection, params: dict):
        del params
        with self._lock:
            if not connection.closed:
                self._subscribe_locked(connection, protocol.CH_PLUGINS)
        return self.plugins_hub.snapshot()

    def _plugin_unwatch(self, connection: Connection, params: dict):
        del params
        self._unsubscribe(connection, protocol.CH_PLUGINS)
        return {"ok": True}

    def _plugin_set_enabled(self, connection: Connection, params: dict):
        del connection
        return self.plugins_hub.set_enabled(
            str(params.get("name") or ""),
            enabled=bool(params.get("enabled")),
        )

    def _plugin_install(self, connection: Connection, params: dict):
        del connection
        raw_ver = params.get("version")
        return self.plugins_hub.start_install(
            str(params.get("spec") or ""),
            version=str(raw_ver) if raw_ver else None,
        )

    def _plugin_upgrade(self, connection: Connection, params: dict):
        del connection
        raw_name = params.get("name")
        return self.plugins_hub.start_upgrade(
            str(raw_name) if raw_name else None,
            all_plugins=bool(params.get("all")),
        )

    def _plugin_remove(self, connection: Connection, params: dict):
        del connection
        return self.plugins_hub.remove(
            str(params.get("name") or ""),
            purge_state=bool(params.get("purge_state")),
        )

    def _plugin_doctor(self, connection: Connection, params: dict):
        fix = bool(params.get("fix"))
        if fix and connection.access == "readonly":
            raise ActionError(protocol.E_FORBIDDEN, t("remote.err.readonly"))
        return self.plugins_hub.doctor(fix=fix)

    def _search(self, connection: Connection, params: dict):
        return {"sessions": self.hub.list_sessions(query=str(params.get("q") or ""), limit=100)}

    def _search_fulltext(self, connection: Connection, params: dict):
        query = str(params.get("q") or "").strip()
        if not query:
            return {"total": 0, "matches": []}
        return self.hub.fulltext_search(query, top=_int_param(params, "top", 40))

    def _push_register(self, connection: Connection, params: dict):
        if not ratelimit.PUSH_REGISTER.allow_request(connection.device_public_key):
            raise ActionError(protocol.E_RATE_LIMITED, t("remote.err.push_rate_limited"))
        token = str(params.get("token") or "").strip()
        if token and not _PUSH_TOKEN_RE.match(token):
            raise ActionError(protocol.E_USAGE, t("remote.err.bad_push_token"))
        env = str(params.get("env") or "").strip().lower()
        if env and env not in ("sandbox", "production"):
            raise ActionError(protocol.E_USAGE, t("remote.err.bad_push_env"))
        # 完成/中断通知偏好：字段出现才覆盖（缺字段=开，老手机不受影响）。
        # 临时异常偏好相反：缺字段保持默认关，只有显式 true 才打开。
        updates: dict = {"push_token": token, "push_env": env}
        if "notify_completed" in params:
            updates["notify_completed"] = bool(params.get("notify_completed"))
        if "notify_aborted" in params:
            updates["notify_aborted"] = bool(params.get("notify_aborted"))
        if "notify_transient" in params:
            updates["notify_transient"] = bool(params.get("notify_transient"))
        device = remote_config.touch_device(
            self.state,
            connection.device_public_key,
            **updates,
        )
        self._sync_state_mtime()
        if device is None:
            raise ActionError(protocol.E_UNAUTHORIZED, t("remote.err.device_not_paired"))
        return {"ok": True}


def _filter_stream_snapshot(connection: Connection, payload: dict) -> dict:
    if connection.chat_streaming or "active_streams" not in payload:
        return payload
    filtered = dict(payload)
    filtered.pop("active_streams", None)
    return filtered


class _ChannelBaseline:
    """Stream revisions carried by the `session.watch` response being written.

    ``written`` separates "the response was handed to the writer" from "the
    worker failed before it could be". Stream frames are only delivered once a
    baseline exists for them; a failed response drops them instead of pushing
    deltas the client has no baseline for.
    """

    __slots__ = ("streams", "written")

    def __init__(self) -> None:
        self.streams: dict[str, tuple[int, str]] = {}
        self.written = False

    def snapshot(self, payload: dict) -> None:
        self.streams = _stream_baseline(payload)
        self.written = True


class _HeldEventQueue:
    """Bound all held input, even when adjacent stream chunks coalesce."""

    __slots__ = ("frames", "event_count", "payload_bytes", "overflowed")

    def __init__(self) -> None:
        self.frames: list[_HeldFrame] = []
        self.event_count = 0
        self.payload_bytes = 0
        self.overflowed = False

    def append(self, message: dict, lane: bool) -> None:
        if self.overflowed:
            return
        size = len(protocol.dumps(message))
        if self.event_count >= _MAX_HELD_EVENT_COUNT or self.payload_bytes + size > _MAX_HELD_EVENT_BYTES:
            self.frames.clear()
            self.event_count = 0
            self.payload_bytes = 0
            self.overflowed = True
            return
        self.event_count += 1
        self.payload_bytes += size
        _hold_event(self.frames, message, lane)


class _HeldFrame:
    """One pushed frame queued behind a channel baseline.

    Durable frames keep only the message and lane. A stream frame also keeps the
    revision data a flush needs: the written snapshot is the baseline its
    following deltas apply to, so a chunk whose revision that snapshot already
    contains must never be replayed on top of it.
    """

    __slots__ = ("message", "lane", "stream_id", "op", "rev", "chunks")

    def __init__(self, message: dict, lane: bool) -> None:
        self.message = message
        self.lane = lane
        self.stream_id = ""
        self.op = ""
        self.rev = 0
        self.chunks: list[tuple[int, str]] = []
        payload = message.get("d")
        if not isinstance(payload, dict) or payload.get("kind") != "stream":
            return
        stream_id = payload.get("stream_id")
        if not isinstance(stream_id, str) or not stream_id:
            return
        try:
            rev = int(payload.get("rev") or 0)
        except (TypeError, ValueError):
            return
        self.stream_id = stream_id
        self.op = str(payload.get("op") or "")
        self.rev = rev
        if self.op == "delta":
            self.chunks.append((rev, str(payload.get("delta") or "")))

    def merged_delta(self, chunks: list[tuple[int, str]]) -> dict:
        """Rebuild this delta run as one frame covering `chunks[0]`..`chunks[-1]`.

        ``first_rev`` is the oldest revision the frame's text covers. A client
        that already applied a snapshot at or above a newer ``rev`` can compare
        it with ``first_rev`` to notice overlap or a gap and refetch instead of
        guessing.
        """
        payload = self.message.get("d")
        payload = payload if isinstance(payload, dict) else {}
        return {
            **self.message,
            "d": {
                **payload,
                "kind": "stream",
                "op": "delta",
                "first_rev": chunks[0][0],
                "rev": chunks[-1][0],
                "delta": "".join(chunk for _, chunk in chunks),
            },
        }


def _stream_baseline(payload: dict) -> dict[str, tuple[int, str]]:
    """Map the `active_streams` a watch response carries to (rev, text) per id."""
    baseline: dict[str, tuple[int, str]] = {}
    streams = payload.get("active_streams")
    if not isinstance(streams, list):
        return baseline
    for item in streams:
        if not isinstance(item, dict):
            continue
        stream_id = item.get("stream_id")
        if not isinstance(stream_id, str) or not stream_id:
            continue
        try:
            rev = int(item.get("rev") or 0)
        except (TypeError, ValueError):
            continue
        baseline[stream_id] = (rev, str(item.get("text") or ""))
    return baseline


def _hold_event(frames: list[_HeldFrame], message: dict, lane: bool) -> None:
    """Queue one event behind a channel baseline, coalescing stream frames.

    Durable frames are appended unchanged. A stream frame merges only with the
    immediately preceding queued frame for the same ``stream_id``: a delta or
    ``clear`` never moves across an interleaved durable ``messages`` or
    ``history_reset`` frame, which would change what the client applies to the
    snapshot. Delta chunks keep their own revisions here; ``_rebase_held_frames``
    drops the ones the written snapshot already contains. The enclosing queue
    bounds all original events and their encoded bytes, even when coalesced.
    """
    frame = _HeldFrame(message, lane)
    if not frame.stream_id:
        frames.append(frame)
        return
    if frame.op == "clear":
        frames[:] = [item for item in frames if item.stream_id != frame.stream_id]
        frames.append(frame)
        return
    previous = frames[-1] if frames else None
    if previous is None or previous.stream_id != frame.stream_id or previous.op == "clear":
        frames.append(frame)
        return
    if frame.op == "replace":
        # A replace carries full state, so it supersedes the queued run in place.
        previous.message = message
        previous.op = "replace"
        previous.rev = frame.rev
        previous.chunks = []
        return
    if frame.op != "delta":
        frames.append(frame)
        return
    payload = message.get("d")
    payload = payload if isinstance(payload, dict) else {}
    chunk = str(payload.get("delta") or "")
    if previous.op == "delta":
        if frame.rev <= 0 or frame.rev != previous.rev + 1:
            # A gap must stay visible: merging it would let the client append
            # text it never received the beginning of.
            frames.append(frame)
            return
        previous.message = message
        previous.rev = frame.rev
        previous.chunks.append((frame.rev, chunk))
        return
    # Delta on a queued replace: append to the full text, keeping the baseline
    # rebase in charge of whether the result is still newer than the snapshot.
    previous_payload = previous.message.get("d")
    previous_payload = previous_payload if isinstance(previous_payload, dict) else {}
    if frame.rev <= 0 or frame.rev != previous.rev + 1:
        frames.append(frame)
        return
    merged = {
        **payload,
        "kind": "stream",
        "op": "replace",
        "rev": frame.rev,
        "text": str(previous_payload.get("text") or "") + str(payload.get("delta") or ""),
    }
    merged.pop("delta", None)
    previous.message = {**message, "d": merged}
    previous.rev = frame.rev
    previous.op = "replace"


def _rebase_held_frames(
    frames: list[_HeldFrame],
    baseline: dict[str, tuple[int, str]],
) -> list[_HeldFrame]:
    """Resolve queued frames against the snapshot that was actually written.

    Frames at or below the snapshot revision are already reflected by the
    baseline and are dropped; the surviving chunks of one stream become a single
    delta whose text begins at the snapshot revision. Durable frames are always
    delivered, in queue order. Unknown stream ops pass through untouched.

    A stream ``clear`` carries no revision, so a clear for a stream still in
    the snapshot can be older or newer than the capture. Replace it with an
    explicit resync rather than risk erasing a newer draft or retaining an ended
    one. A clear for a stream absent from the snapshot is delivered normally.
    """
    output: list[_HeldFrame] = []
    for frame in frames:
        if not frame.stream_id:
            output.append(frame)
            continue
        known = baseline.get(frame.stream_id)
        if frame.op == "clear":
            if known is None:
                output.append(frame)
            else:
                output.append(_HeldFrame({**frame.message, "d": {"resync": True}}, frame.lane))
            continue
        if frame.op not in ("replace", "delta"):
            output.append(frame)
            continue
        if frame.op == "replace":
            if known is not None and frame.rev <= known[0]:
                continue
            output.append(frame)
            continue
        chunks = frame.chunks
        if known is not None:
            chunks = [item for item in chunks if item[0] > known[0]]
            if not chunks:
                continue
        if chunks:
            frame.message = frame.merged_delta(chunks)
        output.append(frame)
    return output


def _key(params: dict) -> str:
    key = str(params.get("key") or "").strip()
    if not key:
        raise ActionError(protocol.E_USAGE, t("remote.err.missing_session_key"))
    return key


def _receipt_ms(started_mono: float) -> int:
    return max(0, int((time.perf_counter() - started_mono) * 1000))


def _receipt_detail(message: object, limit: int = 300) -> str:
    """回执人类可读文案：取 ActionError message（已本地化），截断防刷屏。

    会话正文、按键、图片字节永远不进这里——调用方只传异常 message。"""
    text = str(message or "").strip()
    if not text:
        return ""
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[:limit] + "…"


def _observe_receipt_outcome(
    connection: Connection,
    receipt,
    method: str,
    target_key: str,
    *,
    duration_ms: int,
    detail: str,
) -> None:
    """回执终态落盘后记一条低基数事件：方法、终态、耗时、人类可读失败文案。

    只记 target_key（会话键）不记正文；detail 来自 ActionError 本地化 message，
    不含用户输入。成功时 detail 为空串。"""
    observe.event(
        "remote_input_receipt",
        method=method,
        status=getattr(receipt, "status", "?"),
        reason=getattr(receipt, "reason", None),
        target_key=target_key,
        duration_ms=max(0, int(duration_ms)),
        detail=detail,
        device=connection.device_name or connection.device_id or "?",
    )


def _int_param(params: dict, name: str, default: int, *, max_value: int = 10_000) -> int:
    """把请求参数收成非负整数；坏值按 usage_error，避免 int() 把整条请求打成 500。"""
    raw = params.get(name, default)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ActionError(protocol.E_USAGE, t("remote.err.param_not_int", name=name)) from exc
    if value < 0:
        return 0
    return min(value, max_value)


def _optional_int_param(params: dict, name: str, *, max_value: int = 10_000_000) -> int | None:
    """缺省字段保持 None（旧客户端不传）；在场则收成非负整数。"""
    if name not in params:
        return None
    return _int_param(params, name, 0, max_value=max_value)


def protocol_version() -> int:
    from corral.remote import REMOTE_PROTOCOL_VERSION

    return REMOTE_PROTOCOL_VERSION


# 走数据面的大响应：历史页与终端帧。未附着时仍走控制面。
_DATA_PAYLOAD_METHODS = frozenset(
    {
        protocol.M_SESSION_MESSAGES,
        protocol.M_SESSION_TOOL_DETAIL,
        protocol.M_SESSION_USER_PROMPTS,
        protocol.M_MEDIA_IMAGE,
        protocol.M_MEDIA_FILE,
        protocol.M_SESSION_GET,
        protocol.M_SESSION_WATCH,
        protocol.M_SESSION_EXPORT,
        protocol.M_SCREEN_WATCH,
        protocol.M_SCREEN_SCROLL,
        protocol.M_TERMINAL_PEEK,
    }
)


_HANDLERS = {
    protocol.M_SESSIONS_LIST: RemoteService._sessions_list,
    protocol.M_SESSIONS_WATCH: RemoteService._sessions_watch,
    protocol.M_SESSIONS_UNWATCH: RemoteService._sessions_unwatch,
    protocol.M_SESSION_GET: RemoteService._session_get,
    protocol.M_SESSION_MESSAGES: RemoteService._session_messages,
    protocol.M_SESSION_TOOL_DETAIL: RemoteService._session_tool_detail,
    protocol.M_MEDIA_IMAGE: RemoteService._media_image,
    protocol.M_MEDIA_FILE: RemoteService._media_file,
    protocol.M_SESSION_PROMPTS: RemoteService._session_prompts,
    protocol.M_SESSION_USER_PROMPTS: RemoteService._session_user_prompts,
    protocol.M_SESSION_SKILLS: RemoteService._session_skills,
    protocol.M_SESSION_FILES: RemoteService._session_files,
    protocol.M_SESSION_MODELS: RemoteService._session_models,
    protocol.M_SESSION_SET_MODEL: RemoteService._session_set_model,
    protocol.M_SESSION_WATCH: RemoteService._session_watch,
    protocol.M_SESSION_UNWATCH: RemoteService._session_unwatch,
    protocol.M_SESSION_MARK_READ: RemoteService._session_mark_read,
    protocol.M_SCREEN_WATCH: RemoteService._screen_watch,
    protocol.M_SCREEN_UNWATCH: RemoteService._screen_unwatch,
    protocol.M_SCREEN_SCROLL: RemoteService._screen_scroll,
    protocol.M_SCREEN_RESIZE: RemoteService._screen_resize,
    protocol.M_TERMINAL_ATTACH: RemoteService._terminal_attach,
    protocol.M_TERMINAL_RESIZE: RemoteService._terminal_resize,
    protocol.M_TERMINAL_RESYNC: RemoteService._terminal_resync,
    protocol.M_TERMINAL_INPUT: RemoteService._terminal_input,
    protocol.M_TERMINAL_DETACH: RemoteService._terminal_detach,
    protocol.M_TERMINAL_THEME: RemoteService._terminal_theme,
    protocol.M_TERMINAL_PEEK: RemoteService._terminal_peek,
    protocol.M_TERMINAL_PROMPT: RemoteService._terminal_prompt,
    protocol.M_TERMINAL_LATEST: RemoteService._terminal_latest,
    protocol.M_INPUT_TEXT: RemoteService._input_text,
    protocol.M_INPUT_KEYS: RemoteService._input_keys,
    protocol.M_INPUT_IMAGE: RemoteService._input_image,
    protocol.M_INPUT_FILE: RemoteService._input_file,
    protocol.M_INPUT_QUESTION: RemoteService._input_question,
    protocol.M_COMMAND_STATUS: RemoteService._command_status,
    protocol.M_SESSION_NEW: RemoteService._session_new,
    protocol.M_SESSION_RESUME: RemoteService._session_resume,
    protocol.M_SESSION_RESTART: RemoteService._session_restart,
    protocol.M_SESSION_INTERRUPT: RemoteService._session_interrupt,
    protocol.M_SESSION_HANDOFF: RemoteService._session_handoff,
    protocol.M_SESSION_COPY: RemoteService._session_copy,
    protocol.M_SESSION_EXPORT: RemoteService._session_export,
    protocol.M_SESSION_STOP: RemoteService._session_stop,
    protocol.M_SESSION_DELETE: RemoteService._session_delete,
    protocol.M_SESSION_PIN: RemoteService._session_pin,
    protocol.M_LAYOUT_WATCH: RemoteService._layout_watch,
    protocol.M_LAYOUT_UNWATCH: RemoteService._layout_unwatch,
    protocol.M_LAYOUT_SET_GROUP: RemoteService._layout_set_group,
    protocol.M_LAYOUT_REMOVE: RemoteService._layout_remove,
    protocol.M_LAYOUT_FOCUS: RemoteService._layout_focus,
    protocol.M_LAYOUT_PIN: RemoteService._layout_pin,
    protocol.M_LAYOUT_PIN_GROUP: RemoteService._layout_pin_group,
    protocol.M_LAYOUT_COLLAPSE: RemoteService._layout_collapse,
    protocol.M_SHELL_LIST: RemoteService._shell_list,
    protocol.M_SHELL_OPEN: RemoteService._shell_open,
    protocol.M_SHELL_CLOSE: RemoteService._shell_close,
    protocol.M_PROJECTS_LIST: RemoteService._projects_list,
    protocol.M_RUNTIMES_LIST: RemoteService._runtimes_list,
    protocol.M_QUOTAS_SNAPSHOT: RemoteService._quotas_snapshot,
    protocol.M_QUOTAS_WATCH: RemoteService._quotas_watch,
    protocol.M_QUOTAS_UNWATCH: RemoteService._quotas_unwatch,
    protocol.M_PLUGIN_LIST: RemoteService._plugin_list,
    protocol.M_PLUGIN_WATCH: RemoteService._plugin_watch,
    protocol.M_PLUGIN_UNWATCH: RemoteService._plugin_unwatch,
    protocol.M_PLUGIN_SET_ENABLED: RemoteService._plugin_set_enabled,
    protocol.M_PLUGIN_INSTALL: RemoteService._plugin_install,
    protocol.M_PLUGIN_UPGRADE: RemoteService._plugin_upgrade,
    protocol.M_PLUGIN_REMOVE: RemoteService._plugin_remove,
    protocol.M_PLUGIN_DOCTOR: RemoteService._plugin_doctor,
    protocol.M_SEARCH: RemoteService._search,
    protocol.M_SEARCH_FULLTEXT: RemoteService._search_fulltext,
    protocol.M_PUSH_REGISTER: RemoteService._push_register,
}
