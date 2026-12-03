"""Tests for Corral's strictly read-only quota RPCs and QuotaHub."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import unittest
from unittest import mock

from corral.remote import protocol
from corral.remote.quotas import QuotaHub, fetch_subswap_quotas
from corral.remote.service import _HANDLERS, _READONLY_METHODS, Connection, RemoteService


class _MinimalHub:
    def __init__(self) -> None:
        self._on_event = None

    def runtimes(self) -> list[dict]:
        return []

    def watch_sessions(self) -> None:
        pass

    def unwatch_sessions(self) -> None:
        pass

    def unwatch_layout(self) -> None:
        pass

    def unwatch_screen(self, _key: str) -> None:
        pass

    def terminal_detach(self, _key: str, _viewer: str) -> None:
        pass

    def unwatch_conversation(self, _key: str) -> None:
        pass


def _sample_snapshot(used: int = 20) -> dict:
    return {
        "schema_version": 1,
        "generated_at": "2026-11-26T09:10:00Z",
        "daemon_running": True,
        "stale_after_ms": 300000,
        "auto_swap": {"enabled": True, "threshold": 0.99},
        "warn_pct": 90.0,
        "exhausted_pct": 100.0,
        "provider_order": ["claude"],
        "accounts": [
            {
                "id": "acc-1",
                "provider": "claude",
                "provider_display_name": "Claude",
                "display_label": "user@example.com",
                "active": True,
                "billing": "subscription",
                "manual_only": False,
                "fetch_state": "ready",
                "cached_at": "2026-11-26T09:09:50Z",
                "quotas": [
                    {
                        "provider": "claude",
                        "account_id": "acc-1",
                        "window": "five_hour",
                        "used": used,
                        "limit": 100,
                        "reset_at": "2026-11-26T14:00:00Z",
                        "status": "ok",
                    }
                ],
            }
        ],
    }


def _send_and_collect(service: RemoteService, conn: Connection, method: str, params: dict | None = None) -> dict:
    replies: list[dict] = []
    msg = {"t": "req", "id": 1, "m": method, "p": params or {}}
    service.handle(conn, msg, reply=replies.append)
    assert replies
    return replies[-1]


class QuotaFetchTests(unittest.TestCase):
    def test_missing_subswap_starts_with_pending_without_blocking(self) -> None:
        with (
            mock.patch("corral.remote.quotas.find_subswap_binary", return_value=None),
            mock.patch("corral.remote.quotas.ensure_dependency") as ensure,
        ):
            res = fetch_subswap_quotas(refresh=False)
        self.assertFalse(res["available"])
        self.assertTrue(res["pending"])
        self.assertEqual(res["reason"], "dependency_repairing")
        ensure.assert_not_called()

    def test_refresh_repairs_missing_dependency_and_uses_verified_path(self) -> None:
        repaired_path = "/tmp/corral-managed/subswap"
        with (
            mock.patch("corral.remote.quotas.find_subswap_binary", return_value=None),
            mock.patch(
                "corral.remote.quotas.ensure_dependency",
                return_value={"ok": True, "path": repaired_path, "repaired": True},
            ) as ensure,
            mock.patch(
                "corral.remote.quotas.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(_sample_snapshot()), ""),
            ) as run,
        ):
            res = fetch_subswap_quotas(refresh=True)
        self.assertTrue(res["available"])
        ensure.assert_called_once_with("subswap")
        self.assertEqual(run.call_args.args[0][0], repaired_path)

    def test_refresh_reports_automatic_repair_failure(self) -> None:
        with (
            mock.patch("corral.remote.quotas.find_subswap_binary", return_value=None),
            mock.patch(
                "corral.remote.quotas.ensure_dependency",
                return_value={"ok": False, "path": None, "issue": "download_failed: offline"},
            ),
        ):
            res = fetch_subswap_quotas(refresh=True)
        self.assertFalse(res["available"])
        self.assertEqual(res["error"], "download_failed: offline")

    def test_old_cli_without_refresh_falls_back_to_plain_status(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args, **_kwargs):
            calls.append(list(args))
            if "--refresh" in args:
                return subprocess.CompletedProcess(
                    args, 2, stdout="", stderr="error: unexpected argument '--refresh' found"
                )
            return subprocess.CompletedProcess(
                args, 0, stdout=json.dumps(_sample_snapshot(35)), stderr=""
            )

        with (
            mock.patch("corral.remote.quotas.find_subswap_binary", return_value="/usr/local/bin/subswap"),
            mock.patch("corral.remote.quotas.subprocess.run", side_effect=fake_run),
        ):
            res = fetch_subswap_quotas(refresh=True)

        self.assertTrue(res["available"])
        self.assertEqual(res["snapshot"]["accounts"][0]["quotas"][0]["used"], 35)
        self.assertEqual(len(calls), 2)
        self.assertIn("--refresh", calls[0])
        self.assertNotIn("--refresh", calls[1])


class QuotaHubAndServiceTests(unittest.TestCase):
    def test_pending_dependency_repairs_once_in_background_and_pushes_snapshot(self) -> None:
        repair_started = threading.Event()
        release_repair = threading.Event()
        pushed = threading.Event()
        calls: list[bool] = []
        events: list[dict] = []

        def fetcher(refresh: bool) -> dict:
            calls.append(refresh)
            if not refresh:
                return {"available": False, "pending": True, "reason": "dependency_repairing"}
            repair_started.set()
            release_repair.wait(timeout=3)
            return {"available": True, "snapshot": _sample_snapshot(), "fetched_at": time.time()}

        def on_event(_channel: str, payload: dict) -> None:
            events.append(payload)
            pushed.set()

        hub = QuotaHub(fetcher=fetcher, on_event=on_event)
        try:
            start = time.monotonic()
            first = hub.fast_snapshot()
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertTrue(first["pending"])
            self.assertTrue(repair_started.wait(timeout=1))
            for _ in range(5):
                self.assertTrue(hub.fast_snapshot()["pending"])
            self.assertEqual(calls.count(True), 1)
            release_repair.set()
            self.assertTrue(pushed.wait(timeout=2))
            self.assertTrue(events[-1]["available"])
            self.assertTrue(hub.fast_snapshot()["available"])
        finally:
            release_repair.set()
            hub.stop()

    def test_plain_remote_snapshot_starts_automatic_repair_without_blocking(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def fetcher(refresh: bool) -> dict:
            if not refresh:
                return {"available": False, "pending": True, "reason": "dependency_repairing"}
            started.set()
            release.wait(timeout=2)
            return {"available": True, "snapshot": _sample_snapshot(), "fetched_at": time.time()}

        hub = QuotaHub(fetcher=fetcher)
        service = RemoteService(_MinimalHub(), quotas=hub)  # type: ignore[arg-type]
        conn = Connection("pk-pending", lambda _msg: None)
        conn.paired = True
        conn.access = "readonly"
        try:
            with (
                mock.patch.object(service, "is_known_device", return_value=True),
                mock.patch.object(service, "device_access", return_value="readonly"),
            ):
                before = time.monotonic()
                reply = _send_and_collect(service, conn, protocol.M_QUOTAS_SNAPSHOT, {"refresh": False})
                self.assertLess(time.monotonic() - before, 0.5)
                self.assertTrue(reply["d"]["pending"])
                self.assertTrue(started.wait(timeout=1))
        finally:
            release.set()
            service.stop()

    def test_readonly_capability_and_no_write_rpc(self) -> None:
        events: list[tuple[str, dict]] = []
        hub = QuotaHub(
            poll_interval=60.0,
            fetcher=lambda _refresh: {
                "available": True,
                "snapshot": _sample_snapshot(22),
                "fetched_at": time.time(),
            },
        )
        service = RemoteService(_MinimalHub(), quotas=hub)  # type: ignore[arg-type]
        try:
            conn = Connection("pk-readonly", lambda msg: events.append(("reply", msg)))
            conn.paired = True
            conn.access = "readonly"

            with (
                mock.patch.object(service, "is_known_device", return_value=True),
                mock.patch.object(service, "device_access", return_value="readonly"),
            ):
                hello = _send_and_collect(service, conn, protocol.M_HELLO, {"name": "iPhone"})
                self.assertTrue(hello["ok"], hello)
                self.assertTrue(hello["d"]["capabilities"][protocol.CAPABILITY_QUOTAS])

                for m in (protocol.M_QUOTAS_SNAPSHOT, protocol.M_QUOTAS_WATCH, protocol.M_QUOTAS_UNWATCH):
                    self.assertIn(m, _READONLY_METHODS)
                snap = _send_and_collect(service, conn, protocol.M_QUOTAS_SNAPSHOT, {"refresh": False})
                self.assertTrue(snap["ok"], snap)
                self.assertEqual(snap["d"]["snapshot"]["accounts"][0]["quotas"][0]["used"], 22)

                watched = _send_and_collect(service, conn, protocol.M_QUOTAS_WATCH, {})
                self.assertTrue(watched["ok"], watched)
                self.assertTrue(watched["d"]["available"])
                unwatched = _send_and_collect(service, conn, protocol.M_QUOTAS_UNWATCH, {})
                self.assertTrue(unwatched["ok"], unwatched)

            for key in _HANDLERS:
                self.assertNotIn("swap", key.lower())
        finally:
            service.stop()

    def test_snapshot_coalescing_and_watch_push_lifecycle(self) -> None:
        events: list[tuple[str, dict]] = []
        values = iter([20, 20, 45])
        gate = threading.Event()
        calls = 0

        def fetcher(refresh: bool) -> dict:
            nonlocal calls
            calls += 1
            if calls == 1 and refresh:
                gate.wait(timeout=1.0)
            used = next(values, 45)
            return {"available": True, "snapshot": _sample_snapshot(used), "fetched_at": time.time()}

        hub = QuotaHub(
            on_event=lambda ch, data: events.append((ch, data)),
            poll_interval=0.06,
            fetcher=fetcher,
        )
        try:
            # Concurrent snapshot requests coalesce onto a single fetcher run.
            results: list[dict] = []
            t1 = threading.Thread(target=lambda: results.append(hub.snapshot(refresh=True)))
            t2 = threading.Thread(target=lambda: results.append(hub.snapshot(refresh=False)))
            t1.start()
            time.sleep(0.02)
            t2.start()
            gate.set()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)
            self.assertEqual(calls, 1)
            self.assertEqual(len(results), 2)

            # Watch returns cached, skips unchanged poll, then emits when snapshot changes.
            initial = hub.watch()
            self.assertTrue(initial["available"])
            deadline = time.monotonic() + 1.5
            while not events and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], protocol.CH_QUOTAS)
            self.assertEqual(events[0][1]["snapshot"]["accounts"][0]["quotas"][0]["used"], 45)

            hub.unwatch()
            count_after_unwatch = calls
            time.sleep(0.18)
            # Polling stops cleanly once watchers drop to zero.
            self.assertEqual(calls, count_after_unwatch)
        finally:
            hub.stop()

    def test_suspend_and_resume_keep_watchers_and_push_without_rewatch(self) -> None:
        calls: list[bool] = []
        pushed = threading.Event()

        def fetcher(refresh: bool) -> dict:
            calls.append(refresh)
            return {"available": True, "snapshot": _sample_snapshot(41), "fetched_at": time.time()}

        hub = QuotaHub(
            fetcher=fetcher,
            on_event=lambda _channel, _payload: pushed.set(),
            poll_interval=0.05,
            fast_ttl=0.0,
            refresh_cooldown=0.0,
        )
        try:
            hub.watch_subscribe()
            thread = hub._poll_thread
            self.assertIsNotNone(thread)
            self.assertTrue(thread.is_alive())

            hub.suspend()
            self.assertEqual(hub._watchers, 1)
            time.sleep(0.12)
            before = len(calls)
            time.sleep(0.15)
            self.assertEqual(len(calls), before, "suspended polling must not run")

            pushed.clear()
            self.assertTrue(hub.resume())
            self.assertFalse(hub._suspended)
            self.assertIs(hub._poll_thread, thread, "the parked poll thread is reused")
            self.assertTrue(pushed.wait(timeout=2.0), "resume pushes a fresh snapshot")
            self.assertTrue(calls[-1])
            self.assertFalse(hub.resume(), "resume is idempotent")
        finally:
            hub.stop()
        self.assertFalse(thread.is_alive())

    def test_resume_during_an_inflight_refresh_still_pushes_a_fresh_run(self) -> None:
        calls: list[bool] = []
        pushes: list[dict] = []
        started = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()

        def fetcher(refresh: bool) -> dict:
            calls.append(refresh)
            if refresh and len(calls) >= 1:
                if not started.is_set():
                    started.set()
                    release_first.wait(timeout=2.0)
                else:
                    release_second.wait(timeout=2.0)
            return {"available": True, "snapshot": _sample_snapshot(63), "fetched_at": time.time()}

        hub = QuotaHub(
            fetcher=fetcher,
            on_event=lambda _channel, payload: pushes.append(payload),
            poll_interval=0.05,
            fast_ttl=0.0,
            refresh_cooldown=0.0,
        )
        try:
            hub.watch_subscribe()
            hub.trigger_background_refresh(prev_payload=None)
            self.assertTrue(started.wait(timeout=2.0))
            hub.suspend()
            self.assertTrue(hub.resume(), "re-enable while the refresh is in flight")
            release_first.set()
            deadline = time.monotonic() + 2.0
            while calls.count(True) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(calls.count(True), 2, "the deferred refresh runs")
            release_second.set()
            deadline = time.monotonic() + 2.0
            while not pushes and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pushes)
        finally:
            release_first.set()
            release_second.set()
            hub.stop()

    def test_capability_toggle_cycle_keeps_quota_subscriptions(self) -> None:
        calls: list[bool] = []

        def fetcher(refresh: bool) -> dict:
            calls.append(refresh)
            return {"available": True, "snapshot": _sample_snapshot(52), "fetched_at": time.time()}

        service = RemoteService(_MinimalHub())  # type: ignore[arg-type]
        service.quotas._fetcher = fetcher
        service.quotas._poll_interval = 0.05
        events: list[dict] = []
        conn = Connection("pk-quota-toggle", events.append)
        conn.paired = True
        conn.access = "readonly"
        capabilities = {"subswap": {"version": "1", "namespaces": ["subswap"]}}
        try:
            with (
                mock.patch.object(service, "is_known_device", return_value=True),
                mock.patch.object(service, "device_access", return_value="readonly"),
                mock.patch.object(service, "_remote_plugin_capabilities", side_effect=lambda: capabilities),
            ):
                watched = _send_and_collect(service, conn, protocol.M_QUOTAS_WATCH, {})
                self.assertTrue(watched["ok"], watched)
                self.assertEqual(service.quotas._watchers, 1)
                thread = service.quotas._poll_thread
                self.assertIsNotNone(thread)
                self.assertTrue(thread.is_alive())

                service._broadcast_plugin_capabilities({})
                self.assertTrue(service.quotas._suspended)
                self.assertEqual(service.quotas._watchers, 1)
                self.assertIn(protocol.CH_QUOTAS, service._subscribers)
                time.sleep(0.1)  # let any in-flight fetch started before the pause finish
                before = len(calls)
                time.sleep(0.16)
                self.assertEqual(len(calls), before, "disabled subswap pauses polling")

                events.clear()
                service._broadcast_plugin_capabilities(capabilities)
                self.assertFalse(service.quotas._suspended)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if any(
                        item.get("t") == "evt" and item.get("c") == protocol.CH_QUOTAS
                        for item in events
                    ):
                        break
                    time.sleep(0.02)
                pushed = [
                    item for item in events
                    if item.get("t") == "evt" and item.get("c") == protocol.CH_QUOTAS
                ]
                self.assertTrue(pushed, "re-enabling pushes a snapshot without a re-watch")
                self.assertTrue(pushed[-1]["d"]["available"])
                self.assertEqual(service.quotas._watchers, 1)
                self.assertIs(service.quotas._poll_thread, thread, "no extra poll thread")
        finally:
            service.stop()
        self.assertFalse(thread.is_alive())

    def test_watch_returns_fast_snapshot_immediately_and_pushes_background_refresh(self) -> None:
        pushed: list[dict] = []
        pushed_evt = threading.Event()
        refresh_gate = threading.Event()
        calls: list[bool] = []

        def fetcher(refresh: bool) -> dict:
            calls.append(refresh)
            if refresh:
                refresh_gate.wait(timeout=2.0)
                return {"available": True, "snapshot": _sample_snapshot(77), "fetched_at": time.time()}
            return {"available": True, "snapshot": _sample_snapshot(20), "fetched_at": time.time()}

        hub = QuotaHub(poll_interval=60.0, fast_ttl=0.0, refresh_cooldown=0.0, fetcher=fetcher)
        service = RemoteService(_MinimalHub(), quotas=hub)  # type: ignore[arg-type]
        try:
            def on_emit(msg: dict) -> None:
                if msg.get("t") == "evt" and msg.get("c") == protocol.CH_QUOTAS:
                    pushed.append(msg["d"])
                    pushed_evt.set()

            conn = Connection("pk-swr", on_emit)
            conn.paired = True
            conn.access = "readonly"

            with (
                mock.patch.object(service, "is_known_device", return_value=True),
                mock.patch.object(service, "device_access", return_value="readonly"),
            ):
                # Phase 1: returns fast local snapshot immediately (never pending=True, never blocks on refresh).
                t0 = time.monotonic()
                reply = _send_and_collect(service, conn, protocol.M_QUOTAS_WATCH, {})
                elapsed = time.monotonic() - t0
                self.assertTrue(reply["ok"], reply)
                self.assertLess(elapsed, 0.5)
                self.assertNotIn("pending", reply["d"])
                self.assertEqual(reply["d"]["snapshot"]["accounts"][0]["quotas"][0]["used"], 20)

                # Phase 2: release background refresh and verify push arrives on CH_QUOTAS.
                refresh_gate.set()
                self.assertTrue(pushed_evt.wait(timeout=2.0))
                self.assertEqual(pushed[-1]["snapshot"]["accounts"][0]["quotas"][0]["used"], 77)
                self.assertEqual(calls, [False, True])
        finally:
            refresh_gate.set()
            service.stop()

    def test_manual_refresh_snapshot_runs_off_receive_thread(self) -> None:
        gate = threading.Event()
        replied = threading.Event()
        replies: list[dict] = []

        def fetcher(refresh: bool) -> dict:
            if refresh:
                gate.wait(timeout=2.0)
            return {"available": True, "snapshot": _sample_snapshot(61), "fetched_at": time.time()}

        hub = QuotaHub(poll_interval=60.0, fetcher=fetcher)
        service = RemoteService(_MinimalHub(), quotas=hub)  # type: ignore[arg-type]
        try:
            conn = Connection("pk-async-refresh", lambda _msg: None)
            conn.paired = True
            conn.access = "readonly"

            with (
                mock.patch.object(service, "is_known_device", return_value=True),
                mock.patch.object(service, "device_access", return_value="readonly"),
            ):
                def on_reply(msg: dict) -> None:
                    replies.append(msg)
                    replied.set()

                t0 = time.monotonic()
                service.handle(
                    conn,
                    {"t": "req", "id": 9, "m": protocol.M_QUOTAS_SNAPSHOT, "p": {"refresh": True}},
                    reply=on_reply,
                )
                # handle() returns immediately without blocking the receive loop.
                self.assertLess(time.monotonic() - t0, 0.3)
                self.assertFalse(replied.is_set())

                gate.set()
                self.assertTrue(replied.wait(timeout=2.0))
                self.assertTrue(replies[0]["ok"], replies[0])
                self.assertEqual(replies[0]["d"]["snapshot"]["accounts"][0]["quotas"][0]["used"], 61)
        finally:
            gate.set()
            service.stop()

    def test_subswap_plugin_gates_quotas_capability_and_rpc(self) -> None:
        import os
        import tempfile
        from pathlib import Path

        from corral import plugins

        subswap_src = Path(__file__).resolve().parents[1] / "plugins" / "subswap"
        self.assertTrue((subswap_src / "plugin.json").is_file())

        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp) / "xdg"
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
                service = RemoteService(_MinimalHub())  # type: ignore[arg-type]
                events: list[dict] = []
                conn = Connection("pk-subswap-gate", events.append)
                conn.paired = True
                conn.access = "full"
                service._connections.add(conn)
                try:
                    with (
                        mock.patch.object(service, "is_known_device", return_value=True),
                        mock.patch.object(service, "device_access", return_value="full"),
                    ):
                        # Uninstalled: quotas capability is False and RPC returns plugin_disabled.
                        self.assertFalse(service._subswap_plugin_enabled())
                        res = _send_and_collect(service, conn, protocol.M_QUOTAS_SNAPSHOT, {})
                        self.assertTrue(res["ok"])
                        self.assertFalse(res["d"]["available"])
                        self.assertEqual(res["d"]["reason"], "plugin_disabled")

                        # Install official subswap plugin -> quotas capability becomes True.
                        plugins.install_plugin(
                            str(subswap_src), editable=True, sync_skills=False, ensure_dependencies=False
                        )
                        self.assertTrue(service._subswap_plugin_enabled())
                        self.assertIn("subswap", service._remote_plugin_capabilities())

                        # Disable via plugin.set_enabled -> CH_CAPABILITIES broadcasts quotas=False.
                        toggle = _send_and_collect(
                            service, conn, protocol.M_PLUGIN_SET_ENABLED, {"name": "subswap", "enabled": False}
                        )
                        self.assertTrue(toggle["ok"], toggle)
                        cap_events = [
                            e for e in events if e.get("t") == "evt" and e.get("c") == protocol.CH_CAPABILITIES
                        ]
                        self.assertTrue(cap_events)
                        last_caps = cap_events[-1]["d"]["capabilities"]
                        self.assertFalse(last_caps[protocol.CAPABILITY_QUOTAS])
                        self.assertNotIn("subswap", last_caps["plugins"])
                finally:
                    service.stop()
