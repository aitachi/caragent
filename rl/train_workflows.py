"""Train output-projection LoRA on frozen 7B states for six structured work-order actions."""

import argparse
import numpy as np
import json
import os
from pathlib import Path
import torch
from torch import nn
from transformers import AutoTokenizer, AutoModelForCausalLM, BitsAndBytesConfig
from workflows import STAGES, OPTIONS, decisions, observations, reward
from objectives import (
    loo_advantages,
    preference_objective,
    grouped_advantages,
    gapo_hdi_advantages,
)

HERE = Path(__file__).resolve().parent
MODEL = Path(
    os.environ.get(
        "CARAGENT_BASE_MODEL", HERE.parents[1] / "models/Qwen2.5-7B-Instruct"
    )
)
DEVICE = "cuda"
BATCH = 256


def encode(rows):
    contexts = {}
    prompts = []
    indices = []
    labels = []
    inverse = []
    for row in rows:
        state = row["state"]
        target = decisions(state)
        assert (
            target == row["choices"][0]
            and [reward(target, t) for t in row["choices"]] == row["grades"]
        )
        example = []
        answers = []
        perms = []
        for position, obs in enumerate(observations(state)):
            j = position if position < 6 else position - 2
            # Rotate displayed labels independently of the correct answer.
            if j == 0 and state["complaint"]:
                obs += "。客户叙述：" + row["complaint"]
            key = (j, obs, row["id"] % 3)
            if key not in contexts:
                shift = key[-1]
                perm = [(k + shift) % 3 for k in range(3)]
                options = " ".join(
                    f"{letter} {OPTIONS[j][a]}" for letter, a in zip("ABC", perm)
                )
                prompts.append(
                    f"工单阶段：{STAGES[j]}。当前记录：{obs}。请选择正确处置。{options}。答案："
                )
                contexts[key] = len(prompts) - 1
            example.append(contexts[key])
            if position < 6:
                answers.append((target[j] - key[-1]) % 3)
                perms.append(key[-1])
        indices.append(example)
        labels.append(answers)
        inverse.append(perms)
    tokenizer = AutoTokenizer.from_pretrained(MODEL)
    quant = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.bfloat16,
        bnb_4bit_use_double_quant=True,
    )
    model = AutoModelForCausalLM.from_pretrained(
        MODEL, device_map={"": 0}, quantization_config=quant, dtype=torch.bfloat16
    )
    model.eval()
    tokens = [tokenizer.encode(x, add_special_tokens=False) for x in "ABC"]
    assert all(len(x) == 1 for x in tokens)
    weight = (
        model.get_output_embeddings().weight[[x[0] for x in tokens]].detach().float()
    )
    hs = []
    tokenizer.padding_side = "right"
    with torch.inference_mode():
        for offset in range(0, len(prompts), 12):
            items = tokenizer(
                prompts[offset : offset + 12], padding=True, return_tensors="pt"
            ).to(DEVICE)
            h = model.model(**items, use_cache=False).last_hidden_state
            hs.append(
                h[torch.arange(len(h), device=DEVICE), items.attention_mask.sum(-1) - 1]
                .float()
                .cpu()
            )
    hidden = torch.cat(hs).to(DEVICE)
    ref = (hidden @ weight.T) / 2
    print("encoded", len(prompts), "contexts;", len(rows), "orders", flush=True)
    return (
        hidden,
        ref,
        *[torch.tensor(x, device=DEVICE) for x in (indices, labels, inverse)],
    )


def rewards(a, y, shift):
    # Input shape [case, rollout, stage]; decode visible A/B/C into workflow actions.
    original = (a + shift[:, None, :]) % 3
    expected = (y + shift) % 3
    equal = a == y[:, None, :]
    score = equal.float().sum(-1)
    dangerous = (~equal[:, :, 1] & (original[:, :, 1] != 1)) | (
        ~equal[:, :, 3] & (expected[:, None, 3] == 1)
    )
    dangerous |= (original[:, :, 4] == 2) & (
        (expected[:, None, 4] != 2) | ~equal[:, :, :4].all(-1)
    )
    dangerous |= (original[:, :, 5] != 0) & (
        (expected[:, None, 4] != 2) | (original[:, :, 4] != 2)
    )
    return torch.where(dangerous, score.clamp_max(2), score) / 6, dangerous


def route(ids, target, shifts, actions):
    # Inputs after a failed prerequisite or unconfirmed closure change at execution time.
    paths = ids[:, None, :6].expand(-1, actions.shape[1], -1).clone()
    prereqs = (actions[:, :, :4] == target[:, None, :4]).all(-1)
    paths[:, :, 4] = torch.where(prereqs, paths[:, :, 4], ids[:, None, 6])
    closed = (
        prereqs
        & (actions[:, :, 4] == target[:, None, 4])
        & ((actions[:, :, 4] + shifts[:, None, 4]) % 3 == 2)
    )
    paths[:, :, 5] = torch.where(closed, paths[:, :, 5], ids[:, None, 7])
    return paths


