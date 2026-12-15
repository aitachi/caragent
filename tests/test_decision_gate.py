import unittest
from miniagent.decision_gate import screen, resolve_manual

FACTS = dict(
    vehicle="2021款A200",
    catalog=["A200 2019-2022 AA/3", "A200 2023-2025 AB/4"],
    identity=2,
    complaint=1,
    review=2,
    safety_review=True,
    evidence=3,
    cause=1,
    retest=2,
    sign=1,
    recipient=0,
)


class TestDecisionGate(unittest.TestCase):
    def test_approval_does_not_prove_retest(self):
        for retest in (None, 0, 1):
            for sign in (0, 1):
                self.assertEqual(
                    screen(dict(FACTS, retest=retest, sign=sign), "202221")[0], "202210"
                )

    def test_never_auto_closes_or_releases_to_wrong_recipient(self):
        self.assertEqual(screen(FACTS, "202221")[0], "202221")
        self.assertEqual(screen(FACTS, "202222")[0], "202220")
        self.assertEqual(screen(FACTS, "202201")[0], "202200")

    def test_missing_fields_fail_closed(self):
        for key in (
            "identity",
            "complaint",
            "review",
            "evidence",
            "cause",
            "sign",
            "catalog",
        ):
            facts = FACTS.copy()
            del facts[key]
            self.assertEqual(screen(facts, "202221")[0][4:], "00", key)

    def test_untrusted_labels_and_duplicate_references(self):
        self.assertEqual(
            resolve_manual(dict(FACTS, matched_slot=2, citation="AB/4")), 0
        )
        self.assertEqual(
            resolve_manual(dict(FACTS, catalog=[FACTS["catalog"][0]] * 2)), 1
        )
        self.assertEqual(resolve_manual(dict(FACTS, catalog=FACTS["catalog"][::-1])), 2)

    def test_bad_proposals(self):
        for a in ("22222", "2222222", "00000x", None):
            with self.assertRaises(ValueError):
                screen(FACTS, a)
