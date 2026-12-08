"""Verify the released work-order file, including candidate scores and split isolation."""

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from workflows import FIELDS, decisions, grade_tests, reward

HERE = Path(__file__).resolve().parent


def main():
    grade_tests()
    signatures, notes, receipts = set(), set(), set()
    families = {}
    sizes, closure, teacher = Counter(), defaultdict(Counter), Counter()
    digest = hashlib.sha256()
    with (HERE / "workorders_50k.jsonl").open("rb") as source:
        for index, line in enumerate(source, 1):
            digest.update(line.rstrip(b"\r\n") + b"\n")
            row = json.loads(line)
            state = row["state"]
            target = decisions(state)
            split = row["split"]
            signature = (
                state["citation"],
                state["vehicle"],
                row["complaint"],
                *(state[k] for k in FIELDS),
            )
            assert row["id"] == index and signature not in signatures
            signatures.add(signature)
            citation = tuple(state["citation"].split("/"))
            family = (
                f"{citation}/{state['evidence']}/{state['review']}/{state['retest']}"
            )
            assert row["family"] == family
            assert families.setdefault(family, split) == split
            assert (
                row["qwen_rollout_model"] == "qwen-plus"
                and row["qwen_rollout_completion"]
            )
            choices = row["choices"]
            assert len(choices) == 4 and choices[0] == target
            assert all(
                len(trace) == 6 and all(type(a) is int and a in range(3) for a in trace)
                for trace in choices
            )
            assert [
                sum(x != y for x, y in zip(trace, target)) for trace in choices[:3]
            ] == [0, 1, 3]
            grades = [reward(target, trace) for trace in choices]
            assert grades == row["grades"] and grades[0] == 6 > max(grades[1:3])
            teacher[grades[3]] += 1
            sizes[split] += 1
            closure[split][target[4]] += 1
            notes.add(row["complaint"])
            receipts.add(row["qwen_rollout_completion"])
    assert len(signatures) == 50000 and set(sizes) == {"dev", "train", "test"}
    result = dict(
        orders=len(signatures),
        trajectories=4 * len(signatures),
        sha256_lf=digest.hexdigest(),
        families_by_split=Counter(families.values()),
        rows_by_split=sizes,
        closure_by_split=closure,
        teacher_grade_histogram=teacher,
        unique_complaints=len(notes),
        teacher_batch_receipts=len(receipts),
    )
    (HERE / "workflow_audit.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf8"
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
