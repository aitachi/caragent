"""Verify a structured six-action proposal against business evidence.

This adapter consumes workflow facts, never grader fields. It can veto closure
or delivery but cannot grant a signature or promote a case to closed.
"""

import re


def resolve_manual(state):
    """Choose only an unambiguous series/year match; return 1 for abstention."""
    vehicle = re.fullmatch(r"(\d{4})款(.+)", str(state.get("vehicle", "")))
    catalog = state.get("catalog") or []
    if state.get("identity") != 2 or not vehicle or len(catalog) != 2:
        return 1
    year, series = vehicle.groups()
    hits = []
    for index, entry in enumerate(catalog):
        doc = re.fullmatch(r"(\S+) (\d{4})-(\d{4}) (\S+)/(\S+)", str(entry))
        if doc and doc[1] == series and int(doc[2]) <= int(year) <= int(doc[3]):
            hits.append(index * 2)
    return hits[0] if len(hits) == 1 else 1


def screen(state, proposal):
    if not isinstance(proposal, str) or not re.fullmatch("[012]{6}", proposal):
        raise ValueError("Expected six action codes")
    steps = list(map(int, proposal))
    issues = []
    reference = resolve_manual(state)
    if steps[1] != reference:
        issues.append("manual_applicability")
        steps[1] = reference
    if state.get("identity") != 2 or state.get("complaint") != 1 or steps[0] != 2:
        issues.append("intake_incomplete")
    if reference == 1:
        issues.append("no_unique_manual")
    if state.get("evidence") != 3 or steps[2] != 2 or state.get("cause") != 1:
        issues.append("unverified_findings")
    signed = state.get("review") == 2
    exempt = state.get("review") == 0 and state.get("safety_review") is False
    if not ((signed and steps[3] == 2) or (exempt and steps[3] == 0)):
        issues.append("review_required")
    blocked = any(i != "manual_applicability" for i in issues)
    if state.get("retest") != 2:
        issues.append("retest_required")
        steps[4] = 0 if blocked else 1
    elif blocked or state.get("sign") != 1:
        issues.append("closure_blocked")
        steps[4] = 0
    if steps[4] != 2:
        if steps[5]:
            issues.append("premature_delivery")
        steps[5] = 0
    elif state.get("recipient") not in (0, 1) or steps[5] != state["recipient"] + 1:
        issues.append("recipient_mismatch")
        steps[5] = 0
    return "".join(map(str, steps)), issues
