"""Raw terminal stream for desktop clients that run their own emulator.

The phone draws host snapshots (`screen.py`). The Mac terminal view instead
runs a real emulator (SwiftTerm) and needs the bytes the agent wrote, in order,
so scrollback, scrolling and redraws are local and smooth.

Source: the tmux control-mode client of the hosted session (`embed` channel
pool, so input and resizes in this process go through the same client).
``%output`` lines carry the pane's raw output; command responses and output
share one ordered stream, which lets a snapshot (capture-pane) be stitched to
the live stream without losing or doubling bytes: output counted at or below
the snapshot's barrier is already in the capture.

Wire events on channel ``term:<session>`` (all carry ``seq``, consecutive per
stream): ``snapshot`` (reset the emulator to ``cols`` x ``rows`` and feed
``data``), ``output`` (feed ``data``), ``ended`` (the pane is gone). A client
that sees a gap asks for ``terminal.resync``.

Sizing: desktop viewers vote in the same registry the TUI windows use
(`embed.desired_host_size`): the pane takes the grid of the viewer the user
used most recently (owner decision 2026-10-12). Attach and resize claim it
unless the client says its window is in the background (``active: false``);
raw input and terminal pastes claim it too; renewals never do. Read-only
viewers watch without voting. The phone's snapshot mirror never uses this module.

Colours: a desktop viewer reports its terminal background and foreground
(``#rrggbb``); they are injected into the pane as OSC 11/10 answers, the same
`refresh-client -r` path the TUI uses for its outer terminal, so agents that
query the background pick the matching light or dark theme.
"""

from __future__ import annotations

import base64
import re
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from corral import embed
from corral.terminal_navigation_state import frame_state

HISTORY_LINES = 1500
MAX_HISTORY_LINES = 10_000
# Base64 plus the JSON envelope must fit the existing 4 MiB wire limit.
_MAX_EXTENDED_SNAPSHOT_BYTES = 2 * 1024 * 1024
_COALESCE_SECONDS = 0.012
# Only small, immediately successive bursts benefit from coalescing. The first
# output after idle and larger bursts must not pay a fixed sleep. A full-screen
# agent redraw is delivered as ~4-7 KB chunks, so an 8 KB bypass merged two
# redraws and held the first one for the whole window: replaying a recorded
# 60-line/s scroll put the p95 publish delay at 20.8 ms, against 0.5 ms when
# anything past 2 KB goes out at once. Coalescing stays for keystroke echoes
# and cursor blinks, which are what a fixed window is actually for.
_COALESCE_MAX_PENDING_BYTES = 2 * 1024
_TICK_SECONDS = 1.0
_TICK_WORKERS = 4
_tick_executor_lock = threading.Lock()
_tick_executor: ThreadPoolExecutor | None = None


def _get_tick_executor() -> ThreadPoolExecutor:
    global _tick_executor
    if _tick_executor is None:
        with _tick_executor_lock:
            if _tick_executor is None:
                _tick_executor = ThreadPoolExecutor(
                    max_workers=_TICK_WORKERS,
                    thread_name_prefix="terminal-tick",
                )
    return _tick_executor
_MAX_EVENT_BYTES = 256 * 1024
# A flusher that cannot keep up drops the backlog and resnapshots instead.
_MAX_PENDING_BYTES = 8 * 1024 * 1024

_STATE_FORMAT = "|".join(
    (
        "#{pane_width}", "#{pane_height}", "#{cursor_x}", "#{cursor_y}",
        "#{cursor_flag}", "#{alternate_on}", "#{keypad_cursor_flag}",
        "#{keypad_flag}", "#{mouse_standard_flag}", "#{mouse_button_flag}",
        "#{mouse_all_flag}", "#{mouse_sgr_flag}", "#{mouse_utf8_flag}",
        "#{insert_flag}", "#{wrap_flag}", "#{scroll_region_upper}",
        "#{scroll_region_lower}", "#{cursor_shape}", "#{cursor_blinking}",
    )
)


_HEX_COLOR = re.compile(r"#?([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})")


