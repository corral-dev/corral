"""Regression tests for stale-while-revalidate locking in model_switch."""

from __future__ import annotations

import concurrent.futures
import threading
import time
import unittest
from unittest import mock

from corral.remote import model_switch


class _StubAdapter(model_switch.RuntimeModelAdapter):
    runtime_id = "antigravity"
    executable = "agy"
    supports_model_switch = True
    supports_effort_switch = True
    use_disk_cache = False

    def __init__(self, fresh_models: list[dict]) -> None:
        self._fresh_models = fresh_models
        self.discover_calls = 0
        self.refresh_started = threading.Event()
        self.allow_finish = threading.Event()
        self.refresh_done = threading.Event()

    def discover(self) -> list[dict]:
        self.discover_calls += 1
        self.refresh_started.set()
        self.allow_finish.wait(timeout=5.0)
        self.refresh_done.set()
        return list(self._fresh_models)


class ModelSwitchCacheLockTests(unittest.TestCase):
    def tearDown(self) -> None:
        model_switch.clear_catalog_cache()

    def test_expired_catalog_triggers_async_refresh_without_deadlock(self) -> None:
        stale = [{"id": "old-model", "label": "Old", "efforts": ["medium"]}]
        fresh = [{"id": "new-model", "label": "New", "efforts": ["medium", "high"]}]
        stub = _StubAdapter(fresh)

        with mock.patch.dict(model_switch._ADAPTERS, {"antigravity": stub}):
            model_switch.clear_catalog_cache()
            with model_switch._catalog_lock:
                model_switch._catalog_cache["antigravity"] = (
                    time.time() - model_switch._CATALOG_TTL_SEC - 10.0,
                    list(stale),
                )

            # Previously self-deadlocked because _get_catalog called
            # _refresh_runtime_async while still holding non-reentrant _catalog_lock.
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(model_switch._get_catalog, "antigravity", allow_blocking=False)
                    for _ in range(4)
                ]
                results = [fut.result(timeout=3.0) for fut in futs]

            for result in results:
                self.assertEqual([m["id"] for m in result], ["old-model"])

            self.assertTrue(stub.refresh_started.wait(timeout=3.0))
            stub.allow_finish.set()
            self.assertTrue(stub.refresh_done.wait(timeout=3.0))

            # Wait briefly for worker thread to write updated cache.
            deadline = time.time() + 3.0
            updated = []
            while time.time() < deadline:
                updated = model_switch._get_catalog("antigravity", allow_blocking=False)
                if updated and updated[0]["id"] == "new-model":
                    break
                time.sleep(0.02)

            self.assertEqual([m["id"] for m in updated], ["new-model"])
            self.assertEqual(stub.discover_calls, 1)


if __name__ == "__main__":
    unittest.main()
