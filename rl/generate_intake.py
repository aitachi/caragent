"""Generate synthetic intake narratives and replay CarAgent's intake checks."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import urllib.error
import urllib.request

from pilot import MODEL, ROOT, URL

sys.path.insert(0, str(ROOT))
from miniagent.repair import check_completeness, needs_review, suggest_next_check


def generate_case(index, key, sources):
    doc, section = sources[index % len(sources)]
    viewpoint = ("车主电话", "接待转述", "技师交班", "预约留言", "历史回访")[(index // len(sources)) % 5]
    year = doc["years"][index % len(doc["years"])]
    prompt = (f"为虚构教学车型 {doc['series']} {year} 款编一条{viewpoint}记录。主题为"
              f"{section['title']}。仅写一个具体可观察到的现象和出现条件，无须包含车型年款。"
              "不含诊断结论、实测值、个人资料、维修建议或已经实施的操作。"
              "输出 JSON 对象，complaint 是原话，condition 是工况，均为简短字符串。")
    req = urllib.request.Request(URL, headers={"Authorization": "Bearer " + key,
                                "Content-Type": "application/json"}, data=json.dumps({
        "model": MODEL, "messages": [{"role":"user", "content":prompt}],
        "response_format":{"type":"json_object"}, "max_tokens":300}).encode())
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                result = json.load(response)
            break
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            time.sleep(2 ** attempt)
    answer = result["choices"][0]
    generated = json.loads(answer["message"]["content"])
    if answer["finish_reason"] != "stop" or not all(
            isinstance(generated.get(k),str) and 2 <= len(generated[k].strip()) <= 300
            for k in ("complaint","condition")):
        raise ValueError("Invalid synthetic intake")
    state = {"model":doc["series"],"year":year,"customer_desc":generated["complaint"],
             "fault_conditions":generated["condition"],"measurements":[],"dtcs":[],"candidates":[]}
    if index % 3 == 0:
        state["year"] = None
    elif index % 3 == 1:
        state["fault_conditions"] = ""
    gaps = [field for field, _ in check_completeness(state)]
    review, reason = needs_review(state)
    actions = [{"action":"query_workorder", "observation":state},
               {"action":"suggest_next_check", "observation":suggest_next_check(state)}]
    if review:
        actions.append({"action":"request_human_review", "reason":reason})
    # Grades describe completion of this demonstrator's intake-check sequence.
    return {"id":index, "completion_id":result["id"], "model":result["model"],
            "source_doc":doc["doc_id"], "source_page":section["page"], "viewpoint":viewpoint,
            "synthetic":True, "state":state, "missing_fields":gaps, "needs_review":review,
            "grading_axis":"intake_steps_completed", "reference_trace":actions,
            "variants":[{"grade":2,"trace":actions},{"grade":1,"trace":actions[:1]},
                        {"grade":0,"trace":[]}]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database",type=Path)
    parser.add_argument("--count",type=int,required=True)
    args = parser.parse_args()
    sources = [(d,s) for p in sorted((ROOT/"docs/manuals").glob("*.json"))
               for d in [json.loads(p.read_text(encoding="utf8"))] for s in d["sections"]]
    keys = [os.environ[f"CARAGENT_QWEN_KEY_{i}"] for i in range(1,5)]
    if len(set(keys)) != 4 or args.count <= 0:
        raise ValueError("Expected four credentials and positive count")
    db = sqlite3.connect(args.database)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE, row_json TEXT NOT NULL)")
        done = {r[0] for r in db.execute("SELECT id FROM cases")}
        def worker(slot):
            key = keys[slot // 5]
            for index in range(slot,args.count,20):
                if index not in done:
                    yield generate_case(index,key,sources)
        # Keep at most one outstanding API request per slot; only the main thread writes SQLite.
        slots = [worker(i) for i in range(20)]
        with ThreadPoolExecutor(max_workers=20) as pool:
            pending = {pool.submit(next,slot,None):slot for slot in slots}
            while pending:
                job = next(as_completed(pending))
                slot = pending.pop(job)
                row = job.result()
                if row is not None:
                    fingerprint = hashlib.sha256(row["state"]["customer_desc"].strip().encode()).hexdigest()
                    with db:
                        db.execute("INSERT INTO cases VALUES(?,?,?)",(row["id"],fingerprint,json.dumps(row,ensure_ascii=False)))
                    pending[pool.submit(next,slot,None)] = slot
        print("stored",db.execute("SELECT COUNT(*) FROM cases WHERE id < ?",(args.count,)).fetchone()[0])
    finally:
        db.close()


if __name__ == "__main__":
    main()