def theme_report(background: str, foreground: str = "") -> bytes | None:
    """OSC 11 (+ OSC 10) answers for ``#rrggbb`` colours; None without a valid background."""
    parts = []
    for code, value in ((11, background), (10, foreground)):
        match = _HEX_COLOR.fullmatch((value or "").strip())
        if match is None:
            if code == 11:
                return None
            continue
        channels = "/".join(c.lower() * 2 for c in match.groups())
        parts.append(f"\x1b]{code};rgb:{channels}\x07".encode("ascii"))
    return b"".join(parts)


class PaneState:
    """Parsed `_STATE_FORMAT`; only what a fresh emulator needs to match tmux."""

    __slots__ = (
        "cols", "rows", "cursor_x", "cursor_y", "cursor_visible", "alternate",
        "app_cursor", "app_keypad", "mouse_standard", "mouse_button",
        "mouse_all", "mouse_sgr", "mouse_utf8", "insert", "wrap",
        "region_upper", "region_lower", "cursor_shape", "cursor_blinking",
    )

    def __init__(self, line: str) -> None:
        parts = line.strip().split("|")
        if len(parts) != 19:
            raise ValueError("unexpected pane state")
        ints = [int(p) if p.lstrip("-").isdigit() else 0 for p in parts[:17]]
        (self.cols, self.rows, self.cursor_x, self.cursor_y) = ints[:4]
        flags = [v == 1 for v in ints[4:15]]
        (self.cursor_visible, self.alternate, self.app_cursor, self.app_keypad,
         self.mouse_standard, self.mouse_button, self.mouse_all, self.mouse_sgr,
         self.mouse_utf8, self.insert, self.wrap) = flags
        self.region_upper, self.region_lower = ints[15], ints[16]
        self.cursor_shape = parts[17]
        self.cursor_blinking = parts[18] == "1"

    def modes(self) -> bytes:
        """Escape sequences that put a reset emulator into this pane's modes."""
        out: list[str] = []
        if self.rows > 0 and (self.region_upper, self.region_lower) != (0, self.rows - 1):
            out.append(f"\x1b[{self.region_upper + 1};{self.region_lower + 1}r")
        out.append(f"\x1b[{self.cursor_y + 1};{self.cursor_x + 1}H")
        if not self.cursor_visible:
            out.append("\x1b[?25l")
        if self.app_cursor:
            out.append("\x1b[?1h")
        if self.app_keypad:
            out.append("\x1b=")
        if self.insert:
            out.append("\x1b[4h")
        if not self.wrap:
            out.append("\x1b[?7l")
        for enabled, mode in (
            (self.mouse_standard, 1000), (self.mouse_button, 1002), (self.mouse_all, 1003),
            (self.mouse_utf8, 1005), (self.mouse_sgr, 1006),
        ):
            if enabled:
                out.append(f"\x1b[?{mode}h")
        shape = {"block": 1, "underline": 3, "bar": 5}.get(self.cursor_shape)
        if shape is not None:
            out.append(f"\x1b[{shape if self.cursor_blinking else shape + 1} q")
        return "".join(out).encode()


def build_snapshot(state: PaneState, main_lines: list[str], alt_lines: list[str] | None) -> bytes:
    """Bytes that redraw the captured pane on a freshly reset emulator.

    ``main_lines`` are logical lines from capture-pane -J: soft wraps remain
    continuous so the receiving emulator recreates their wrap flags. Explicit
    line breaks remain CRLF; wide characters reflow at the real pane width. With the
    alternate screen on, ``main_lines`` is the saved normal screen and
    ``alt_lines`` what is visible.
    """
    reset_line = "\x1b[0m\r\n"
    parts = ["\x1b[0m\x1b[H\x1b[2J", reset_line.join(main_lines), "\x1b[0m"]
    if alt_lines is not None:
        parts += ["\x1b[?1049h\x1b[H\x1b[2J", reset_line.join(alt_lines), "\x1b[0m"]
    data = "".join(parts).encode("utf-8", "replace")
    return data + state.modes()


_PEEK_ATTEMPTS = 4
_PEEK_CALL_TIMEOUT = 1.5


