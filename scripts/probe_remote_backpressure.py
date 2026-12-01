#!/usr/bin/env python3
"""Reproduce a stalled remote lane on real WebSocket sockets and check recovery.

The unit suite fakes the socket, so it cannot show that a peer that stops
reading produces a retired lane instead of a false success. This probe pauses
the peer's reads during a full-frame send with test-sized deadlines, then
asserts that the lane is reset, the shared transport budget returns to zero, and
a replacement lane on the same budget still delivers.

Run from the checkout: python3 scripts/probe_remote_backpressure.py
Exit code 0 means the stalled send retired its socket and the budget recovered.
"""

from __future__ import annotations

import asyncio
import os
from unittest import mock

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from corral.remote.transport import writer as writer_mod

SEND_STALL_SECONDS = 0.2
SEND_POLL_SECONDS = 0.02
CLOSE_TIMEOUT_SECONDS = 0.2
SETTLE_TIMEOUT_SECONDS = 3.0


async def main() -> None:
    loop = asyncio.get_running_loop()
    accepted: list[asyncio.Future] = [loop.create_future(), loop.create_future()]
    hold = asyncio.Event()

    async def handle(ws) -> None:
        pending = next((f for f in accepted if not f.done()), None)
        if pending is not None:
            pending.set_result(ws)
        await hold.wait()

    writer_mod._SEND_STALL_SECONDS = SEND_STALL_SECONDS
    writer_mod._SEND_POLL_SECONDS = SEND_POLL_SECONDS
    writer_mod._SEND_CLOSE_TIMEOUT = CLOSE_TIMEOUT_SECONDS
    server = await serve(handle, "127.0.0.1", 0, compression=None, write_limit=1024,
                         close_timeout=CLOSE_TIMEOUT_SECONDS)
    port = server.sockets[0].getsockname()[1]
    client = await connect(f"ws://127.0.0.1:{port}", compression=None, max_size=None,
                           ping_interval=None, close_timeout=CLOSE_TIMEOUT_SECONDS)
    replacement = None
    try:
        client.transport.pause_reading()
        socket = await asyncio.wait_for(accepted[0], SETTLE_TIMEOUT_SECONDS)
        reset = asyncio.Event()
        budget = writer_mod.LaneBudget(max_bytes=writer_mod.MAX_FRAME_BYTES, max_frames=1)
        lane = writer_mod.LaneWriter(loop, socket, budget=budget, on_lane_reset=lambda _: reset.set())
        if not lane.submit(os.urandom(writer_mod.MAX_FRAME_BYTES), b"probe"):
            raise RuntimeError("fixture frame was not admitted")
        with lane._lock:
            outcome = lane._pending[b"probe"][0].outcome
        await asyncio.wait_for(reset.wait(), SETTLE_TIMEOUT_SECONDS)

        async def drained() -> None:
            while budget.pending_frames:
                await asyncio.sleep(0.005)

        await asyncio.wait_for(drained(), SETTLE_TIMEOUT_SECONDS)
        try:
            outcome.result(timeout=0)
        except writer_mod.DestinationReset:
            pass
        else:
            raise RuntimeError("timed-out send was falsely marked successful")

        replacement = await connect(f"ws://127.0.0.1:{port}", compression=None, max_size=None,
                                    ping_interval=None, close_timeout=CLOSE_TIMEOUT_SECONDS)
        next_socket = await asyncio.wait_for(accepted[1], SETTLE_TIMEOUT_SECONDS)
        next_lane = writer_mod.LaneWriter(loop, next_socket, budget=budget)
        if not next_lane.submit(b"healthy", b"next"):
            raise RuntimeError("fresh lane refused after a stalled send")
        reply = await asyncio.wait_for(replacement.recv(), SETTLE_TIMEOUT_SECONDS)
        if reply != b"healthy":
            raise RuntimeError("fresh lane returned unexpected payload")
        await asyncio.wait_for(drained(), SETTLE_TIMEOUT_SECONDS)
        print("real WebSocket backpressure: stalled socket retired; outcome reset; "
              "shared budget reclaimed; replacement delivered")
    finally:
        client.transport.resume_reading()
        await client.close()
        if replacement is not None:
            await replacement.close()
        hold.set()
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    with mock.patch.object(writer_mod.observe, "event"):
        asyncio.run(main())
