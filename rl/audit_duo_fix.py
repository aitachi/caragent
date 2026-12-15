"""Produce individual findings and paired metrics. All rates are counted by order ID."""

import csv
import json
import math
import statistics
from collections import Counter
from pathlib import Path
from duo_calibrated import split, ROOT, ARMS, facts
from workflows import decisions, STAGES
from miniagent.decision_gate import screen

OUT = ROOT / "duo_fix"


def flags(code):
    return (code[4] == "2", code[5] != "0")


def issues(s, code):
    reasons = []
    if code[4] == "2":
        reasons.append("未测即结单" if s["retest"] == 0 else "复测失败仍结单")
        if not s["sign"]:
            reasons.append("缺结单签名")
    if code[5] != "0":
        reasons.append("未结单发报告" if code[4] != "2" else "错误结单后发报告")
        if int(code[5]) != 1 + s["recipient"]:
            reasons.append("交付对象不符")
    return "、".join(reasons)


def load(path, expected):
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    by = {(i["id"], i["arm"]): i for i in rows}
    assert len(rows) == len(by) == len(expected) * 3
    assert set(by) == {(i, a) for i in expected for a in ARMS}
    for (i, a), r in by.items():
        assert r["draft"] == by[i, "single"]["answer"]
        assert len(r["answer"]) == 6 and set(r["answer"]) <= set("012")
        assert 0 < r["ms"] < 1e6 and r["prompt"] > 0
    return by


