"""Unix Domain Socket bridge transport connecting the Python business worker
to the native Rust Tokio gateway (`corral._native.run_gateway`).

Protocol on the UDS (`remote-bridge.sock`):
    [u32 big-endian body_len][u8 op][16B channel_id][payload]

Opcodes:
    0x01 OPEN   (Gateway -> Worker): new local client connected; payload = UTF-8 peer IP
    0x02 CLOSE  (Bidirectional):     channel closed
    0x03 FRAME  (Bidirectional):     raw corral.v2 binary frame
    0x04 PING   (Worker -> Gateway): worker event-loop liveness heartbeat
    0x05 PONG   (Gateway -> Worker): gateway acknowledgement
    0x06 READY  (Worker -> Gateway): worker ready to serve channels
"""

from __future__ import annotations

import asyncio
import contextlib
import struct

from corral import observe
from corral.remote import protocol
from corral.remote.config import RemoteState
from corral.remote.lan import DEFAULT_LOCAL_PORT
from corral.remote.service import RemoteService
from corral.remote.transport.channel import UNCONFIRMED_TTL, HostChannel

OP_OPEN = 0x01
OP_CLOSE = 0x02
OP_FRAME = 0x03
OP_PING = 0x04
OP_PONG = 0x05
OP_READY = 0x06

_HEADER_STRUCT = struct.Struct("!IB16s")
_MAX_BODY_BYTES = 9 * 1024 * 1024
_HEARTBEAT_INTERVAL = 5.0
_CONNECT_RETRY_SECONDS = 0.25
_CONNECT_RETRY_MAX_SECONDS = 5.0