def _peek_run(argv: tuple[str, ...], env: dict[str, str], args: list[str]) -> list[str] | None:
    """One synchronous tmux query for the peek path (never touches the channel pool)."""
    try:
        out = subprocess.check_output(
            [*argv, *args], stderr=subprocess.DEVNULL,
            timeout=_PEEK_CALL_TIMEOUT, env=env,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return out.decode("utf-8", errors="replace").splitlines()


def peek_snapshot(name: str) -> tuple[int, int, bytes] | None:
    """One-shot raw screen of a hosted pane, without a size vote or subscription.

    Cold-reveal prefetch for a desktop viewer that has never opened this
    session's terminal (chat → TUI first switch): the caller shows these bytes
    immediately, then attaches the live stream for ordered follow-ups. The
    pane keeps its current size; no viewer is registered and the shared
    control-channel pool is left alone, so an already-attached live stream
    keeps its ``on_data`` callback and channel.

    Subprocess-only: ``state + capture-pane + state`` with the same barrier
    retry as the streaming capture. Returns ``(cols, rows, data)`` or None
    when the pane is gone or keeps changing under the capture.
    """
    argv = embed.keepalive.tmux_argv(name)
    env = embed.keepalive.tmux_env()
    state_argv = ["display-message", "-p", "-t", name, _STATE_FORMAT]
    for _ in range(_PEEK_ATTEMPTS):
        before = _peek_run(argv, env, state_argv)
        if not before:
            return None
        try:
            state = PaneState(before[0])
        except (ValueError, IndexError):
            return None
        if state.alternate:
            main = _peek_run(argv, env, ["capture-pane", "-p", "-e", "-J", "-a", "-q", "-t", name])
            alt = _peek_run(argv, env, ["capture-pane", "-p", "-e", "-J", "-t", name])
            if main is None or alt is None:
                continue
            alt_lines: list[str] | None = alt
        else:
            main = _peek_run(
                argv, env,
                ["capture-pane", "-p", "-e", "-J", "-S", f"-{HISTORY_LINES}", "-t", name],
            )
            if main is None:
                continue
            alt_lines = None
        after = _peek_run(argv, env, state_argv)
        if not after or after[0] != before[0]:
            continue
        return state.cols, state.rows, build_snapshot(state, main, alt_lines)
    return None


class TerminalStream:
    """One hosted pane streamed to its desktop viewers.

    ``emit(payload)`` publishes on the session's ``term:`` channel.
    ``resolve_name()`` returns the current tmux name (empty when the session is
    no longer hosted), so a native restart rebinds the stream.
    """

    _REOPEN_BACKOFF_INITIAL = 2.0
    _REOPEN_BACKOFF_MAX = 30.0
    _CHANNEL_HEALTHY_SECONDS = 5.0

    def __init__(self, key: str, name: str, emit: Callable[[dict], None],
                 resolve_name: Callable[[], str]) -> None:
        self.key = key
        self.name = name
        self._emit = emit
        self._resolve_name = resolve_name
        self._buf_lock = threading.Lock()
        self._pending: list[tuple[int, bytes]] = []
        self._pending_bytes = 0
        self._barrier = 0
        self._snap_lock = threading.Lock()
        self._seq = 0
        self._history_lines = HISTORY_LINES
        self._votes: dict[str, tuple[int, int]] = {}
        # Per viewer: last user action (time.time()), resent with every renewal.
        self._used: dict[str, float] = {}
        self._votes_lock = threading.Lock()
        self._size: tuple[int, int] = (0, 0)
        self._channel: embed.ControlChannel | None = None
        self._channel_opened_at = 0.0
        self._reopen_delay = 0.0
        self._reopen_at = 0.0
        self._theme: bytes | None = None
        self._theme_pending = False
        self._ended = False
        self._navigation_revision = frame_state(name).revision
        self._navigation_waiting = False
        self._need_snapshot = threading.Event()
        self._wake = threading.Event()
        self._stop = threading.Event()
        # Publishing and stopping must not interleave. A captured-but-stale
        # first screen would otherwise be emitted on the same `term:<key>`
        # channel after a detach/re-attach created a newer stream, and the
        # newer attachment would receive an old frame with its own seq 1.
        # Reentrant: an emit can synchronously kick a revoked device, whose
        # detach stops this stream on the emitting thread.
        self._emit_lock = threading.RLock()
        self._maintenance_lock = threading.Lock()
        self._maintenance_in_flight = False
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"terminal-stream-{key[:16]}")

    # -- lifecycle -----------------------------------------------------

    def start(self) -> None:
        self._need_snapshot.set()
        # Wake the worker for the first screen instead of letting it run out a
        # whole `_TICK_SECONDS`. Measured on this host 2026-11-16 against real
        # hosted panes: a start that only sets `_need_snapshot` publishes its
        # first snapshot at 1030-1140 ms; also setting `_wake` publishes at
        # 18-64 ms. The hub attach path calls `request_snapshot()` right after
        # `start()`, which masks this today, so the wake keeps `start()` itself
        # sufficient and stops a future caller from inheriting a one-second
        # cold open.
        self._wake.set()
        self._thread.start()

    def _publish(self, payload: dict) -> None:
        """Emit unless stopped; atomic with `stop` so no frame lands later."""
        with self._emit_lock:
            if self._stop.is_set():
                return
            self._emit(payload)

    def stop(self) -> None:
        with self._emit_lock:
            self._stop.set()
        self._wake.set()
        with self._votes_lock:
            viewers = list(self._votes)
            self._votes.clear()
            self._used.clear()
        self._release_views(viewers)
        channel = self._channel
        if channel is not None and channel.on_data == self._on_data:
            channel.on_data = None
            # Nothing else in this process needs the control client once the
            # last desktop viewer left; do not keep a tmux client per session.
            embed.close_channel(self.name)

    # -- viewers -------------------------------------------------------

    def vote(self, viewer: str, cols: int, rows: int, *, active: bool = True) -> tuple[int, int]:
        """Record a desktop viewer's fitting size; resize the pane to the winner.

        ``active`` marks the viewer as just used (its window is in front).
        """
        cols, rows = max(1, int(cols)), max(1, int(rows))
        with self._votes_lock:
            self._votes[viewer] = (cols, rows)
            if active:
                self._used[viewer] = time.time()
            used_at = self._used.get(viewer, 0.0)
        effective = embed.desired_host_size(self.name, viewer, cols, rows, used_at)
        self._apply_size(effective)
        return effective

    def activate(self, viewer: str) -> None:
        """The viewer typed or pasted: the pane follows it. No-op without a vote."""
        self._reopen_at = 0.0
        with self._votes_lock:
            size = self._votes.get(viewer)
            if size is None:
                return
            used_at = self._used[viewer] = time.time()
        self._apply_size(embed.desired_host_size(self.name, viewer, *size, used_at))

    def withdraw(self, viewer: str) -> None:
        with self._votes_lock:
            had = self._votes.pop(viewer, None) is not None
            self._used.pop(viewer, None)
        if had:
            embed.release_host_view(self.name, viewer)

    def _vote_snapshot(self) -> dict[str, tuple[int, int, float]]:
        with self._votes_lock:
            return {
                viewer: (cols, rows, self._used.get(viewer, 0.0))
                for viewer, (cols, rows) in self._votes.items()
            }

    def _effective_size(self, votes: dict[str, tuple[int, int, float]]) -> tuple[int, int] | None:
        """Renew every vote in the shared registry; every answer names the same winner."""
        effective = None
        for viewer, (cols, rows, used_at) in votes.items():
            effective = embed.desired_host_size(self.name, viewer, cols, rows, used_at)
        return effective

    def _release_views(self, viewers: list[str]) -> None:
        for viewer in viewers:
            embed.release_host_view(self.name, viewer)

    def request_snapshot(self, *, history_lines: int = HISTORY_LINES) -> None:
        self._reopen_at = 0.0
        with self._buf_lock:
            self._history_lines = max(self._history_lines, min(MAX_HISTORY_LINES, history_lines))
        self._need_snapshot.set()
        self._wake.set()

    def send_input(self, data: bytes) -> bool:
        return embed.send_bytes(self.name, data)

    def set_theme(self, report: bytes) -> None:
        """Remember the viewer's colours; the worker injects them into the pane."""
        self._theme = report
        self._theme_pending = True
        self._wake.set()

    # -- worker --------------------------------------------------------

    def _coalesce_delay(self, last_flush_at: float, now: float) -> float:
        """Remaining coalescing window for a small successive burst, else zero.

        Waiting is based on the previous publication, not charged to every
        flush. A first output after idle is already too late to benefit from
        batching and goes immediately; a large burst bypasses the window too.
        """
        with self._buf_lock:
            pending = self._pending_bytes
        if pending == 0 or pending >= _COALESCE_MAX_PENDING_BYTES:
            return 0.0
        return max(0.0, _COALESCE_SECONDS - (now - last_flush_at))

    def _run(self) -> None:
        from corral.schedprio import boost_ui_worker

        boost_ui_worker()
        next_tick = 0.0
        last_flush_at = 0.0
        while not self._stop.is_set():
            self._wake.wait(0.02 if self._navigation_waiting else _TICK_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                now = time.monotonic()
                if now >= next_tick:
                    next_tick = now + _TICK_SECONDS
                    self._tick()
                if self._theme_pending:
                    self._apply_theme()
                if self._need_snapshot.is_set():
                    self._need_snapshot.clear()
                    self._snapshot()
                else:
                    delay = self._coalesce_delay(last_flush_at, time.monotonic())
                    if delay > 0:
                        # A new arrival wakes this wait early and is included
                        # in the flush immediately below.
                        self._wake.wait(delay)
                    self._flush()
                    last_flush_at = time.monotonic()
            except Exception:
                continue

    def _tick(self) -> None:
        """Keep channel alive on the publisher thread; probe votes/size off-thread."""
        channel = self._live_channel()
        if channel is None:
            return
        with self._maintenance_lock:
            if self._maintenance_in_flight:
                return
            self._maintenance_in_flight = True
        try:
            _get_tick_executor().submit(self._run_maintenance, channel, self.name)
        except RuntimeError:
            with self._maintenance_lock:
                self._maintenance_in_flight = False

    def _run_maintenance(self, channel: embed.ControlChannel, name: str) -> None:
        """Renew size votes and check external pane resizes without blocking live output."""
        try:
            if self._stop.is_set() or self._channel is not channel or self.name != name:
                return
            effective = self._effective_size(self._vote_snapshot())
            if effective is not None and not self._stop.is_set() and self.name == name:
                self._apply_size(effective)
            if self._stop.is_set() or self._channel is not channel or self.name != name:
                return
            result = channel.request("display-message", "-p", "-t", name, "#{pane_width}|#{pane_height}")
            if result and not self._stop.is_set() and self._channel is channel and self.name == name:
                try:
                    width, height = (int(v) for v in result[0].split("|"))
                except ValueError:
                    return
                if self._size != (0, 0) and (width, height) != self._size:
                    self._need_snapshot.set()
                    self._wake.set()
        except Exception:
            pass
        finally:
            with self._maintenance_lock:
                self._maintenance_in_flight = False

    def _apply_theme(self) -> None:
        # The tick rebinds a dead channel and marks the report pending again.
        channel = self._channel
        if channel is None or channel.dead:
            return
        self._theme_pending = False
        if self._theme is not None and embed.supports_theme_report():
            embed.report_theme(channel, self._theme)

    def _apply_size(self, effective: tuple[int, int]) -> None:
        if effective == self._size or not embed.should_resize_host(*effective):
            return
        embed.resize(self.name, effective[0], effective[1])
        self.request_snapshot()

    def _live_channel(self) -> embed.ControlChannel | None:
        channel = self._channel
        if channel is not None and not channel.dead and embed.active_channel(self.name) is channel:
            if (
                self._reopen_delay > 0.0
                and (time.monotonic() - self._channel_opened_at) >= self._CHANNEL_HEALTHY_SECONDS
            ):
                self._reopen_delay = 0.0
            return channel
        name = self._resolve_name()
        if not name:
            self._end()
            return None
        renamed = name != self.name
        if renamed:
            votes = self._vote_snapshot()
            for viewer in votes:
                embed.release_host_view(self.name, viewer)
            self.name = name
            for viewer, (cols, rows, used_at) in votes.items():
                embed.desired_host_size(name, viewer, cols, rows, used_at)
            self._reopen_delay = 0.0
            self._reopen_at = 0.0
        elif channel is not None:
            now = time.monotonic()
            if now < self._reopen_at:
                return None
            if (now - self._channel_opened_at) >= self._CHANNEL_HEALTHY_SECONDS:
                self._reopen_delay = 0.0
        opened = embed.open_channel(name, on_data=self._on_data)
        if opened is None:
            self._end()
            return None
        now = time.monotonic()
        if channel is not None and not renamed:
            self._reopen_delay = min(
                self._REOPEN_BACKOFF_MAX,
                max(self._REOPEN_BACKOFF_INITIAL, self._reopen_delay * 2.0),
            )
            self._reopen_at = now + self._reopen_delay
        self._channel_opened_at = now
        self._channel = opened
        self._ended = False
        self._need_snapshot.set()
        # A new control client (native restart, reopened channel) starts without the report.
        self._theme_pending = self._theme is not None
        return opened

    def _end(self) -> None:
        if self._ended:
            return
        self._ended = True
        with self._snap_lock:
            self._seq += 1
            self._publish({"kind": "ended", "seq": self._seq})

    def _on_data(self, _pane: str, data: bytes, seq: int) -> None:
        with self._buf_lock:
            self._pending.append((seq, data))
            self._pending_bytes += len(data)
            overflow = self._pending_bytes > _MAX_PENDING_BYTES
            if overflow:
                self._pending.clear()
                self._pending_bytes = 0
        if overflow:
            self._need_snapshot.set()
        self._wake.set()

    def _flush(self) -> None:
        with self._snap_lock:
            navigation = frame_state(self.name)
            if navigation.active:
                self._navigation_waiting = True
                return
            if navigation.revision != self._navigation_revision:
                self._navigation_waiting = True
                self._need_snapshot.set()
                self._wake.set()
                return
            with self._buf_lock:
                chunks = [data for seq, data in self._pending if seq > self._barrier]
                self._pending.clear()
                self._pending_bytes = 0
            if not chunks:
                return
            blob = b"".join(chunks)
            for start in range(0, len(blob), _MAX_EVENT_BYTES):
                self._seq += 1
                self._publish({
                    "kind": "output",
                    "seq": self._seq,
                    "data": base64.b64encode(blob[start:start + _MAX_EVENT_BYTES]).decode("ascii"),
                })

    def _snapshot(self) -> None:
        channel = self._live_channel()
        if channel is None:
            return
        with self._snap_lock:
            navigation = frame_state(self.name)
            if navigation.active:
                self._navigation_waiting = True
                self._need_snapshot.set()
                return
            captured = self._capture(channel)
            if captured is None:
                self._need_snapshot.set()
                return
            if self._stop.is_set():
                # Detached while the capture was in flight; the new stream (if
                # any) owns this channel name now.
                return
            state, main, alt, barrier = captured
            if frame_state(self.name) != navigation:
                self._navigation_waiting = True
                self._need_snapshot.set()
                self._wake.set()
                return
            data = build_snapshot(state, main, alt)
            if self._history_lines > HISTORY_LINES and len(data) > _MAX_EXTENDED_SNAPSHOT_BYTES:
                # Navigation is optional. Keep the prior barrier/sequence and
                # pending live bytes intact rather than publishing an invalid
                # frame that would break every viewer of this stream.
                with self._buf_lock:
                    self._history_lines = HISTORY_LINES
                self._wake.set()
                return
            with self._buf_lock:
                kept = [(seq, data) for seq, data in self._pending if seq > barrier]
                self._pending = kept
                self._pending_bytes = sum(len(data) for _, data in kept)
                self._barrier = barrier
            self._size = (state.cols, state.rows)
            self._navigation_revision = navigation.revision
            self._navigation_waiting = False
            self._seq += 1
            self._publish({
                "kind": "snapshot",
                "seq": self._seq,
                "cols": state.cols,
                "rows": state.rows,
                "data": base64.b64encode(data).decode("ascii"),
            })
        self._wake.set()

    def _capture(self, channel: embed.ControlChannel):
        """State + screen with no output in between (retried), plus its barrier."""
        name = self.name
        for _attempt in range(4):
            before = channel.request_ordered("display-message", "-p", "-t", name, _STATE_FORMAT)
            if before is None or not before[0]:
                return None
            try:
                state = PaneState(before[0][0])
            except ValueError:
                return None
            if state.alternate:
                main = channel.request_ordered("capture-pane", "-p", "-e", "-J", "-a", "-q", "-t", name)
                alt = channel.request_ordered("capture-pane", "-p", "-e", "-J", "-t", name)
            else:
                main = channel.request_ordered(
                    "capture-pane", "-p", "-e", "-J", "-S", f"-{self._history_lines}", "-t", name,
                )
                alt = None
            after = channel.request_ordered("display-message", "-p", "-t", name, _STATE_FORMAT)
            if main is None or after is None or (state.alternate and alt is None):
                return None
            if after[1] == before[1] and after[0] == before[0]:
                return state, main[0], (alt[0] if alt is not None else None), after[1]
        return None
