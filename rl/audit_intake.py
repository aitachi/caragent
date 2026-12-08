"""Audit synthetic intake records before selecting a training corpus."""
import argparse
from collections import Counter
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import sqlite3


def audit(rows):
    paths = Counter()
    issues = []
    seen = {}
    for row in rows:
        state = row["state"]
        text = state["customer_desc"]
        symptoms = re.sub(r"[^\w]", "", text)
        group = (row["source_doc"], row["source_page"])
        for previous_id, previous in seen.setdefault(group, []):
            if SequenceMatcher(None, symptoms, previous, autojunk=False).ratio() >= 0.8:
                issues.append({"id":row["id"], "similar_to":previous_id, "flag":"similar_complaint"})
                break
        seen[group].append((row["id"],symptoms))
        if re.search(r"断开.{0,12}(蓄电池|负极)|维修开关.{0,6}(拔出|拆除)", text):
            issues.append({"id":row["id"], "flag":"reported_service_operation"})
        paths[tuple(a["action"] for a in row["reference_trace"])] += 1
    return {"records":len(rows), "trace_shapes":{" / ".join(k):v for k,v in paths.items()},
            "review_flags":issues}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database",type=Path)
    path = parser.parse_args().database.resolve()
    with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT row_json FROM cases ORDER BY id")]
    print(json.dumps(audit(rows),ensure_ascii=False,indent=2))
