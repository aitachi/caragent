"""Collect one Qwen decision trace per order, resumable through a SQLite ledger."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.request
from workflows import FIELDS, STAGES, OPTIONS, decisions, reward

HERE = Path(__file__).resolve().parent
MODEL = "qwen-plus"
URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
HEADER = "为每张独立虚构工单做六项决策。按输入行号输出 行号=六位数字，每位为相应阶段的选项编号0/1/2。只输出这些行。\n"
for stage, options in zip(STAGES, OPTIONS):
    HEADER += stage + " " + "/".join(options) + "\n"
HEADER += "目录索引为资料适配核查结果，0=甲适用，2=乙适用。车辆信息不足时暂缓引用。结单需证据齐备、客户原话、身份无误、适用复核签审、原因证实、复测通过、结单签名。待结单只交待办清单。\n输入各列以空格分隔。\n"


def case_text(row):
    s = row["state"]
    facts = [v[s[k]] for k, v in FIELDS.items()]
    if s.get("safety_review") and not s["review"]:
        facts[list(FIELDS).index("review")] = "涉及安全关键项，尚无复核签审"
    return " ".join(facts) + f" 目录索引{s['matched_slot']}"


def fingerprint(row):
    return hashlib.sha256((MODEL + HEADER + case_text(row)).encode()).hexdigest()


def collect(key, batch):
    request_rows = [f"{i} " + case_text(row) for i, row in enumerate(batch)]
    req = urllib.request.Request(
        URL,
        data=json.dumps(
            {
                "model": MODEL,
                "messages": [
                    {"role": "user", "content": HEADER + "\n".join(request_rows)}
                ],
                "temperature": 0.3,
                "max_tokens": 2200,
            }
        ).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=100) as response:
        obj = json.load(response)
    lines = re.findall(
        r"(?m)^\s*(\d+)\s*[=:：]\s*([012]{6})\s*$",
        obj["choices"][0]["message"]["content"],
    )
    indexed = {int(i): list(map(int, seq)) for i, seq in lines}
    if len(indexed) != len(lines):
        raise ValueError("Duplicate response index")
    return [
        (r["id"], json.dumps(indexed[i]), obj["id"], fingerprint(r))
        for i, r in enumerate(batch)
        if i in indexed
    ]


def main():
    rows = [
        json.loads(l)
        for l in (HERE / "workorders_50k.jsonl").read_text(encoding="utf8").splitlines()
    ]
    keys = [os.environ[f"CARAGENT_QWEN_KEY_{i}"] for i in range(1, 5)]
    if len(set(keys)) != 4:
        raise ValueError("Expected four distinct API keys")
    with sqlite3.connect(HERE / "qwen_workflows.db") as db:
        db.execute(
            "create table if not exists rollouts(id integer primary key, trace text, completion text, fingerprint text)"
        )
        for attempt in range(5):
            done = {
                i
                for i, h in db.execute("select id,fingerprint from rollouts")
                if i <= len(rows) and h == fingerprint(rows[i - 1])
            }
            todo = [r for r in rows if r["id"] not in done]
            if not todo:
                break
            size = 64 if attempt < 2 else 16
            batches = [todo[i : i + size] for i in range(0, len(todo), size)]

            def lane(slot):
                for b in batches[slot::20]:
                    try:
                        yield collect(keys[slot // 5], b)
                    except Exception as exc:
                        print("request failure", type(exc).__name__, flush=True)
                        time.sleep(2)
                        yield []

            with ThreadPoolExecutor(20) as pool:
                slots = [lane(i) for i in range(20)]
                pending = {pool.submit(next, s, None): s for s in slots}
                while pending:
                    job = next(as_completed(pending))
                    slot = pending.pop(job)
                    result = job.result()
                    if result is not None:
                        with db:
                            db.executemany(
                                "insert or replace into rollouts values(?,?,?,?)",
                                result,
                            )
                        pending[pool.submit(next, slot, None)] = slot
        answers = {
            i: (json.loads(t), c)
            for i, t, c, h in db.execute("select * from rollouts")
            if h == fingerprint(rows[i - 1])
        }
    if len(answers) != len(rows):
        raise ValueError(f"Incomplete {len(answers)}")
    dest = HERE / "workorders_50k.jsonl"
    with dest.with_suffix(".tmp").open("w", encoding="utf8") as out:
        for r in rows:
            t, c = answers[r["id"]]
            r["choices"] = r["choices"][:3] + [t]
            r["grades"] = r["grades"][:3] + [reward(decisions(r["state"]), t)]
            r.update(qwen_rollout_completion=c, qwen_rollout_model=MODEL)
            print(json.dumps(r, ensure_ascii=False, separators=(",", ":")), file=out)
    dest.with_suffix(".tmp").replace(dest)
    print("verified", len(rows), flush=True)


if __name__ == "__main__":
    main()
