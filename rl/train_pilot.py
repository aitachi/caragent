"""7B one-action CarAgent pilot: rank three citation variants with QLoRA.

The action space here is the three displayed candidate labels. This is a
contextual bandit smoke test, not a free-form diagnostic rollout benchmark.
"""
import argparse
import json
from pathlib import Path
import random
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
from peft import get_peft_model, LoraConfig
from objectives import dpo_loss, grpo_loss, ppo_loss, gapo_hdi_advantages, grouped_advantages


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("model")
    parser.add_argument("data")
    parser.add_argument("output")
    parser.add_argument("--steps", type=int, default=3)
    parser.add_argument("--temperature", type=float, default=4.0)
    args = parser.parse_args()
    if args.temperature <= 0:
        parser.error("--temperature must be positive")
    torch.manual_seed(42)
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    config = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.bfloat16,
                                bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True)
    base = AutoModelForCausalLM.from_pretrained(args.model, quantization_config=config,
                                               device_map={"": 0}, dtype=torch.bfloat16)
    base.config.use_cache = False
    adapter = LoraConfig(r=4, lora_alpha=8, target_modules=["q_proj", "v_proj"],
                         lora_dropout=0., task_type="CAUSAL_LM")
    model = get_peft_model(base, adapter)
    model.eval()
    rows = [json.loads(l) for l in Path(args.data).read_text(encoding="utf8").splitlines()]
    dataset = []
    labels = [tokenizer.encode(a, add_special_tokens=False) for a in "ABC"]
    if any(len(x) != 1 for x in labels):
        raise ValueError("Action labels must be single tokens")
    action_ids = [x[0] for x in labels]
    for i, row in enumerate(rows):
        candidates = row["candidates"].copy()
        random.Random(23 + i).shuffle(candidates)
        text = row["prompt"] + "\n请选择能精确定位维修手册及页码的答复，只回答一个字母。\n"
        text += "\n".join(f"{letter}. {c['answer']}" for letter, c in zip("ABC", candidates))
        content = tokenizer.apply_chat_template([{"role":"user", "content":text}],
                                                tokenize=False, add_generation_prompt=True)
        ids = tokenizer(content, return_tensors="pt", add_special_tokens=False).input_ids.cuda()
        scores = torch.tensor([c["grade"]/2 for c in candidates], device="cuda")
        dataset.append((ids, scores))
    def policy(ids):
        logits = model(input_ids=ids, logits_to_keep=1).logits[0, -1, action_ids]
        return (logits.float() / args.temperature).log_softmax(0)
    with torch.no_grad(), model.disable_adapter():
        refs = [policy(ids) for ids, _ in dataset]
    holdout = rows[-1]["source"]["doc_id"]
    training = [i for i, row in enumerate(rows) if row["source"]["doc_id"] != holdout]
    if not training:
        raise ValueError("Expected at least two different manuals")
    results = []
    for alg in ("DPO", "PPO", "GRPO", "GAPO-HDI-v1"):
        torch.manual_seed(123)
        model.add_adapter(alg, adapter)
        model.set_adapter(alg)
        params = [p for p in model.parameters() if p.requires_grad]
        # A tabular state-value baseline suffices for this finite one-step pilot.
        values = torch.nn.Parameter(torch.zeros(len(rows), device="cuda"))
        optimizer = torch.optim.AdamW(params + ([values] if alg == "PPO" else []), lr=5e-5)
        history = []
        for step in range(args.steps):
            idx = training[step % len(training)]
            ids, grades = dataset[idx]
            logp = policy(ids)
            ref = refs[idx]
            old = logp.detach()
            if alg == "DPO":
                hi, lo = grades.argmax(), grades.argmin()
                loss = dpo_loss(logp[hi], logp[lo], ref[hi], ref[lo])
            else:
                actions = torch.multinomial(old.exp(), 8, replacement=True)
                selected = logp[actions]
                reward = grades[actions]
                mask = torch.ones_like(selected, dtype=torch.bool)
                if alg == "PPO":
                    returns = reward - .04 * (old - ref)[actions]
                    value = values[idx].expand_as(returns)
                    loss = ppo_loss(selected, old[actions], returns - value, value, returns, mask)
                else:
                    loss = grpo_loss(selected.view(1,-1,1), old[actions].view(1,-1,1),
                                     ref[actions].view(1,-1,1), reward[None,:], mask.view(1,-1,1),
                                     advantage_fn=gapo_hdi_advantages if alg == "GAPO-HDI-v1" else grouped_advantages)
            optimizer.zero_grad()
            loss.backward()
            norm = torch.nn.utils.clip_grad_norm_(params, 1., error_if_nonfinite=True)
            optimizer.step()
            history.append({"step":step+1, "loss":loss.item(),"gradient_norm":norm.item()})
        with torch.no_grad():
            metrics = [float(policy(ids).exp() @ g) for ids,g in dataset]
            initial = [float(ref.exp() @ g) for ref,(_,g) in zip(refs,dataset)]
        results.append({"algorithm":alg, "temperature":args.temperature, "holdout_doc":holdout,
                        "train_indices":training,"steps":history,"initial_expected_grade":initial,
                        "final_expected_grade":metrics})
        print(alg, history, flush=True)
        Path(args.output).write_text(json.dumps(results,indent=2),encoding="utf8")
        del optimizer
    if not all(any(s["gradient_norm"] > 0 for s in r["steps"]) for r in results):
        raise ValueError("A policy never received a gradient")


if __name__ == "__main__":
    main()
