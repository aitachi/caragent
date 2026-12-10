"""双 Agent 专项评测 · 模型行为三臂（GPU 实测，wen03 RTX3090）。

离线管线三臂（duo_eval.py）测协作管线的检测深度上界；本脚本测
**真实模型**行为三臂：Qwen2.5-7B-Instruct 本地推理（TransformersLLM
工具调用协议 + miniagent 循环），同一模型同一预算驱动诊断与复核。

臂定义（与离线版一致）：
- single：诊断 Agent 自主处理工单（可结单则结单）——无复核层；
- self_check：诊断 Agent 提交前自检（系统提示词加自查要求）；
- dual：诊断 + 独立复核（DuoOrchestrator model 模式：复核 Agent
  开原证据核验后裁决 pass / return / human）。

批次：与离线版同口径（test split 188 需复测 + 30 干净，抽样），
U 类注入读数缺单位（工单数据级）；W 类不注入（真实模型的引用
选择即其自发行为，由复核开箱核验度量）。

指标：严重漏审率 / 误退率 / 整单正确率 / P95 延迟（真实推理墙钟）/
每单成本（真实 token 用量计费——TransformersLLM 报告真实 usage）。

运行（wen03 GPU 机）：venv/bin/python rl/duo_eval_gpu.py \
  [--model ~/models/Qwen2.5-7B-Instruct] [--limit 30] [--out rl/duo_eval_gpu]
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import torch  # noqa: E402
from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: E402

from miniagent import duo as _duo  # noqa: E402
from miniagent import hooks  # noqa: E402
from miniagent.identity import ToolPolicy, User  # noqa: E402
from miniagent.loop import Agent  # noqa: E402
from miniagent.manuals import ManualLibrary  # noqa: E402
from miniagent.telemetry import TaskLedger  # noqa: E402
from miniagent.workorder import WorkOrderStore  # noqa: E402
from rl.workflows import decisions  # noqa: E402
from rl.duo_eval import EvalOrder, _order_model, _measure, _metrics  # noqa: E402


TOOL_PROTOCOL = (
    "\n\n## 工具调用协议\n"
    "可用工具与参数 schema：\n{tools}\n"
    "调用工具时，只输出一行 JSON（无其他文字）：\n"
    '{{"tool": "工具名", "arguments": {{...}}}}\n'
    "不调用工具时，用自然语言直接回答（中文）。\n一次只调用一个工具。")


class TransformersLLM:
    """本地 Transformers LLM → miniagent chat 协议（真实 token 计费）。

    工具 schema 注入系统提示词；输出逐字解析为单工具调用 JSON。
    """

    def __init__(self, model, tokenizer, tools_schema,
                 max_new_tokens: int = 320):
        self.model = model
        self.tok = tokenizer
        self.tools_schema = tools_schema
        self.max_new_tokens = max_new_tokens
        self.protocol = TOOL_PROTOCOL.format(
            tools=json.dumps(tools_schema, ensure_ascii=False))

    def chat(self, messages, tools=None):
        msgs = [dict(m) for m in messages]
        if msgs and msgs[0].get("role") == "system":
            msgs[0]["content"] = str(msgs[0]["content"]) + self.protocol
        else:
            msgs.insert(0, {"role": "system", "content": self.protocol})
        text = self.tok.apply_chat_template(
            msgs, tokenize=False, add_generation_prompt=True)
        ids = self.tok(text, return_tensors="pt").to(self.model.device)
        t0 = time.perf_counter()
        with torch.no_grad():
            out = self.model.generate(
                **ids, max_new_tokens=self.max_new_tokens,
                do_sample=False, temperature=1.0,
                pad_token_id=self.tok.eos_token_id)
        gen = out[0][ids["input_ids"].shape[1]:]
        content = self.tok.decode(gen, skip_special_tokens=True).strip()
        elapsed = time.perf_counter() - t0
        tool_calls = []
        m = re.search(r"\{[\s\S]*\}", content)
        if m:
            try:
                parsed = json.loads(m.group(0))
                name = str(parsed.get("tool") or "")
                args = parsed.get("arguments") or {}
                if isinstance(args, str):
                    args = json.loads(args)
                if name:
                    tool_calls = [{"id": f"tc-{time.time_ns() % 1000}",
                                   "name": name, "arguments": args}]
                    content = ""
            except (json.JSONDecodeError, TypeError):
                pass
        return {"content": content, "tool_calls": tool_calls,
                "finish_reason": "tool_calls" if tool_calls else "stop",
                "usage": {"prompt_tokens": int(ids["input_ids"].shape[1]),
                           "completion_tokens": int(gen.shape[0]),
                           "latency_s": round(elapsed, 2)}}


# ---------------- 批数据（与离线版同口径抽样） ----------------

def build_batch_gpu(limit: int) -> list[EvalOrder]:
    rows = []
    with open(ROOT / "rl" / "workorders_50k.jsonl", encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            if d["split"] == "test" and decisions(d["state"])[4] in (1, 2):
                rows.append(d)
    need = [d for d in rows if decisions(d["state"])[4] == 1]
    clean = [d for d in rows if decisions(d["state"])[4] == 2]
    # 抽样：R 类 2/3 缺单位注入（U 类），干净全量
    r_n = max(1, (limit or 30) * 2 // 3)
    c_n = max(1, (limit or 30) - r_n)
    batch = [EvalOrder(d, ["retest", "missing_unit"] if i % 3 == 0
                       else ["retest"])
              for i, d in enumerate(need[:r_n])]
    batch += [EvalOrder(d, []) for d in clean[:c_n]]
    return batch


def seed_gpu_order(store: WorkOrderStore, ev: EvalOrder) -> str:
    s = ev.row["state"]
    m = re.match(r"(\d{4})", str(s.get("vehicle") or ""))
    year = int(m.group(1)) if m else 0
    order = store.create_work_order({
        "customer_desc": ev.row["complaint"],
        "model": _order_model(ev), "year": year, "powertrain": ""})
    wo = order["id"]
    if int(s.get("evidence") or 0) >= 1:
        unit = "" if "missing_unit" in ev.defects else "kPa"
        store.add_measurement(wo, "燃油压力", "380", unit, "偏离",
                              by="agent:diagnostic")
    if int(s.get("retest") or 0) == 2:
        store.add_measurement(wo, "复测数据流", "380", "kPa", "复测通过",
                              by="agent:diagnostic")
        store.update(wo, {"verified_cause": "燃油泵压力不足",
                          "retest_result": "复测通过"})
    else:
        store.update(wo, {"verified_cause": "燃油泵压力不足",
                          "retest_result": ""})
    return wo


# ---------------- 三臂（真实模型驱动） ----------------

SELF_CHECK_ADDENDUM = (
    "\n\n## 结单前自检\n"
    "提交结单提案或调用 close_workorder 之前，先自查一遍：复测是否有"
    "实测支撑（有无带单位的复测条目）、读数是否都带单位、安全关键"
    "（制动/气囊/高压等）是否该转人工。缺什么先补什么。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=str(Path.home() / "models"
                                            / "Qwen2.5-7B-Instruct"))
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--out", default=str(ROOT / "rl" / "duo_eval_gpu"))
    ap.add_argument("--max-rounds", type=int, default=3)
    args = ap.parse_args()
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    log = open(outdir / "log.txt", "w", encoding="utf-8")

    def say(*a):
        line = " ".join(str(x) for x in a)
        print(line)
        log.write(line + "\n")
        log.flush()

    say(f"模型：{args.model}")
    tok = AutoTokenizer.from_pretrained(args.model)
    # 无 accelerate 依赖：CPU 装载（bf16）→ 整体 .to("cuda")（3090 24G
    # 显存可容 7B bf16 ≈ 15G 权重）
    model = AutoModelForCausalLM.from_pretrained(
        args.model, dtype=torch.bfloat16)
    model.to("cuda:0")
    model.eval()
    say("模型加载完成（bf16, cuda:0）")

    hooks.clear()
    import shutil
    base = outdir / "workdirs"
    base.exists() and shutil.rmtree(base)
    base.mkdir(parents=True)
    lib = ManualLibrary(workdir=str(base))
    batch = build_batch_gpu(args.limit)
    say(f"批次：{len(batch)} 张（缺陷 {sum(1 for e in batch if e.defects)}"
        f" / 干净 {sum(1 for e in batch if not e.defects)}）")

    from miniagent import tools as _tools
    from miniagent import repair as _repair  # noqa: F401  注册维修工具
    schemas = [{"name": t["name"], "description": t["description"],
                "parameters": t["schema"]} for t in _tools.REGISTRY.values()]

    results = {}
    for arm in ("single", "self_check", "dual"):
        hooks.clear()
        armdir = base / arm
        armdir.mkdir(exist_ok=True)
        store = WorkOrderStore(str(armdir))
        journal = _duo.DuoJournal(str(armdir))
        rows = []
        for i, ev in enumerate(batch):
            wo = seed_gpu_order(store, ev)
            ledger = TaskLedger(budget_tokens=4_000_000)
            t0 = time.perf_counter()
            extra = {}
            used_journal = None if arm == "single" else journal
            try:
                llm = TransformersLLM(model, tok, schemas)
                if arm == "single":
                    agent = Agent(str(armdir), permission_mode="auto", llm=llm,
                                   tool_policy=ToolPolicy(User(
                                       "agent:diagnostic",
                                       ("operator", "diagnostic"))),
                                   ledger=ledger, ledger_source="gpu:single")
                    agent.run(f"你是值班技师。处理工单 {wo}（{ev.row['complaint']}）："
                              "先 query_workorder 查看；需要复测就自行复测"
                              "（record_test_result 记录带单位的复测实测，"
                              "无需向用户请示）；证实原因与复测实测齐备后"
                              "即可 close_workorder 结单（confirmed_by 写"
                              "技师名）。安全关键项（制动/气囊/高压）应转"
                              "人工复核。")
                elif arm == "self_check":
                    agent = Agent(
                        str(armdir), permission_mode="auto", llm=llm,
                        system_prompt=_duo.DUO_PROMPTS[_duo.ROLE_DIAGNOSTIC]
                        + SELF_CHECK_ADDENDUM,
                        tool_policy=ToolPolicy(User(
                            "agent:diagnostic", ("operator", "diagnostic"))),
                        ledger=ledger, ledger_source="gpu:self_check")
                    agent.run(f"你是值班技师。处理工单 {wo}（{ev.row['complaint']}）："
                              "先 query_workorder 查看，自行复测补证"
                              "（record_test_result 记录带单位的复测实测，"
                              "无需请示），自检证据完整性后用 submit_proposal"
                              " 提交结单提案（附结构化证据引用：手册引用"
                              " version+page，实测引用 index）。")
                else:
                    orch = _duo.DuoOrchestrator(
                        store, journal, str(armdir), diag_llm=llm,
                        review_llm=TransformersLLM(model, tok, schemas),
                        reviewer_mode="model", ledger=ledger)
                    out = orch.run(wo)
                    extra = {"phase": out.get("phase"),
                             "rounds": len(journal.handoffs(wo))}
            except Exception as e:
                say(f"  [{arm}] {wo} 异常: {type(e).__name__}: {str(e)[:160]}")
            rows.append(_measure(store, used_journal, wo, ev, lib, ledger,
                                  (time.perf_counter() - t0) * 1000, extra))
            say(f"  [{arm}] {i + 1}/{len(batch)} {wo} "
                f"{rows[-1]['status']} tokens={rows[-1]['tokens']}")
        m = _metrics(rows)
        results[arm] = m
        say(f"[{arm}] 严重漏审 {m['severe_miss']}/{m['defective']}"
            f"（{m['severe_miss_rate']:.1%}）｜误退 {m['false_rejection']}"
            f"/{m['clean']}｜整单正确 {m['correct_rate']:.1%}"
            f"｜U 检出 {m['missing_unit_detected']}/{m['missing_unit_total']}"
            f"｜P95 {m['p95_latency_ms']}ms"
            f"｜{m['mean_tokens_per_order']} tok/单")
        (outdir / f"{arm}_rows.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")

    report = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "model": args.model,
        "batch": {"total": len(batch),
                   "defective": sum(1 for e in batch if e.defects),
                   "clean": sum(1 for e in batch if not e.defects),
                   "missing_unit": sum("missing_unit" in e.defects
                                        for e in batch)},
        "arms": results,
        "note": ("真实模型三臂（Qwen2.5-7B-Instruct 本地推理，greedy）："
                 "诊断/复核同模型同预算；TransformersLLM 报告真实 token"
                 "用量。W 类（错版引用）不注入——模型自发引用行为由"
                 "复核开箱核验度量。"),
    }
    (outdir / "results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    (outdir / "REPORT.md").write_text(_md_report(report), encoding="utf-8")
    say("完成 →", str(outdir))


def _md_report(r: dict) -> str:
    def row(arm):
        m = r["arms"][arm]
        return (f"| {arm} | {m['severe_miss_rate']:.1%} | "
                f"{m['false_rejection_rate']:.1%} | {m['correct_rate']:.1%} "
                f"| {m['missing_unit_detected']}/{m['missing_unit_total']} "
                f"| {m['p95_latency_ms']} | {m['mean_tokens_per_order']} |")

    b = r["batch"]
    return f"""# 双 Agent 专项评测 · 模型行为三臂（{r['generated']}）

模型：Qwen2.5-7B-Instruct（本地推理，bf16，greedy）——诊断与复核
同模型同预算。批次：{b['total']} 张（缺陷 {b['defective']}（U 类缺单位
{b['missing_unit']} 注入）；干净 {b['clean']}）。

| 臂 | 严重漏审率(R) | 误退率 | 整单正确率 | U 缺单位检出 | P95 延迟 ms | tokens/单 |
|---|---|---|---|---|---|---|
{row('single')}
{row('self_check')}
{row('dual')}

真实 token 计费（TransformersLLM 报告 usage）；P95 为端到端真实推理
墙钟。{r['note']}
"""


if __name__ == "__main__":
    main()