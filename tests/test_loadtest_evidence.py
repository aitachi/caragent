import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "loadtest/evidence_20261209"


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        for pattern in ("*.db", "*_metrics.json", "server_audit.jsonl"):
            for source in BASE.glob(pattern):
                shutil.copyfile(source, self.folder / source.name)

    def verify(self, marker, code):
        result = subprocess.run([sys.executable, "loadtest/verify_evidence.py", self.folder],
                                cwd=ROOT, stdout=subprocess.PIPE)
        self.assertIn(marker.encode(), result.stdout)
        self.assertEqual(result.returncode, code)

    def change(self, sql):
        conn = sqlite3.connect(self.folder / "server_state.db")
        try:
            with conn:
                conn.execute(sql)
        finally:
            conn.close()

    def test_archive(self):
        self.verify("sessions with multiple runs: 0", 0)

    def test_duplicate_event(self):
        self.change("insert into events(run_id,type,payload_json,ts) "
                    "select run_id,type,payload_json,ts from events where type='run.started' limit 1")
        self.verify("FAIL INV3", 1)

    def test_missing_event(self):
        self.change("delete from events where id=(select min(id) from events where type='run.finished')")
        self.verify("FAIL INV3", 1)

    def test_owner_mismatch(self):
        self.change("update sessions set user='wrong' where id=(select min(id) from sessions)")
        self.verify("FAIL INV4", 1)

    def test_request_replaced_without_changing_totals(self):
        self.change("update runs set request_id='unrelated' where id=(select min(id) from runs)")
        self.verify("FAIL INV5", 1)

    def test_missing_scheduled_replay(self):
        path = self.folder / "wen02_metrics.json"
        data = json.loads(path.read_text(encoding="utf8"))
        next(u for u in data["users"] if u.get("dup"))["dup"] = None
        path.write_text(json.dumps(data), encoding="utf8")
        self.verify("FAIL scheduled_replay_and_second", 1)

    def test_inconsistent_finished_payload(self):
        self.change("update events set payload_json='{}' where type='run.finished'")
        self.verify("FAIL INV3", 1)

    def test_wrong_rejection_reason(self):
        self.change("update events set payload_json='{}' where type='run.rejected'")
        self.verify("FAIL INV3", 1)
