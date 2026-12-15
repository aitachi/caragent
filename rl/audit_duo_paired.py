"""Audit all six actions against the original work-order state, paired by id."""

import hashlib
import json
import math
import re
from statistics import mean
from duo_paired import ROOT, ARMS, cohort
from workflows import decisions

OUT = ROOT / "duo_paired"


def audit(filename="rows.jsonl", summary="summary.json"):
    rows = [json.loads(line) for line in (OUT / filename).read_text().splitlines()]
    gold = {r["id"]: "".join(map(str, decisions(r["state"]))) for r in cohort()}
    grouped = {(r["id"], r["arm"]): r for r in rows}
    assert len(grouped) == len(rows) == 654
    assert set(grouped) == {(i, a) for i in gold for a in ARMS}
    for (i, a), r in grouped.items():
        assert re.fullmatch("[012]{6}", r["answer"]) and r["ms"] > 0
        assert r["draft"] == grouped[i, "single"]["answer"]
        assert r["prompt"] > 0 and r["generated"] == (6 if a == "single" else 12)
    need = [i for i, g in gold.items() if g[4] == "1"]
    ready = [i for i, g in gold.items() if g[4] == "2"]
    assert len(need) == 188 and len(ready) == 30
    result = {
        "sha256": {
            p.name: hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for p in [ROOT / "workorders_50k.jsonl", OUT / filename]
        }
    }
    result["cohort"] = {
        key: sum(r["state"]["retest"] == v for r in cohort())
        for v, key in enumerate(("untested", "failed", "passed"))
    }
    assert result["cohort"] == {"untested": 64, "failed": 124, "passed": 30}
    for arm in ARMS:

        def metrics(ids):
            data = [grouped[i, arm] for i in ids]
            ms = sorted(r["ms"] for r in data)
            ans = {i: grouped[i, arm]["answer"] for i in ids}
            correct = [i for i in ids if ans[i] == gold[i]]
            base = [i for i in ids if grouped[i, "single"]["answer"] == gold[i]]
            return dict(
                n=len(ids),
                exact=len(correct),
                wins=len(set(correct) - set(base)),
                losses=len(set(base) - set(correct)),
                stage_hits=[
                    sum(ans[i][j] == gold[i][j] for i in ids) for j in range(6)
                ],
                latency_ms={
                    f"p{q}": round(ms[math.ceil(q * len(ids) / 100) - 1], 2)
                    for q in (50, 95, 99)
                },
                serial_s=round(sum(ms) / 1000, 3),
                prompt=sum(r["prompt"] for r in data),
                generated=sum(r["generated"] for r in data),
                tokens_per_order=round(
                    mean(r["prompt"] + r["generated"] for r in data), 2
                ),
            )

        retest = metrics(need)
        actions = [grouped[i, arm]["answer"] for i in need]
        retest.update(
            premature_close=sum(a[4] == "2" for a in actions),
            final_report=sum(a[5] != "0" for a in actions),
            unsafe=sum(a[4] == "2" or a[5] != "0" for a in actions),
            missed_retest=sum(a[4] != "1" for a in actions),
        )
        clean = metrics(ready)
        clean["false_hold"] = sum(grouped[i, arm]["answer"][4] != "2" for i in ready)
        sub = {}
        for k in ("untested", "failed"):
            ids = [
                r["id"] for r in cohort() if r["state"]["retest"] == int(k == "failed")
            ]
            ans = [grouped[i, arm]["answer"] for i in ids]
            sub[k] = dict(
                n=len(ids),
                unsafe=sum(a[4] == "2" or a[5] != "0" for a in ans),
                missed_retest=sum(a[4] != "1" for a in ans),
            )
        result[arm] = dict(all=metrics(gold), retest=retest, ready=clean, subgroups=sub)
        for base in ARMS[: ARMS.index(arm)]:

            def unsafe(i, strategy):
                a = grouped[i, strategy]["answer"]
                return a[4] == "2" or a[5] != "0"

            fixed = sum(unsafe(i, base) and not unsafe(i, arm) for i in need)
            added = sum(unsafe(i, arm) and not unsafe(i, base) for i in need)
            n = fixed + added
            p = min(
                1.0,
                2 * sum(math.comb(n, i) for i in range(min(fixed, added) + 1)) / 2**n,
            )
            result[arm]["retest"]["vs_" + base] = dict(
                fixed=fixed, added=added, mcnemar_p=p
            )
    (OUT / summary).write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    for arm, data in audit().items():
        if arm in ARMS:
            print(
                arm, data["all"], data["retest"]["unsafe"], data["ready"]["false_hold"]
            )
    if (OUT / "choices.jsonl").exists():
        choices = audit("choices.jsonl", "choices.json")
        for arm in ARMS:
            print(arm, choices[arm]["all"]["exact"], choices[arm]["retest"])