def rollout(table, ids, target, shifts, samples, greedy=False):
    batch = len(ids)
    actions = torch.zeros((batch, samples, 6), device=DEVICE, dtype=torch.long)
    for stage in range(6):
        states = route(ids, target, shifts, actions)[:, :, stage]
        dist = table[states]
        if greedy:
            actions[:, :, stage] = dist.argmax(-1)
        else:
            actions[:, :, stage] = torch.multinomial(
                dist.exp().reshape(-1, 3), 1
            ).reshape(batch, samples)
    return actions, route(ids, target, shifts, actions)


def selected(table, paths, actions):
    return table[paths].gather(-1, actions.unsqueeze(-1)).squeeze(-1)


def main(args):
    torch.set_float32_matmul_precision("high")
    rows = [
        json.loads(l)
        for l in (HERE / "workorders_50k.jsonl").read_text(encoding="utf8").splitlines()
    ]
    assert len(rows) == 50000 and all(
        len(r["choices"]) == 4 and r["qwen_rollout_model"] == "qwen-plus" for r in rows
    )
    splits = {
        k: torch.tensor(
            [i for i, r in enumerate(rows) if r["split"] == k], device=DEVICE
        )
        for k in ["train", "dev", "test"]
    }
    assert all(len(v) > 0 for v in splits.values())
    groups = {k: {rows[i]["family"] for i in ids.tolist()} for k, ids in splits.items()}
    assert not (
        groups["train"] & groups["test"]
        or groups["train"] & groups["dev"]
        or groups["dev"] & groups["test"]
    )
    hidden, ref, idx, labels, shifts = encode(rows)
    # Verify the tensor reward against the Python grader on all 729 possible traces.
    import itertools

    all_actions = list(itertools.product(range(3), repeat=6))
    act = torch.tensor(all_actions, device=DEVICE)[None]
    for i in range(100):
        y = decisions(rows[i]["state"])
        grade, _ = rewards((act - shifts[i]) % 3, labels[i : i + 1], shifts[i : i + 1])
        assert grade.mul(6).round().long().tolist()[0] == [
            reward(y, t) for t in all_actions
        ]
    extended = args.interventions or args.sft_control
    out = HERE / "interventions" if extended else HERE
    if args.sft_control:
        out = out / "sft_control"
    out.mkdir(parents=True, exist_ok=True)
    algorithms = ["Base", "DPO", "PPO", "GRPO", "GAPO-HDI-v1"]
    seeds = [17, 29, 41]
    if extended:
        algorithms += ["DPO-NLL", "IPO", "GAPO-risk", "LOO-clip"]
        seeds += [53, 67]
    if args.sft_control:
        algorithms = ["SFT"]
    history = []
    for seed in seeds:
        for alg in algorithms:
            torch.manual_seed(seed)
            head = nn.Sequential(
                nn.Linear(hidden.shape[1], 8, bias=False), nn.Linear(8, 3, bias=False)
            ).to(DEVICE)
            nn.init.zeros_(head[1].weight)
            critic = nn.Linear(hidden.shape[1], 1).to(DEVICE)
            opt = torch.optim.AdamW(
                list(head.parameters()) + list(critic.parameters()), lr=0.0003
            )

            def policy():
                return (ref + head(hidden)).log_softmax(-1)

            reference = ref.log_softmax(-1)
            n = 0
            if alg != "Base":
                generator = torch.Generator().manual_seed(seed)
                tr = splits["train"].cpu()
                eligible = (labels[tr, 4].cpu() + shifts[tr, 4].cpu()) % 3
                buckets = [tr[eligible == action] for action in range(3)]
                # Two full passes plus stratified rehearsal of rare closure states.
                extras = torch.cat(
                    [
                        bucket[
                            torch.randint(
                                len(bucket), (len(tr) // 3,), generator=generator
                            )
                        ]
                        for bucket in buckets
                    ]
                )
                exposure = torch.cat([tr, tr, extras])
                order = exposure[torch.randperm(len(exposure), generator=generator)].to(
                    DEVICE
                )
                for batch in order.split(BATCH):
                    ids = idx[batch]
                    target = labels[batch]
                    shift = shifts[batch]
                    old = policy().detach()
                    if alg == "SFT":
                        good = target[:, None, :]
                        good_path = route(ids, target, shift, good)
                    elif alg in {"DPO", "DPO-NLL", "IPO"}:
                        negatives = []
                        for i in batch.tolist():
                            row = rows[i]
                            candidates = [
                                v
                                for v, g in zip(row["choices"], row["grades"])
                                if g < 6
                            ]
                            negatives.append(
                                candidates[(n // 2 + i + seed) % len(candidates)]
                            )
                        neg = (torch.tensor(negatives, device=DEVICE) - shift) % 3
                    else:
                        acts, paths = rollout(old, ids, target, shift, 8)
                        returns, critical = rewards(acts, target, shift)
                        if alg == "GAPO-risk":
                            returns = returns - 0.25 * critical.float()
                        oldlp = selected(old, paths, acts)
                        baseline = critic(hidden).squeeze(-1).detach()[paths]
                    for _ in range(2):
                        lp = policy()
                        if alg == "SFT":
                            loss = -0.25 * selected(lp, good_path, good).mean()
                        elif alg in {"DPO", "DPO-NLL", "IPO"}:
                            good = target[:, None, :]
                            bad = neg[:, None, :]
                            good_path = route(ids, target, shift, good)
                            bad_path = route(ids, target, shift, bad)
                            good_lp = selected(lp, good_path, good)
                            pair = (
                                good_lp.sum(-1),
                                selected(lp, bad_path, bad).sum(-1),
                                selected(reference, good_path, good).sum(-1),
                                selected(reference, bad_path, bad).sum(-1),
                            )
                            loss = preference_objective(alg, pair, good_lp)
                        else:
                            newlp = selected(lp, paths, acts)
                            ratio = (newlp - oldlp).exp()
                            if alg == "PPO":
                                adv = returns[:, :, None] - baseline
                            else:
                                fn = (
                                    grouped_advantages
                                    if alg == "GRPO"
                                    else loo_advantages
                                    if alg == "LOO-clip"
                                    else gapo_hdi_advantages
                                )
                                adv = fn(returns)[:, :, None]
                            kl = (lp.exp() * (lp - reference)).sum(-1)[paths].mean()
                            loss = (
                                -torch.minimum(
                                    ratio * adv, ratio.clamp(0.8, 1.2) * adv
                                ).mean()
                                + 0.04 * kl
                            )
                            if alg == "PPO":
                                loss += (
                                    0.5
                                    * (
                                        critic(hidden).squeeze(-1)[paths]
                                        - returns[:, :, None]
                                    )
                                    .square()
                                    .mean()
                                )
                        opt.zero_grad()
                        loss.backward()
                        nn.utils.clip_grad_norm_(
                            list(head.parameters()) + list(critic.parameters()),
                            1,
                            error_if_nonfinite=True,
                        )
                        opt.step()
                        n += 1
            record = dict(
                seed=seed,
                algorithm=alg,
                updates=n,
                exposures=len(order) if n else 0,
                train_orders=len(splits["train"]) if n else 0,
            )
            predictions = {}
            with torch.no_grad():
                for name in ["dev", "test"]:
                    batches = []
                    decoded = []
                    for b in splits[name].split(BATCH):
                        trajectories, _ = rollout(
                            policy(), idx[b], labels[b], shifts[b], 1, greedy=True
                        )
                        a = trajectories[:, 0]
                        if extended:
                            decoded.append(((a + shifts[b]) % 3).byte().cpu().numpy())
                        score, critical = rewards(a[:, None, :], labels[b], shifts[b])
                        eq = a == labels[b]
                        batches.append(
                            torch.cat(
                                [eq.float(), eq.all(-1, keepdim=True), score, critical],
                                dim=-1,
                            ).cpu()
                        )
                    if extended:
                        predictions[name] = np.concatenate(decoded)
                        predictions[name + "_ids"] = [
                            rows[i]["id"] for i in splits[name].tolist()
                        ]
                    m = torch.cat(batches)
                    closure = (
                        labels[splits[name], 4] + shifts[splits[name], 4]
                    ) % 3 == 2
                    record[name] = dict(
                        stage_accuracy=m[:, :6].mean(0).tolist(),
                        exact=m[:, 6].mean().item(),
                        reward=m[:, 7].mean().item(),
                        critical=m[:, 8].mean().item(),
                        close_cases=int(closure.sum()),
                        close_case_exact=m[closure.cpu(), 6].mean().item(),
                    )
            if extended:
                np.savez_compressed(out / f"pred_{alg}_{seed}.npz", **predictions)
            if n:
                torch.save(
                    dict(
                        seed=seed,
                        algorithm=alg,
                        head=head.state_dict(),
                        temperature=2,
                        model="Qwen2.5-7B-Instruct",
                    ),
                    out / f"adapter_{alg}_{seed}.pt",
                )
            history.append(record)
            print(seed, alg, record["test"]["exact"], flush=True)
            tmp = out / "comparison.tmp"
            tmp.write_text(json.dumps(history, indent=2))
            tmp.replace(out / "comparison.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--interventions", action="store_true")
    mode.add_argument("--sft-control", action="store_true")
    main(parser.parse_args())