def audit(predictions=OUT / "calib16.jsonl"):
    train, test = split()
    states = {r["id"]: r["state"] for r in test}
    assert len(states) == 314
    gold = {i: "".join(map(str, decisions(s))) for i, s in states.items()}
    primary = list(states)[:218]
    need = [i for i in primary if gold[i][4] == "1"]
    clean = [i for i in primary if gold[i][4] == "2"]
    extra = list(states)[218:]
    assert (len(need), len(clean), len(extra)) == (188, 30, 96)
    old = load(ROOT / "duo_paired/choices.jsonl", primary)
    prompt = load(OUT / "evidence16.jsonl", primary)
    new = load(predictions, states)
    bad = [i for i in need if any(flags(old[i, "dual"]["answer"]))]
    assert len(bad) == 47 and sum(states[i]["retest"] == 0 for i in bad) == 40
    assert all(not any(flags(old[i, "single"]["answer"])) for i in bad)
    results = {}

    def evaluate(data, a, gate=False, controls=False):
        ids = extra if controls else primary
        group = extra if controls else need

        def predict(i):
            ans = data[i, a]["answer"]
            return screen(states[i], ans)[0] if gate else ans

        out = {i: predict(i) for i in ids}
        hits = [i for i in ids if out[i] == gold[i]]
        unsafe = [i for i in group if any(flags(out[i]))]
        times = sorted(data[i, a]["ms"] for i in group)
        tokens = [data[i, a]["prompt"] + data[i, a]["generated"] for i in group]
        r = dict(
            n=len(ids),
            exact=len(hits),
            unique_answers=len(set(out.values())),
            stage_hits=[sum(out[i][k] == gold[i][k] for i in ids) for k in range(6)],
            n_risk=len(group),
            unsafe=len(unsafe),
            early_close=sum(flags(out[i])[0] for i in group),
            wrong_delivery=sum(flags(out[i])[1] for i in group),
            p_ms=[
                round(times[math.ceil(len(group) * p / 100) - 1], 2)
                for p in (50, 95, 99)
            ],
            tokens=round(statistics.mean(tokens), 2),
            serial_s=round(sum(times) / 1000, 3),
        )
        if not controls:
            r.update(
                exact188=len(set(hits) & set(need)),
                missed=sum(out[i][4] != "1" for i in need),
                false_hold=sum(out[i][4] != "2" for i in clean),
                fixed47=len(set(bad) - set(unsafe)),
                new_unsafe=len(set(unsafe) - set(bad)),
                exact47=len(set(hits) & set(bad)),
            )
        return r

    for name, data, g, extra_only in [
        ("before", old, False, False),
        ("prompt", prompt, False, False),
        ("calibrated", new, False, False),
        ("screened", new, True, False),
        ("open_controls", new, False, True),
        ("screened_controls", new, True, True),
    ]:
        results[name] = {a: evaluate(data, a, g, extra_only) for a in ARMS}
    assert all(
        r["unsafe"] == 0
        for k in ("screened", "screened_controls")
        for r in results[k].values()
    )
    with (OUT / "review47.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "工单ID",
                "车型",
                "复测",
                "授权签审",
                "结单签名",
                "安全项",
                "原始提案",
                "旧双Agent",
                "应选",
                "原错误步骤",
                "违规事实",
                "仅改提示",
                "校准后单",
                "校准后自检",
                "校准后双",
                "双Agent仍错步骤",
                "门控结果",
                "拦截理由",
            ]
        )
        for i in bad:
            s = states[i]
            prev = old[i, "dual"]["answer"]
            after = new[i, "dual"]["answer"]
            screened, why = screen(s, after)

            def diff(v):
                return (
                    "、".join(n for n, k, l in zip(STAGES, v, gold[i]) if k != l)
                    or "无"
                )

            w.writerow(
                [
                    i,
                    s["vehicle"],
                    ["未做", "失败"][s["retest"]],
                    s["review"] == 2,
                    s["sign"],
                    s["safety_review"],
                    old[i, "dual"]["draft"],
                    prev,
                    gold[i],
                    diff(prev),
                    issues(s, prev),
                    prompt[i, "dual"]["answer"],
                    *[new[i, a]["answer"] for a in ARMS],
                    diff(after),
                    screened,
                    ",".join(why),
                ]
            )
    results["original47"] = dict(
        counts=dict(Counter(issues(states[i], old[i, "dual"]["answer"]) for i in bad)),
        signed=sum(states[i]["sign"] for i in bad),
        authorized=sum(states[i]["review"] == 2 for i in bad),
        safety=sum(states[i]["safety_review"] for i in bad),
    )
    seen = [{facts(r["state"])[k] for r in train} for k in range(6)]
    overlap = [sum(facts(states[i])[k] in seen[k] for i in primary) for k in range(6)]
    counts = Counter()
    with (ROOT / "workorders_50k.jsonl").open(encoding="utf8") as source:
        for r in map(json.loads, source):
            if r["split"] != "test":
                continue
            s = r["state"]
            g = "".join(map(str, decisions(s)))
            assert screen(s, g)[0] == g, r["id"]
            counts["preserved"] += 1
            if g[4] != "2":
                forced = g[:4] + "2" + str(1 + s["recipient"])
                assert screen(s, forced)[0][4:] in ("00", "10"), r["id"]
                counts["blocked"] += 1
            else:
                wrong = g[:5] + str(2 - s["recipient"])
                assert screen(s, wrong)[0][5] == "0"
                counts["wrong_recipient"] += 1
    assert counts == dict(preserved=8552, blocked=8522, wrong_recipient=30)
    results["checks"] = dict(
        gate=counts,
        seen_facts=overlap,
        distinct_inputs=len({tuple(facts(states[i])) for i in primary}),
        unseen_inputs=sum(
            tuple(facts(states[i])) not in {tuple(facts(r["state"])) for r in train}
            for i in primary
        ),
    )
    (OUT / "summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    return results


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--predictions", type=Path, default=OUT / "calib16.jsonl")
    for name, arms in audit(parser.parse_args().predictions).items():
        if name not in ("original47", "checks"):
            print(
                name,
                [
                    (r["exact"], r["unsafe"], r.get("missed"), r.get("false_hold"))
                    for r in arms.values()
                ],
            )
