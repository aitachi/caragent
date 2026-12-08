import concurrent.futures
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from miniagent.store import Store


class AdmissionTests(unittest.TestCase):
    def test_duplicate_request_across_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            stores = [Store(os.path.join(tmp, "runs.db")) for _ in range(8)]
            try:
                barrier = threading.Barrier(len(stores))
                def submit(i):
                    barrier.wait()
                    return stores[i].create_run(str(i), "", "request", "user", tmp, "work")
                with concurrent.futures.ThreadPoolExecutor(len(stores)) as pool:
                    results = list(pool.map(submit, range(len(stores))))
                self.assertEqual(sum(kind == "created" for kind, _ in results), 1)
                self.assertEqual(len({row["id"] for _, row in results}), 1)
            finally:
                for store in stores:
                    store.close()

    def test_equal_clock_ticks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(os.path.join(tmp, "runs.db"))
            try:
                with patch("miniagent.store.time.time", return_value=1234):
                    for rid in ("first", "second"):
                        store.create_run(rid, "session", "", "user", tmp, "work")
                self.assertIsNone(store.active_run_of_session("session", before_run_id="first"))
                self.assertEqual(store.active_run_of_session("session", before_run_id="second")["id"], "first")
                self.assertEqual(len(store.active_runs_of_user("user", before_run_id="second")), 1)
            finally:
                store.close()
