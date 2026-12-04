"""Tests for the two-process native Rust gateway, UDS bridge, upgrade lock, and memory-pressure trim."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from corral.remote import config as remote_config
from corral.remote import protocol
from corral.remote.transport import bridge as bridge_mod


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class UpgradeLockTests(unittest.TestCase):
    def test_upgrade_lock_round_trip_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"CORRAL_STATE_DIR": tmp}):
                self.assertFalse(remote_config.is_upgrade_in_progress())
                remote_config.write_upgrade_lock()
                self.assertTrue(remote_config.is_upgrade_in_progress())
                # Expired lock is automatically cleared
                self.assertFalse(remote_config.is_upgrade_in_progress(max_age_seconds=0.0))
                self.assertFalse(remote_config.upgrade_lock_path().exists())


class BridgeProtocolTests(unittest.TestCase):
    def test_bridge_header_packing_matches_gateway_wire_format(self) -> None:
        cid = b"\xab" * 16
        payload = b"hello"
        packed = bridge_mod._HEADER_STRUCT.pack(1 + 16 + len(payload), bridge_mod.OP_FRAME, cid)
        body_len, op, out_cid = struct.unpack("!IB16s", packed)
        self.assertEqual(body_len, 22)
        self.assertEqual(op, bridge_mod.OP_FRAME)
        self.assertEqual(out_cid, cid)


class NativeGatewayIntegrationTests(unittest.TestCase):
    def test_native_gateway_healthz_and_native_frame_ping_pong(self) -> None:
        try:
            from corral import _native
        except ImportError:
            self.skipTest("_native extension not built")
        run_gateway = getattr(_native, "run_gateway", None)
        if run_gateway is None:
            self.skipTest("run_gateway not present in current _native build")

        import websockets

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(Path(tmp) / "bridge.sock")
            port = _free_port()
            # Run gateway in a subprocess so SIGTERM cleanly stops it at test end.
            import subprocess
            import sys

            code = (
                "from corral import _native; "
                f"_native.run_gateway('127.0.0.1', {port}, {sock_path!r}, '1.0.16-test', [], 15)"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", code],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                # Wait for /healthz
                deadline = time.monotonic() + 8.0
                health_before = None
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as s:
                            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
                            raw = s.recv(4096).decode("utf-8", "ignore")
                            if "\r\n\r\n" in raw:
                                health_before = json.loads(raw.split("\r\n\r\n", 1)[1])
                                break
                    except OSError:
                        time.sleep(0.05)
                self.assertIsNotNone(health_before)
                self.assertTrue(health_before["ok"])
                self.assertFalse(health_before["worker_ready"])
                self.assertEqual(health_before["version"], "1.0.16-test")

                # Connect a mock worker over UDS and test WebSocket + native FRAME_PING
                async def _exercise() -> None:
                    reader, writer = await asyncio.open_unix_connection(sock_path)
                    try:
                        writer.write(bridge_mod._HEADER_STRUCT.pack(17, bridge_mod.OP_READY, protocol.ZERO_CHANNEL))
                        await writer.drain()
                        await asyncio.sleep(0.1)

                        # Verify /healthz now reports worker_ready: true
                        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as s:
                            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
                            raw = s.recv(4096).decode("utf-8", "ignore")
                            health_after = json.loads(raw.split("\r\n\r\n", 1)[1])
                        self.assertTrue(health_after["worker_ready"])

                        # Connect WebSocket client; verify FRAME_DEVICE_OPEN and native FRAME_PING -> FRAME_PONG
                        async with websockets.connect(
                            f"ws://127.0.0.1:{port}",
                            subprotocols=[protocol.SUBPROTOCOL],
                        ) as ws:
                            open_raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                            ftype, cid, _ = protocol.decode_frame(open_raw)
                            self.assertEqual(ftype, protocol.FRAME_DEVICE_OPEN)

                            # Native Rust ping/pong works even while mock worker does NOT read/reply
                            ping = protocol.encode_frame(protocol.FRAME_PING, cid, b"")
                            await ws.send(ping)
                            pong_raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                            p_type, p_cid, _ = protocol.decode_frame(pong_raw)
                            self.assertEqual(p_type, protocol.FRAME_PONG)
                            self.assertEqual(p_cid, cid)
                    finally:
                        writer.close()
                        await writer.wait_closed()

                asyncio.run(_exercise())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
