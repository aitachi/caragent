"""Prepare auditable partial-order examples from reviewed source-grounded pilots.

The quality axis is citation completeness. The preferred response and both
variants contain identical diagnostic prose, apart from the removed citation.
"""
import json
import re
from pathlib import Path


def citation_grades(row):
    src = row["source"]
    doc = re.escape(src["doc_id"])
    page = re.escape(src["page"])
    pattern = rf"(?:《{doc}》|{doc})(?:\s*第\s*{page}\s*页)"
    matches = list(re.finditer(pattern, row["chosen"]))
    if len(matches) != 1 or row["evidence_quote"] not in src["excerpt"]:
        return None
    match = matches[0]
    prefix = row["chosen"][:match.start()]
    suffix = row["chosen"][match.end():]
    return {"prompt": row["prompt"], "source": src, "completion_id": row["completion_id"],
            "grading_axis": "citation_completeness", "candidates": [
                {"grade": 2, "answer": row["chosen"]},
                {"grade": 1, "answer": prefix + src["doc_id"] + suffix},
                {"grade": 0, "answer": prefix + "相关维修资料" + suffix}]}


if __name__ == "__main__":
    folder = Path(__file__).parent
    with (folder / "pilot_samples.jsonl").open(encoding="utf8") as stream:
        for line in stream:
            graded = citation_grades(json.loads(line))
            if graded:
                print(json.dumps(graded, ensure_ascii=False))
