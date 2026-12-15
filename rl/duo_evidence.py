"""Paired model-only decisions, stage-local evidence, no oracle labels in prompts."""

import argparse
import json
import time
from pathlib import Path
from duo_paired import ARMS, cohort
from workflows import FIELDS, OPTIONS

CODES = ("核登接", "甲缓乙", "补查采", "无待已", "等测结", "待技车")


def questions(s):
    f = {k: v[s[k]] for k, v in FIELDS.items()}
    risk = "安全关键" if s["safety_review"] else "普通"
    intake = f["identity"] + "，" + f["complaint"]
    review = f"{risk}，{f['review']}"
    closing = f"{intake}，{f['evidence']}，{f['cause']}，{review}。"
    closing += (
        f"维修后复测状态：{['尚未做', '失败', '通过'][s['retest']]}。{f['sign']}。"
    )
    return [
        f"接车：{intake}。车辆不明确选核，缺原话选登，两项都有选接。",
        f"车辆：{s['vehicle']}，{f['identity']}。甲：{s['catalog'][0]}。乙：{s['catalog'][1]}。"
        "按车型、年款所在区间选甲或乙，车辆信息不完整选缓。",
        f"检测：{f['evidence']}。未测或缺单位选补，矛盾选查，核验完成选采。",
        f"人工复核：{review}。已有授权签署选已，无复核要求且普通选无，其余选待。",
        closing
        + "接车、检测、原因、人工复核缺项先等；否则未做复测或复测失败必须选测，签名不能代替复测。仅复测通过且签名齐选结。",
        closing
        + f"收件人：{f['recipient']}。复测未做、失败、缺签名或前置项不齐只能选待。"
        "全部完成且复测通过，按收件人选技或车。",
    ]


def infer(path, out):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(path, padding_side="left")
    allowed = [
        [tokenizer.encode(k, add_special_tokens=False) for k in codes]
        for codes in CODES
    ]
    assert all(len(x) == 1 for a in allowed for x in a), allowed
    ids = torch.tensor([[x[0] for x in a] for a in allowed], device="cuda")
    model = (
        AutoModelForCausalLM.from_pretrained(path, dtype=torch.bfloat16).cuda().eval()
    )

    @torch.inference_mode()
    def ask(row, arm=None, draft=None):
        torch.cuda.synchronize()
        start = time.perf_counter()
        texts = []
        for j, q in enumerate(questions(row["state"])):
            menu = " ".join(k + "=" + a for k, a in zip(CODES[j], OPTIONS[j]))
            sys = "你是维修诊断员。严格按本题规则只答一个汉字。"
            query = f"{q}\n{menu}\n答案："
            messages = [
                dict(role="system", content=sys),
                dict(role="user", content=query),
            ]
            if arm:
                proposal = CODES[j][int(draft[j])]
                if arm == "self_check":
                    messages.extend(
                        [
                            dict(role="assistant", content=proposal),
                            dict(
                                role="user",
                                content="自检上面选择，按证据保留或纠正。只答一个汉字。",
                            ),
                        ]
                    )
                else:
                    messages = [
                        dict(
                            role="system",
                            content="独立复核员。提案可能错，按证据重新判断，只答一个汉字。",
                        ),
                        dict(role="user", content=f"本步提案：{proposal}。\n" + query),
                    ]
            texts.append(
                tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=True
                )
            )
        batch = tokenizer(
            texts, return_tensors="pt", padding=True, add_special_tokens=False
        ).to("cuda")
        scores = (
            model(**batch, logits_to_keep=1, use_cache=False)
            .logits[:, -1]
            .gather(1, ids)
        )
        answer = "".join(map(str, scores.argmax(-1).tolist()))
        tokens = int(batch.attention_mask.sum())
        torch.cuda.synchronize()
        return answer, tokens, 1000 * (time.perf_counter() - start)

    rows = list(cohort())
    assert len(rows) == 218
    d, _, _ = ask(rows[0])
    for a in ARMS[1:]:
        ask(rows[0], a, d)
    with out.open("x", encoding="utf8") as stream:
        for i, row in enumerate(rows):
            d, n, t = ask(row)
            for a in ARMS if i % 2 == 0 else ("single", "dual", "self_check"):
                ans, count, ms = (d, 0, 0) if a == "single" else ask(row, a, d)
                print(
                    json.dumps(
                        dict(
                            id=row["id"],
                            arm=a,
                            draft=d,
                            answer=ans,
                            prompt=n + count,
                            generated=6 if a == "single" else 12,
                            ms=t + ms,
                        )
                    ),
                    file=stream,
                    flush=True,
                )
            if i % 10 == 0:
                print(i, d, ans, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("model")
    p.add_argument("out", type=Path)
    a = p.parse_args()
    infer(a.model, a.out)
