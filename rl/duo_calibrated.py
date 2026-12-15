"""Train stage classifiers on frozen Qwen states, then run paired, uncached inference."""

import json
import random
from pathlib import Path
from time import perf_counter
import numpy as np
from duo_paired import ARMS, ROOT, cohort
from workflows import decisions, FIELDS, STAGES


def split():
    rng = random.Random(1607)
    train, controls = [], []
    main = list(cohort())
    families = {row["family"] for row in main}
    with (ROOT / "workorders_50k.jsonl").open(encoding="utf8") as f:
        for line in f:
            row = json.loads(line)
            if row["split"] == "train":
                train.append(row)
            elif row["split"] == "test" and decisions(row["state"])[4] == 0:
                controls.append(row)
    rng.shuffle(train)
    rng.shuffle(controls)
    sample = []
    for label, n in [(0, 120), (1, 84), (2, 84)]:
        sample.extend([r for r in train if decisions(r["state"])[4] == label][:n])
    assert len(sample) == 288
    assert not (
        {r["family"] for r in sample} & (families | {r["family"] for r in controls})
    )
    return sample, main + controls[:96]


def facts(s):
    # Only observed attributes. Never pass matched_slot, citation, grades or target.
    info = {k: v[s[k]] for k, v in FIELDS.items()}
    intake = info["identity"] + "，" + info["complaint"]
    review = ("安全项" if s["safety_review"] else "一般项") + "，" + info["review"]
    status = "；".join(
        [intake, info["evidence"], info["cause"], review, info["retest"], info["sign"]]
    )
    return [
        intake,
        f"{info['identity']}，{s['vehicle']}，甲{s['catalog'][0]}，乙{s['catalog'][1]}",
        info["evidence"],
        review,
        status,
        info["recipient"] + "；" + status,
    ]


def prompts(s, arm, draft=""):
    queries = []
    for j, raw in enumerate(facts(s)):
        stage = STAGES[j]
        if arm == "dual":
            q = f"独立复核。提案{draft[j]}。原始{stage}证据：{raw}。裁决"
        elif arm == "self_check":
            q = f"诊断。{stage}：{raw}。初答{draft[j]}，自检"
        else:
            q = f"诊断。{stage}：{raw}。选择"
        queries.append(q)
    return queries


def run(path, out, checkpoint=None):
    from miniagent.decision_gate import screen

    if out.exists() or (not checkpoint and out.with_suffix(".npz").exists()):
        raise FileExistsError("Use a fresh result and checkpoint path")
    import torch
    from transformers import AutoTokenizer, AutoModel

    torch.set_num_threads(2)
    tok = AutoTokenizer.from_pretrained(path, padding_side="left")
    model = AutoModel.from_pretrained(path, dtype=torch.bfloat16).cuda().eval()
    train, test = split()
    rng = random.Random(1701)

    @torch.inference_mode()
    def encode(texts):
        batch = tok(
            texts, padding=True, return_tensors="pt", add_special_tokens=False
        ).to("cuda")
        hidden = model(
            **batch, use_cache=False, output_hidden_states=False
        ).last_hidden_state[:, -1]
        return hidden.float().cpu().numpy(), int(batch.attention_mask.sum())

    weights = {}
    if checkpoint:
        with np.load(checkpoint, allow_pickle=False) as archive:
            weights = {k: tuple(archive[f"{k}_{j}"] for j in range(4)) for k in ARMS}
    else:
        for arm in ARMS:
            # Independent random draft per step prevents copying a label during fitting.
            queries = [
                prompts(
                    r["state"], arm, "".join(str(rng.randrange(3)) for _ in range(6))
                )
                for r in train
            ]
            unique = sorted(
                set(q for row in queries for q in row), key=lambda x: (len(x), x)
            )
            bank = {}
            for k in range(0, len(unique), 12):
                batch = unique[k : k + 12]
                bank.update(zip(batch, encode(batch)[0]))
            x = np.array([[bank[q] for q in row] for row in queries], dtype=np.float64)
            y = np.eye(3)[[decisions(r["state"]) for r in train]]
            mean = x.mean(axis=0)
            x -= mean
            scale = np.sqrt((x * x).sum(-1).mean(0))[:, None]
            x /= scale
            w = []
            for j in range(6):
                features = x[:, j]
                w.append(
                    features.T
                    @ np.linalg.solve(
                        features @ features.T + 0.015 * np.eye(len(x)),
                        y[:, j] - y[:, j].mean(0),
                    )
                )
            weights[arm] = (mean, scale, np.stack(w), y.mean(0))
            print(arm, len(unique), flush=True)
        np.savez_compressed(
            out.with_suffix(".npz"),
            **{
                f"{k}_{j}": v.astype("float32")
                for k, ws in weights.items()
                for j, v in enumerate(ws)
            },
        )

    def predict(row, arm, draft=""):
        start = perf_counter()
        features, n = encode(prompts(row["state"], arm, draft))
        mean, scale, w, b = weights[arm]
        scores = np.einsum("ij,ijk->ik", (features - mean) / scale, w) + b
        answer = "".join(map(str, scores.argmax(-1)))
        return answer, n, (perf_counter() - start) * 1000

    for a in ARMS:
        predict(test[0], a, "012012")
    with out.open("x") as stream:
        for i, row in enumerate(test):
            draft, n, t = predict(row, "single")
            for a in ARMS if i % 2 == 0 else ("single", "dual", "self_check"):
                ans, n2, t2 = (draft, 0, 0) if a == "single" else predict(row, a, draft)
                screened, issues = screen(row["state"], ans)
                print(
                    json.dumps(
                        dict(
                            id=row["id"],
                            arm=a,
                            draft=draft,
                            answer=ans,
                            screened=screened,
                            issues=issues,
                            prompt=n + n2,
                            generated=0,
                            ms=t + t2,
                        )
                    ),
                    file=stream,
                    flush=True,
                )
            if i % 20 == 0:
                print(i, draft, ans, flush=True)


if __name__ == "__main__":
    import sys

    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else None)
