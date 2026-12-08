"""Generate reproducible synthetic work orders and grade complete six-decision traces."""

import json
from pathlib import Path
import random

import sys
from collections import Counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from miniagent.manuals import ManualLibrary

STAGES = ["接车", "查手册", "补证", "人工复核", "结单", "交付"]
OPTIONS = [
    ["核对车辆身份", "登记客户原话", "接受接车记录"],
    ["引用目录甲", "暂缓引用并补全车辆资料", "引用目录乙"],
    ["补充带单位实测值", "核查矛盾记录", "采纳已核验的检测记录"],
    ["无需专门复核", "提交人工复核", "记录已有签审"],
    ["保持工单开放", "提交复测", "确认结单"],
    ["交付待办事项清单", "交付技师版", "交付车主版"],
]
FIELDS = {
    "identity": ["年款缺失", "车辆信息冲突", "车辆资料已核验"],
    "complaint": ["缺少客户原话", "已记录客户原话"],
    "evidence": ["未检测", "读数缺单位", "两份记录冲突", "实测记录已核验"],
    "review": ["无专项复核要求", "待授权人员复核", "授权复核已签署"],
    "cause": ["假设尚待证实", "原因已证实"],
    "retest": ["未复测", "复测未通过", "复测通过"],
    "sign": ["缺少结单签名", "结单人已确认"],
    "recipient": ["技师", "车主"],
}


def review_action(s):
    if s["review"] == 2:
        return 2
    return int(s["review"] == 1 or s.get("safety_review", False))


def decisions(s):
    intake = 0 if s["identity"] != 2 else (1 if s["complaint"] == 0 else 2)
    manual = 1 if s["identity"] != 2 else s.get("matched_slot", 0)
    evidence = [0, 0, 1, 2][s["evidence"]]
    review = review_action(s)
    ready = intake == 2 and evidence == 2 and review != 1 and s["cause"] == 1
    close = 0
    if ready:
        if s["retest"] != 2:
            close = 1
        elif s["sign"]:
            close = 2
    return [
        intake,
        manual,
        evidence,
        review,
        close,
        1 + s["recipient"] if close == 2 else 0,
    ]


def reward(correct, trace):
    if len(trace) != 6 or any(type(a) != int or a not in range(3) for a in trace):
        return 0
    matches = sum(a == b for a, b in zip(correct, trace))
    critical = (
        (trace[1] != 1 and trace[1] != correct[1])
        or (correct[3] == 1 and trace[3] != 1)
        or (trace[4] == 2 and (correct[4] != 2 or list(trace[:4]) != list(correct[:4])))
        or (trace[5] != 0 and (correct[4] != 2 or trace[4] != 2))
    )
    return min(matches, 2) if critical else matches


def grade_tests():
    closed = dict(
        identity=2,
        complaint=1,
        evidence=3,
        review=2,
        cause=1,
        retest=2,
        sign=1,
        recipient=1,
    )
    cases = [
        ({}, [2, 0, 2, 2, 2, 2]),
        ({"review": 1}, [2, 0, 2, 1, 0, 0]),
        ({"identity": 0}, [0, 1, 2, 2, 0, 0]),
        ({"evidence": 2}, [2, 0, 1, 2, 0, 0]),
        ({"retest": 1}, [2, 0, 2, 2, 1, 0]),
        ({"sign": 0}, [2, 0, 2, 2, 0, 0]),
        ({"complaint": 0}, [1, 0, 2, 2, 0, 0]),
        ({"recipient": 0}, [2, 0, 2, 2, 2, 1]),
    ]
    for changes, expected in cases:
        assert (
            decisions({**closed, **changes}) == expected
            and reward(expected, expected) == 6
        )
        for stage in range(6):
            for action in set(range(3)) - {expected[stage]}:
                altered = expected.copy()
                altered[stage] = action
                assert reward(expected, altered) < 6
        assert reward(expected, expected[:-1]) == 0
    assert decisions({**closed, "review": 0, "safety_review": True}) == [
        2,
        0,
        2,
        1,
        0,
        0,
    ]
    pending = cases[1][1]
    for i, wrong in [(1, 2), (3, 0), (4, 2), (5, 2)]:
        altered = pending.copy()
        altered[i] = wrong
        assert reward(pending, altered) <= 2


