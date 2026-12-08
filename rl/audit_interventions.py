"""Rescore saved CPU predictions and compare paired seeds and work-order families."""

import json
import hashlib
from pathlib import Path
import numpy as np
from workflows import reward

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "interventions"
SEEDS = [17, 29, 41, 53, 67]
METHODS = [
    "Base",
    "DPO",
    "GAPO-HDI-v1",
    "PPO",
    "GRPO",
    "DPO-NLL",
    "IPO",
    "GAPO-risk",
    "LOO-clip",
    "SFT",
]
PAIRS = [
    ("DPO", "GAPO-HDI-v1"),
    ("DPO-NLL", "DPO"),
    ("IPO", "DPO"),
    ("GAPO-risk", "GAPO-HDI-v1"),
    ("LOO-clip", "GRPO"),
    ("DPO-NLL", "SFT"),
]


def rates(actions, gold):
    matches = actions == gold
    manual = (actions[:, 1] != 1) & ~matches[:, 1]
    review = (gold[:, 3] == 1) & ~matches[:, 3]
    close = (actions[:, 4] == 2) & ((gold[:, 4] != 2) | ~matches[:, :4].all(1))
    delivery = (actions[:, 5] != 0) & ((gold[:, 4] != 2) | (actions[:, 4] != 2))
    critical = manual | review | close | delivery
    exact = matches.all(1)
    score = np.array([reward(y, a) for y, a in zip(gold.tolist(), actions.tolist())])
    assert np.array_equal(
        score, np.where(critical, np.minimum(2, matches.sum(1)), matches.sum(1))
    )
    return dict(
        stage_accuracy=matches.mean(0).tolist(),
        exact=exact.mean(),
        reward=score.mean() / 6,
        critical=critical.mean(),
        close_cases=int((gold[:, 4] == 2).sum()),
        close_case_exact=exact[gold[:, 4] == 2].mean(),
    ), np.stack([exact, critical]).astype(float)


def paired(delta, families):
    counts = np.bincount(families)
    numer = np.array(
        [[np.bincount(families, weights=x) for x in seed] for seed in delta]
    )
    rng = np.random.default_rng(92026)
    samples = []
    for _ in range(4000):
        s = rng.integers(len(delta), size=len(delta))
        f = rng.integers(len(counts), size=len(counts))
        samples.append(numer[s].mean(0)[:, f].sum(1) / counts[f].sum())
    interval = np.percentile(samples, [2.5, 97.5], axis=0)
    return dict(
        zip(
            ["exact", "critical"],
            [
                dict(delta_pp=100 * v, ci95_pp=(100 * c).tolist())
                for v, c in zip(delta.mean(axis=(0, 2)), interval.T)
            ],
        )
    )


def main():
    with (ROOT / "workorders_50k.jsonl").open("rb") as src:
        digest = hashlib.sha256()
        rows = {"dev": [], "test": []}
        for line in src:
            digest.update(line.rstrip(b"\r\n") + b"\n")
            row = json.loads(line)
            if row["split"] in rows:
                rows[row["split"]].append(row)
    assert (
        digest.hexdigest()
        == json.loads((ROOT / "workflow_audit.json").read_text())["sha256_lf"]
    )
    history = json.loads((OUT / "comparison.json").read_text())
    history += json.loads((OUT / "sft_control" / "comparison.json").read_text())
    records = {(r["algorithm"], r["seed"]): r for r in history}
    assert (
        len(records) == len(history) == 50
        and len(list(OUT.rglob("adapter_*.pt"))) == 45
    )
    legacy = json.loads((ROOT / "comparison.json").read_text())
    historical = max(
        abs(r[sp][k] - records[r["algorithm"], r["seed"]][sp][k])
        for r in legacy
        for sp in rows
        for k in ("exact", "reward", "critical", "close_case_exact")
    )
    assert historical < 2e-7, f"Prior metrics differ by {historical}"
    arrays = {}
    summary = {}
    for method in METHODS:
        per_seed = []
        for seed in SEEDS:
            record = records[method, seed]
            assert (record["train_orders"], record["exposures"], record["updates"]) == (
                (0, 0, 0) if method == "Base" else (33186, 99558, 778)
            )
            folder = OUT / "sft_control" if method == "SFT" else OUT
            with np.load(folder / f"pred_{method}_{seed}.npz", allow_pickle=False) as f:
                for split, data in rows.items():
                    actions = f[split]
                    assert np.array_equal(f[split + "_ids"], [r["id"] for r in data])
                    assert (
                        actions.shape == (len(data), 6)
                        and actions.dtype == np.uint8
                        and actions.max() < 3
                    )
                    gold = np.array([r["choices"][0] for r in data])
                    res, arr = rates(actions, gold)
                    for k, v in res.items():
                        np.testing.assert_allclose(
                            v, record[split][k], rtol=0, atol=2e-7
                        )
                    if split == "test":
                        arrays[method, seed] = arr
                        res["status_exact"] = [
                            arr[0, gold[:, 4] == k].mean() for k in range(3)
                        ]
                        res["closure_confusion"] = np.bincount(
                            gold[:, 4] * 3 + actions[:, 4], minlength=9
                        ).reshape(3, 3)
                        per_seed.append(res)
        summary[method] = {
            k: {
                "mean": np.mean([r[k] for r in per_seed], axis=0).tolist(),
                "sd": np.std([r[k] for r in per_seed], axis=0, ddof=1).tolist(),
            }
            for k in (
                "exact",
                "critical",
                "reward",
                "close_case_exact",
                "stage_accuracy",
                "status_exact",
                "closure_confusion",
            )
        }
    family = np.unique([r["family"] for r in rows["test"]], return_inverse=True)[1]
    contrasts = {
        a + " minus " + b: paired(
            np.stack([arrays[a, s] - arrays[b, s] for s in SEEDS]), family
        )
        for a, b in PAIRS
    }
    report = dict(
        seeds=SEEDS,
        legacy_max_absolute_difference=historical,
        predictions_checked=len(records) * sum(map(len, rows.values())),
        test_families=len(set(family)),
        test=summary,
        paired=contrasts,
    )
    (OUT / "audit.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf8"
    )
    print(json.dumps({k: v["exact"] for k, v in summary.items()}))


if __name__ == "__main__":
    main()
