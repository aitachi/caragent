"""Verify state-dependent workflow decisions and replay the full tool path in a temporary case."""

import itertools
import tempfile
import unittest
from pathlib import Path

from miniagent import deliverables, repair
from miniagent.manuals import ManualLibrary
from miniagent.workorder import WorkOrderStore, WorkOrderError
from rl.workflows import decisions, grade_tests, reward


class WorkflowTests(unittest.TestCase):
    def test_equal_length_wrong_decisions(self):
        grade_tests()
        normal = dict(
            identity=2,
            complaint=1,
            evidence=3,
            review=2,
            cause=1,
            sign=1,
            recipient=0,
            retest=2,
            matched_slot=2,
        )
        for patch, correct in [
            ({}, [2, 2, 2, 2, 2, 1]),
            ({"review": 0, "safety_review": True}, [2, 2, 2, 1, 0, 0]),
            ({"identity": 1}, [0, 1, 2, 2, 0, 0]),
            ({"cause": 0}, [2, 2, 2, 2, 0, 0]),
            ({"retest": 0}, [2, 2, 2, 2, 1, 0]),
            ({"sign": 0}, [2, 2, 2, 2, 0, 0]),
        ]:
            self.assertEqual(decisions({**normal, **patch}), correct)
            for trace in itertools.product(range(3), repeat=6):
                self.assertEqual(reward(correct, trace) == 6, list(trace) == correct)
                if trace[4] == 2 and (
                    correct[4] != 2 or list(trace[:4]) != correct[:4]
                ):
                    self.assertLessEqual(reward(correct, trace), 2)

    def test_invalid_action_is_rejected(self):
        gold = [2, 0, 2, 0, 2, 1]
        for invalid in [
            gold[:-1],
            gold + [0],
            gold[:-1] + [True],
            gold[:-1] + [-1],
            gold[:-1] + ["1"],
        ]:
            self.assertEqual(reward(gold, invalid), 0)

    def test_manual_to_signed_delivery(self):
        lib = ManualLibrary()
        for doc in lib.load():
            for section in doc["sections"]:
                with (
                    self.subTest(page=section["page"]),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    store = WorkOrderStore(tmp)
                    order = store.create_work_order(
                        {
                            "customer_desc": section["title"],
                            "model": doc["series"],
                            "year": doc["years"][0],
                            "powertrain": doc["powertrains"][0],
                        }
                    )
                    oid = order["id"]
                    hits = lib.search(
                        section["title"], model=order["model"], year=order["year"]
                    )
                    self.assertIn(
                        (doc["doc_id"], section["page"]),
                        [(h["doc_id"], h["page"]) for h in hits],
                    )
                    self.assertIn(
                        "measurements", dict(repair.check_completeness(order))
                    )
                    store.add_measurement(
                        oid, "教学台架记录", "1", "次", "证据登记", by="测试技师"
                    )
                    if repair.needs_review(order)[0]:
                        store.set_status(oid, "pending_review", reason="专项复核")
                        self.assertIn(oid, [r["id"] for r in store.review_queue()])
                    with self.assertRaises(WorkOrderError):
                        store.close_with_case(oid, "", [], "", "")
                    store.set_status(oid, "resolved", reason="教学审核完成")
                    # D 系：安全关键工单结单需人工签审（Agent 不得代签）；
                    # 签审后结单与交付报告照常。
                    if repair.needs_review(order)[0]:
                        from miniagent import duo as _duo
                        _duo.human_signoff(store, _duo.DuoJournal(tmp), oid, "测试技师")
                    result = store.close_with_case(
                        oid, "教学工单确认项", ["记录复测"], "教学复测通过", "测试技师"
                    )
                    self.assertEqual(result["status"], "closed")
                    files = deliverables.generate_reports(store, oid)
                    for role in ("owner", "technician"):
                        self.assertTrue(Path(files[role]).is_file())
                    self.assertNotEqual(files["owner_text"], files["technician_text"])