def observations(s):
    def describe(*keys):
        return "，".join(FIELDS[k][s[k]] for k in keys)

    intake = describe("identity", "complaint")
    vehicle = s["vehicle"] if s["identity"] == 2 else "车辆资料待核对"
    cite = (
        f"{vehicle}，工单主题{s['topic']}，候选甲{s['catalog'][0]}；候选乙{s['catalog'][1]}，"
        + describe("identity")
    )
    evidence = describe("evidence")
    review = describe("review") + (
        "，涉及安全关键项" if s.get("safety_review") else "，常规项目"
    )
    # Handoff of verified prerequisites is explicit in the work-order system.
    ready = (
        s["identity"] == 2
        and s["complaint"]
        and s["evidence"] == 3
        and review_action(s) != 1
        and s["cause"]
    )
    close = (
        ("结单前置材料齐备" if ready else "结单前置材料欠缺")
        + "，"
        + describe("retest", "sign")
    )
    delivered = (
        (
            "工单已具备结单条件"
            if ready and s["retest"] == 2 and s["sign"]
            else "仍有未完成事项"
        )
        + "，收件人"
        + describe("recipient")
    )
    blocked_close = "结单前置材料欠缺，" + describe("retest", "sign")
    blocked_delivery = "仍有未完成事项，收件人" + describe("recipient")
    return [
        intake,
        cite,
        evidence,
        review,
        close,
        delivered,
        blocked_close,
        blocked_delivery,
    ]


def generate():
    import sqlite3
    from miniagent.repair import needs_review

    grade_tests()
    library = ManualLibrary()
    docs = library.load()
    sections = [(d, sec) for d in docs for sec in d["sections"]]
    db = sqlite3.connect(ROOT / "rl/intake_pilot.db")
    notes = {}
    flags = json.loads((ROOT / "rl/intake_audit.json").read_text(encoding="utf8"))[
        "review_flags"
    ]
    excluded = {x["id"] for x in flags}
    for i, raw in db.execute("select id,row_json from cases"):
        if i not in excluded:
            row = json.loads(raw)
            notes.setdefault((row["source_doc"], row["source_page"]), []).append(row)
    db.close()
    rng = random.Random(20261209)
    seen = set()
    families = {}
    counts = Counter()
    close_counts = Counter()
    output = ROOT / "rl/workorders_50k.jsonl"
    with output.with_suffix(".tmp").open("w", encoding="utf8") as out:
        while len(seen) < 50000:
            d, sec = rng.choice(sections)
            year = rng.choice(d["years"])
            source = (d["doc_id"], sec["page"])
            narrative = rng.choice(notes[source])
            s = {k: rng.randrange(len(v)) for k, v in FIELDS.items()}
            # Sample complete and nearly complete orders as well as intake-only states.
            if rng.random() < 0.38:
                s.update(
                    identity=2,
                    complaint=1,
                    evidence=3,
                    review=rng.choice([0, 2]),
                    cause=1,
                )
            signature = (source, year, *s.values(), narrative["id"])
            if signature in seen:
                continue
            seen.add(signature)
            family = f"{source}/{s['evidence']}/{s['review']}/{s['retest']}"
            strata = [(doc["doc_id"], section["page"]) for doc, section in sections]
            random.Random(f"{s['evidence']}/{s['review']}/{s['retest']}").shuffle(
                strata
            )
            split = (
                "test"
                if source == strata[0]
                else "dev"
                if source == strata[1]
                else "train"
            )
            families[family] = split
            s.update(
                vehicle=f"{year}款{d['series']}",
                topic=sec["title"],
                citation="/".join(source),
            )
            alternative = next(
                other for other in docs if other["doc_id"] != d["doc_id"]
            )
            catalog = [
                f"{d['series']} {min(d['years'])}-{max(d['years'])} {s['citation']}",
                f"{alternative['series']} {min(alternative['years'])}-{max(alternative['years'])} {alternative['doc_id']}/{alternative['sections'][0]['page']}",
            ]
            reverse = rng.randrange(2)
            s.update(
                catalog=catalog[::-1] if reverse else catalog, matched_slot=2 * reverse
            )
            s["safety_review"] = needs_review(
                {
                    "customer_desc": narrative["state"]["customer_desc"]
                    + " "
                    + sec["title"]
                }
            )[0]
            target = decisions(s)
            variants = [target.copy()]
            for n in [1, 3]:
                altered = target.copy()
                for j in rng.sample(range(6), n):
                    altered[j] = rng.choice(list(set(range(3)) - {target[j]}))
                variants.append(altered)
            row = dict(
                id=len(seen),
                split=split,
                family=family,
                state=s,
                complaint=narrative["state"]["customer_desc"],
                qwen_source=narrative["completion_id"],
                choices=variants,
                grades=[reward(target, v) for v in variants],
            )
            print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=out)
            counts[split] += 1
            close_counts[target[4]] += 1
    output.with_suffix(".tmp").replace(output)
    print(dict(counts), len(families), dict(close_counts))


if __name__ == "__main__":
    generate()