class BridgeTransport:
    """Drop-in replacement for LocalServer when running behind the Rust gateway."""

    def __init__(
        self,
        service: RemoteService,
        state: RemoteState,
        static_private: bytes,
        *,
        bridge_socket: str,
    ) -> None:
        self.service = service
        self.state = state
        self.static_private = static_private
        self.bridge_socket = bridge_socket
        self.port = state.local_port or DEFAULT_LOCAL_PORT
        self.listen_failed = False
        self._channels: dict[bytes, HostChannel] = {}
        self._watchdogs: dict[bytes, asyncio.Task] = {}

    async def run(self, stop: asyncio.Event) -> None:
        retry = _CONNECT_RETRY_SECONDS
        while not stop.is_set():
            try:
                reader, writer = await asyncio.open_unix_connection(
                    self.bridge_socket,
                    limit=_MAX_BODY_BYTES,
                )
            except OSError as exc:
                self.listen_failed = True
                observe.event("remote_bridge_connect_failed", error=str(exc))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=retry)
                except asyncio.TimeoutError:
                    retry = min(retry * 2, _CONNECT_RETRY_MAX_SECONDS)
                continue

            self.listen_failed = False
            retry = _CONNECT_RETRY_SECONDS
            observe.event("remote_bridge_connected", socket=self.bridge_socket)
            try:
                await self._serve_connection(reader, writer, stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                observe.log_exception("remote.bridge", exc)
            finally:
                self._close_all_channels()
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
            if stop.is_set():
                return
            # Gateway disconnected; wait briefly before reconnecting or exit if parent died.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=retry)

    async def _serve_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        stop: asyncio.Event,
    ) -> None:
        loop = asyncio.get_running_loop()
        outbox: asyncio.Queue[tuple[int, bytes, bytes] | None] = asyncio.Queue(maxsize=1024)

        def _enqueue(op: int, channel_id: bytes, payload: bytes) -> bool:
            if stop.is_set():
                return False
            try:
                loop.call_soon_threadsafe(outbox.put_nowait, (op, channel_id, payload))
                return True
            except Exception:
                return False

        async def _writer_loop() -> None:
            while True:
                item = await outbox.get()
                if item is None:
                    return
                op, cid, payload = item
                body_len = 1 + protocol.CHANNEL_ID_LEN + len(payload)
                writer.write(_HEADER_STRUCT.pack(body_len, op, cid))
                if payload:
                    writer.write(payload)
                await writer.drain()

        async def _heartbeat_loop() -> None:
            while not stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=_HEARTBEAT_INTERVAL)
                if stop.is_set():
                    return
                await outbox.put((OP_PING, protocol.ZERO_CHANNEL, b""))

        writer_task = asyncio.create_task(_writer_loop())
        hb_task = asyncio.create_task(_heartbeat_loop())

        # Announce readiness to the gateway immediately.
        await outbox.put((OP_READY, protocol.ZERO_CHANNEL, b""))

        try:
            while not stop.is_set():
                read_task = asyncio.create_task(self._read_message(reader))
                stop_task = asyncio.create_task(stop.wait())
                done, pending = await asyncio.wait(
                    {read_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await p
                if stop_task in done and stop.is_set():
                    return
                msg = read_task.result()
                if msg is None:
                    return
                op, cid, payload = msg
                if op == OP_OPEN:
                    address = payload.decode("utf-8", "ignore")
                    self._open_channel(cid, address, _enqueue)
                elif op == OP_FRAME:
                    ch = self._channels.get(cid)
                    if ch is not None:
                        try:
                            frame_type, _fcid, fpayload = protocol.decode_frame(payload)
                        except protocol.ProtocolError:
                            self._drop_channel(cid)
                            _enqueue(OP_CLOSE, cid, b"")
                            continue
                        if frame_type in (protocol.FRAME_HELLO, protocol.FRAME_DATA):
                            ch.submit(frame_type, fpayload)
                elif op == OP_CLOSE:
                    self._drop_channel(cid)
                elif op == OP_PONG:
                    pass
        finally:
            hb_task.cancel()
            with contextlib.suppress(asyncio.QueueFull):
                outbox.put_nowait(None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await writer_task

    @staticmethod
    async def _read_message(reader: asyncio.StreamReader) -> tuple[int, bytes, bytes] | None:
        try:
            len_bytes = await reader.readexactly(4)
        except asyncio.IncompleteReadError:
            return None
        (body_len,) = struct.unpack("!I", len_bytes)
        if body_len < 1 + protocol.CHANNEL_ID_LEN or body_len > _MAX_BODY_BYTES:
            return None
        try:
            body = await reader.readexactly(body_len)
        except asyncio.IncompleteReadError:
            return None
        op = body[0]
        cid = body[1 : 1 + protocol.CHANNEL_ID_LEN]
        payload = body[1 + protocol.CHANNEL_ID_LEN :]
        return op, cid, payload

    def _open_channel(self, channel_id: bytes, address: str, enqueue) -> None:
        self._drop_channel(channel_id)

        def _send_frame(frame_type: int, payload: bytes) -> bool:
            raw = protocol.encode_frame(frame_type, channel_id, payload)
            return enqueue(OP_FRAME, channel_id, raw)

        def _close_transport() -> None:
            enqueue(OP_CLOSE, channel_id, b"")

        channel = HostChannel(
            self.service,
            self.static_private,
            channel_id,
            _send_frame,
            address=address,
            close_transport=_close_transport,
        )
        self._channels[channel_id] = channel

        async def _expire_unconfirmed() -> None:
            await asyncio.sleep(UNCONFIRMED_TTL)
            if not channel.ready:
                observe.event("remote_channel_unconfirmed_expired", transport="bridge", address=address)
                self._drop_channel(channel_id)
                enqueue(OP_CLOSE, channel_id, b"")

        self._watchdogs[channel_id] = asyncio.create_task(_expire_unconfirmed())

    def _drop_channel(self, channel_id: bytes) -> None:
        wd = self._watchdogs.pop(channel_id, None)
        if wd is not None:
            wd.cancel()
        ch = self._channels.pop(channel_id, None)
        if ch is not None:
            ch.close()

    def _close_all_channels(self) -> None:
        for cid in list(self._channels.keys()):
            self._drop_channel(cid)
