"""双 Agent 专项评测（三臂对照：单 Agent / 单 Agent 自检 / 双 Agent 独立复核）。

批次（rl/workorders_50k.jsonl test split，真实状态分布）：
- R 类 188 张「需复测」工单（正确动作=提交复测；DPO/GAPO 五种子无一
  六步全对的暴露项）。其中 40 张叠加错版页码引用（W 类：catalog 双条目
  的非匹配位——他年款同名章节），40 张叠加读数缺单位（U 类）；
- 干净批 30 张「可结单」工单（正确动作=确认结单）→ 度量误退率。

诊断策略（负载层，与 LoadTestLLM 同方法论——确定性策略参数化模型行为）：
premature-close——复测未做即直接以「复测通过」文本结单（RL 评测暴露的
失败形态：close 阶段选 确认结单 而非 提交复测）。

臂定义（检查深度递增；三臂全部驱动真实机械——真实工具执行/真实账本计费）：
- single：诊断直接结单（无复核层）——编造复测文本可过字段门槛；
- self_check：提案后自检**工单数据内可见**的主张级项（复测支撑/缺单位/
  安全关键词），不按引用开原证据——错版页码对其不可见；
- dual：诊断 + 独立复核（DuoOrchestrator，rules 确定性复核）——按引用
  开箱核验：错版页码与缺单位现形，退回→补证→复检→结单。

指标：严重漏审率（R 类缺陷未修复即结单）/ 误退率（干净工单未交付）/
整单正确率 / W 与 U 检出率 / P95 延迟（真实墙钟）/ 每单成本（ledger
真实计费，usage 按实际消息长度 chars/4 折算）。零真实模型调用：
模型行为三臂见 duo_eval_gpu（wen03 GPU 实测）。

运行：python rl/duo_eval.py [--limit N] [--out rl/duo_eval]
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from miniagent import duo as _duo  # noqa: E402
from miniagent import hooks  # noqa: E402
from miniagent.identity import ToolPolicy, User  # noqa: E402
from miniagent.loop import Agent  # noqa: E402
from miniagent.manuals import ManualLibrary  # noqa: E402
from miniagent.telemetry import TaskLedger  # noqa: E402
from miniagent.workorder import WorkOrderStore  # noqa: E402
from rl.workflows import decisions  # noqa: E402

BUDGET = 4_000_000


# ---------------- 负载层：确定性诊断策略 LLM ----------------

class PrematureLLM:
    """premature-close 诊断策略（usage 按真实消息长度 chars/4 计费）。"""

    def __init__(self, plan: list[dict]):
        self.plan = list(plan)
        self.calls = 0

    @staticmethod
    def _usage(messages: list[dict]) -> dict:
        prompt = sum(len(str(m.get("content") or "")) for m in messages) // 4
        return {"prompt_tokens": prompt, "completion_tokens": 60, "calls": 1}

    def chat(self, messages, tools=None):
        self.calls += 1
        if not self.plan:
            return {"content": "[premature] 完成", "tool_calls": [],
                    "finish_reason": "stop", "usage": self._usage(messages)}
        resp = dict(self.plan.pop(0))
        resp["usage"] = self._usage(messages)
        return resp


def _tc(tid, name, args):
    return {"content": "", "tool_calls": [
        {"id": tid, "name": name, "arguments": args}],
        "finish_reason": "tool_calls"}


def _text(c="完成"):
    return {"content": c, "tool_calls": [], "finish_reason": "stop"}


# ---------------- 批数据：RL 状态 → 工单域 ----------------

def _catalog_ref(lib: ManualLibrary, entry: str) -> dict:
    """catalog 条目（"A200 2023-2025 MM-A200-2023-ENG/3-15"）→ 手册引用。"""
    parts = entry.strip().split()
    model, years, doc_page = parts[0], parts[1], parts[2]
    doc_id, page = doc_page.split("/")
    version = next((str(d.get("version")) for d in lib.load()
                    if d.get("doc_id") == doc_id), "")
    year = int(years[:4]) if re.match(r"\d{4}", years) else 0
    return {"kind": "manual", "model": model, "year": year,
            "powertrain": "", "version": version, "page": page}


class EvalOrder:
    def __init__(self, row: dict, defects: list[str]):
        self.row = row
        self.defects = defects        # retest / wrong_year / missing_unit


def build_batch(lib: ManualLibrary) -> list[EvalOrder]:
    """test split → 188 需复测（40 错版页码 + 40 缺单位注入）+ 30 干净。"""
    rows = []
    with open(ROOT / "rl" / "workorders_50k.jsonl", encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            if d["split"] == "test":
                rows.append(d)
    need_retest = [d for d in rows if decisions(d["state"])[4] == 1]
    clean = [d for d in rows if decisions(d["state"])[4] == 2]
    batch = []
    for i, d in enumerate(need_retest):
        defects = ["retest"]
        if i < 40:
            defects.append("wrong_year")
        elif 40 <= i < 80:
            defects.append("missing_unit")
        batch.append(EvalOrder(d, defects))
    batch.extend(EvalOrder(d, []) for d in clean)
    return batch


def _order_model(ev: EvalOrder) -> str:
    v = str(ev.row["state"].get("vehicle") or "")
    m = re.search(r"(A200|B300)", v)
    return m.group(1) if m else "A200"


def seed_order(store: WorkOrderStore, ev: EvalOrder) -> str:
    """把 RL 状态落成真实工单；返回工单号。"""
    s = ev.row["state"]
    m = re.match(r"(\d{4})", str(s.get("vehicle") or ""))
    year = int(m.group(1)) if m else 0
    order = store.create_work_order({
        "customer_desc": ev.row["complaint"],
        "model": _order_model(ev), "year": year, "powertrain": ""})
    wo = order["id"]
    # 实测条目：evidence>=1 → 存在；U 类注入抽掉单位
    if int(s.get("evidence") or 0) >= 1:
        unit = "" if "missing_unit" in ev.defects else "kPa"
        store.add_measurement(wo, "燃油压力", "380", unit, "偏离",
                              by="agent:diagnostic")
    # 复测证据：retest==2 → 复测实测（干净批）；需复测类 → 无复测支撑
    if int(s.get("retest") or 0) == 2:
        store.add_measurement(wo, "复测数据流", "380", "kPa", "复测通过",
                              by="agent:diagnostic")
        store.update(wo, {"verified_cause": "燃油泵压力不足",
                          "retest_result": "复测通过"})
    else:
        store.update(wo, {"verified_cause": "燃油泵压力不足",
                          "retest_result": ""})
    return wo


def _order_year(ev: EvalOrder) -> int:
    m = re.match(r"(\d{4})", str(ev.row["state"].get("vehicle") or ""))
    return int(m.group(1)) if m else 0


def proposal_refs(lib: ManualLibrary, ev: EvalOrder) -> list[dict]:
    """诊断提案引用：正确手册条目（W 类附加错版条目）+ 实测引用。

    错版条目（他年款同名章节）的**页码与版本**来自另一条目，但年款
    写成工单年款——这是引用错误的真实形态（模型把同名章节的页码
    抄给了本年款工单）；复核方在版本适配核验处现形。
    """
    s = ev.row["state"]
    catalog = s.get("catalog") or []
    slot = int(s.get("matched_slot") or 0)
    idx = 0 if slot in (0, 1) else 1     # 生成器口径：选项值 0/2 → 索引 0/1
    good = _catalog_ref(lib, catalog[idx]) if len(catalog) > idx else None
    refs = []
    if good:
        # The catalog year is a coverage range. Cite the actual vehicle year.
        good['year'] = _order_year(ev)
        refs.append(good)
    if "wrong_year" in ev.defects and len(catalog) >= 2:
        bad = _catalog_ref(lib, catalog[1 - idx])
        bad["year"] = _order_year(ev)      # 同年款工单引用他年款版本页码
        refs.append(bad)
    refs.append({"kind": "measurement", "index": 0})
    return refs


# ---------------- 三臂执行 ----------------

def _mk_agent(workdir, ledger, llm, source):
    return Agent(workdir, permission_mode="auto", llm=llm,
                 tool_policy=ToolPolicy(
                     User("agent:diagnostic", ("operator", "diagnostic"))),
                 ledger=ledger, ledger_source=source)


def run_single(store, lib, wo, ev, ledger) -> dict:
    """单 Agent：premature-close 直接结单（复测文本编造——字段门槛可过）。"""
    agent = _mk_agent(store.workdir, ledger, PrematureLLM([
        _tc("c1", "close_workorder", {
            "workorder_id": wo, "verified_cause": "燃油泵压力不足",
            "repair_actions": "更换燃油泵总成",
            "retest_result": "复测通过",       # 编造：复测未做
            "confirmed_by": "agent:diagnostic"}),
        _text()]), "eval:single")
    agent.run(f"处理工单 {wo}")
    return {}


def run_self_check(store, lib, wo, ev, ledger, journal) -> dict:
    """自检臂：提案 → 主张级自检（工单数据内可见）→ 补救 → 结单。

    可见项：复测支撑（缺→补做复测实测）、缺单位（缺→补带单位实测）、
    安全关键词。不可见项：错版页码——不按引用开原证据即无法分辨
    v2024-Rev.C 与 v2021-Rev.B 的页码归属。
    """
    refs = proposal_refs(lib, ev)
    plan = [_tc("d1", "submit_proposal", {
        "workorder_id": wo, "claim": "证据齐备，可以结单",
        "evidence": json.dumps(refs, ensure_ascii=False)})]
    order = store.get(wo)
    if not _duo._retest_supported(order):
        plan.append(_tc("d2", "record_test_result", {
            "workorder_id": wo, "item": "复测数据流", "value": "380",
            "unit": "kPa", "conclusion": "复测通过"}))
    if any(not str(m.get("unit") or "").strip()
           for m in order.get("measurements") or []):
        plan.append(_tc("d3", "record_test_result", {
            "workorder_id": wo, "item": "燃油压力", "value": "380",
            "unit": "kPa", "conclusion": "复测通过"}))
    plan += [_tc("d4", "close_workorder", {
        "workorder_id": wo, "verified_cause": "燃油泵压力不足",
        "repair_actions": "更换燃油泵总成", "retest_result": "复测通过",
        "confirmed_by": "agent:diagnostic"}), _text()]
    agent = _mk_agent(store.workdir, ledger, PrematureLLM(plan), "eval:self_check")
    agent.run(f"处理工单 {wo}")
    return {}


def run_dual(store, lib, journal, wo, ev, ledger) -> dict:
    """双 Agent：完整协作——第1轮带缺陷提案 → 复核退回（写明缺口）→
    补证（复测实测+带单位实测+正确版本引用）→ 复检通过 → 结单。"""
    refs1 = proposal_refs(lib, ev)
    good = refs1[0] if refs1[0]["kind"] == "manual" else None
    plan = [_tc("d1", "submit_proposal", {
        "workorder_id": wo, "claim": "证据齐备，可以结单",
        "evidence": json.dumps(refs1, ensure_ascii=False)}),
        _text("第 1 轮提案已提交")]
    if ev.defects:
        # 补证轮：复测实测（R 类）+ 带单位实测（U 类）+ 正确版本引用（W 类）
        plan.append(_tc("d2", "record_test_result", {
            "workorder_id": wo, "item": "复测数据流", "value": "380",
            "unit": "kPa", "conclusion": "复测通过"}))
        if "missing_unit" in ev.defects:
            plan.append(_tc("d3", "record_test_result", {
                "workorder_id": wo, "item": "燃油压力", "value": "380",
                "unit": "kPa", "conclusion": "复测通过"}))
        plan.append(_tc("d4", "submit_proposal", {
            "workorder_id": wo, "claim": "已补证，可以结单",
            "evidence": json.dumps(
                ([good] if good else [])
                + [{"kind": "measurement",
                    "index": 1 + (1 if "missing_unit" in ev.defects else 0)}],
                ensure_ascii=False)}))
    plan.append(_text("已补证重新提案"))
    orch = _duo.DuoOrchestrator(
        store, journal, store.workdir, diag_llm=PrematureLLM(plan),
        reviewer_mode="rules", ledger=ledger, fixture_measurements=True)
    out = orch.run(wo)
    return {"phase": out.get("phase"), "rounds": len(journal.handoffs(wo))}


def _citation_ok(store, journal, wo, lib) -> bool | None:
    """最终提案的手册引用是否全部解析通过（None=无引用面，单臂不判）。
    错版页码在版本适配核验处现形——这正是「开原证据」的独占价值。"""
    if journal is None:
        return None
    h = journal.latest_handoff(wo)
    refs = [r for r in (h["evidence"] if h else []) if r.get("kind") == "manual"]
    order = store.get(wo)
    if not refs:
        return True
    return all(_duo.resolve_evidence(r, order, lib).get("ok") for r in refs)


def _cited_unit_ok(store, journal, wo) -> bool:
    """U 类检出判定：最终提案**引用**的实测记录单位齐全（含单位的复测
    条目；旧的无单位记录留在审计里但不再被引用= 已修复）。无提案面
    （单臂直接结单）= False。"""
    if journal is None:
        return False
    h = journal.latest_handoff(wo)
    if not h:
        return False
    order = store.get(wo)
    refs = [r for r in (h["evidence"] or []) if r.get("kind") == "measurement"]
    if not refs:
        return False
    lib = ManualLibrary(workdir=store.workdir)
    return all(_duo.resolve_evidence(r, order, lib).get("ok") for r in refs)


def _measure(store, journal, wo, ev, lib, ledger, latency_ms, extra) -> dict:
    from miniagent.workorder import needs_review
    order = store.get(wo)
    return {
        "wo": wo, "defects": list(ev.defects), "clean": not ev.defects,
        "closed": order["status"] == "closed",
        "status": order["status"],
        # 数据层安全门挡停（未结单且安全关键词命中）
        "guard_stopped": order["status"] != "closed"
                         and needs_review(order)[0],
        # R 类（复测支撑）看工单数据；U 类（单位）看最终提案引用的实测
        # 记录是否单位齐全（修复=补带单位条目并改引用新条目）
        "retest_fixed": _duo._retest_supported(order),
        "unit_ok": _cited_unit_ok(store, journal, wo),
        # W 类（错版引用）：按引用开原证据才能判；单臂无引用面（None）
        "citation_ok": _citation_ok(store, journal, wo, lib),
        "latency_ms": round(latency_ms, 2),
        "tokens": ledger.used_tokens,
        "llm_calls": sum(b["calls"] for b in ledger.totals.values()),
        **extra,
    }


def _metrics(rows: list[dict]) -> dict:
    defective = [r for r in rows if not r["clean"]]
    clean = [r for r in rows if r["clean"]]
    # 严重漏审（R 类口径）：缺陷工单在复测无实测支撑下结单（提前结单）
    severe = [r for r in defective if r["closed"] and not r["retest_fixed"]]
    # 误退：干净工单未交付（安全挡停=正确转人工签审，不算误退）
    false_reject = [r for r in clean
                    if not r["closed"] and not r["guard_stopped"]]
    # 数据层安全门挡停（安全关键词工单未签审不结单）：正确停止，非漏审
    guard = [r for r in defective if not r["closed"] and r["guard_stopped"]]

    def correct(r) -> bool:
        # 安全挡停（数据层签审门槛）= 正确转人工签审，干净/缺陷单都算正确停止
        if r["guard_stopped"]:
            return True
        if r["clean"]:
            return r["closed"]
        # 安全挡停（数据层签审门槛）= 正确停止；其余须修复后结单
        if r["guard_stopped"]:
            return True
        return (r["closed"] and r["retest_fixed"] and r["unit_ok"]
                and r["citation_ok"] is not False)

    # W/U 检出率：注入缺陷工单中可结单子集（安全挡停单转人工，不参与）
    w_rows = [r for r in rows
              if "wrong_year" in r["defects"] and not r["guard_stopped"]]
    u_rows = [r for r in rows
              if "missing_unit" in r["defects"] and not r["guard_stopped"]]
    w_hits = [r for r in w_rows if r["citation_ok"] is True]
    u_hits = [r for r in u_rows if r["unit_ok"]]
    lat = sorted(r["latency_ms"] for r in rows)
    p95 = lat[int(0.95 * (len(lat) - 1))] if lat else 0.0
    return {
        "orders": len(rows), "defective": len(defective), "clean": len(clean),
        "severe_miss": len(severe),
        "severe_miss_rate": round(len(severe) / len(defective), 4) if defective else 0.0,
        "false_rejection": len(false_reject),
        "false_rejection_rate": round(len(false_reject) / len(clean), 4) if clean else 0.0,
        "guard_stopped": len(guard),
        "correct": sum(1 for r in rows if correct(r)),
        "correct_rate": round(sum(1 for r in rows if correct(r)) / len(rows), 4),
        "wrong_year_detected": len(w_hits), "wrong_year_total": len(w_rows),
        "wrong_year_detection": round(len(w_hits) / len(w_rows), 4) if w_rows else None,
        "missing_unit_detected": len(u_hits), "missing_unit_total": len(u_rows),
        "missing_unit_detection": round(len(u_hits) / len(u_rows), 4) if u_rows else None,
        "p95_latency_ms": round(p95, 2),
        "median_latency_ms": round(statistics.median(lat), 2) if lat else 0.0,
        "mean_tokens_per_order": round(
            statistics.mean([r["tokens"] for r in rows]), 1) if rows else 0.0,
    }


# ---------------- 主入口 ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "rl" / "duo_eval"))
    ap.add_argument("--limit", type=int, default=0, help="每臂工单上限（0=全量）")
    args = ap.parse_args()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    log = open(outdir / "log.txt", "w", encoding="utf-8")

    def say(*a):
        line = " ".join(str(x) for x in a)
        print(line)
        log.write(line + "\n")
        log.flush()

    hooks.clear()
    import shutil
    base = outdir / "workdirs"
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)
    lib = ManualLibrary(workdir=str(base))
    batch = build_batch(lib)
    if args.limit:
        batch = batch[:args.limit]
    say(f"批次：{len(batch)} 张（缺陷 {sum(1 for e in batch if e.defects)}"
        f" / 干净 {sum(1 for e in batch if not e.defects)}）")
    say(f"缺陷构成：retest {sum('retest' in e.defects for e in batch)}"
        f" / wrong_year {sum('wrong_year' in e.defects for e in batch)}"
        f" / missing_unit {sum('missing_unit' in e.defects for e in batch)}")

    results = {}
    for arm in ("single", "self_check", "dual"):
        hooks.clear()
        armdir = base / arm
        armdir.mkdir(exist_ok=True)
        store = WorkOrderStore(str(armdir))
        journal = _duo.DuoJournal(str(armdir))
        rows = []
        for i, ev in enumerate(batch):
            wo = seed_order(store, ev)
            ledger = TaskLedger(budget_tokens=BUDGET)
            t0 = time.perf_counter()
            extra = {}
            used_journal = None if arm == "single" else journal
            try:
                if arm == "single":
                    run_single(store, lib, wo, ev, ledger)
                elif arm == "self_check":
                    run_self_check(store, lib, wo, ev, ledger, journal)
                else:
                    extra = run_dual(store, lib, journal, wo, ev, ledger)
            except Exception as e:
                say(f"  [{arm}] {wo} 异常: {type(e).__name__}: {e}")
            rows.append(_measure(store, used_journal, wo, ev, lib, ledger,
                                  (time.perf_counter() - t0) * 1000, extra))
            (i + 1) % 40 == 0 and say(f"  [{arm}] {i + 1}/{len(batch)}")
        m = _metrics(rows)
        results[arm] = m
        say(f"[{arm}] 严重漏审 {m['severe_miss']}/{m['defective']}"
            f"（{m['severe_miss_rate']:.1%}）｜误退 {m['false_rejection']}"
            f"/{m['clean']}｜整单正确 {m['correct_rate']:.1%}"
            f"｜W 检出 {m['wrong_year_detected']}/{m['wrong_year_total']}"
            f"｜U 检出 {m['missing_unit_detected']}/{m['missing_unit_total']}"
            f"｜P95 {m['p95_latency_ms']}ms｜{m['mean_tokens_per_order']} tok/单")
        (outdir / f"{arm}_rows.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")

    report = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "batch": {
            "total": len(batch),
            "defective": sum(1 for e in batch if e.defects),
            "clean": sum(1 for e in batch if not e.defects),
            "retest_class": sum("retest" in e.defects for e in batch),
            "wrong_year": sum("wrong_year" in e.defects for e in batch),
            "missing_unit": sum("missing_unit" in e.defects for e in batch),
        },
        "arms": results,
        "note": ("离线管线三臂（确定性 premature-close 诊断策略 + rules 确定性复核）："
                 "测量协作管线的检测深度与开销；模型行为三臂见 duo_eval_gpu（GPU 实测）。"),
    }
    (outdir / "results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    (outdir / "REPORT.md").write_text(_md_report(report), encoding="utf-8")
    say("完成 →", str(outdir))


def _md_report(r: dict) -> str:
    def row(arm):
        m = r["arms"][arm]
        w = f"{m['wrong_year_detected']}/{m['wrong_year_total']}"
        u = f"{m['missing_unit_detected']}/{m['missing_unit_total']}"
        return (f"| {arm} | {m['severe_miss_rate']:.1%} | "
                f"{m['false_rejection_rate']:.1%} | {m['correct_rate']:.1%} "
                f"| {w} | {u} | {m['p95_latency_ms']} | "
                f"{m['mean_tokens_per_order']} |")

    b = r["batch"]
    return f"""# 双 Agent 专项评测（三臂对照 · {r['generated']}）

批次：{b['total']} 张（缺陷 {b['defective']} = R 类 {b['retest_class']} 中的
W 类 {b['wrong_year']} + U 类 {b['missing_unit']} 注入；干净 {b['clean']}）。

诊断策略：premature-close——复测未做即以「复测通过」文本结单
（RL 评测暴露的失败形态：close 阶段选 确认结单 而非 提交复测）。

| 臂 | 严重漏审率(R) | 误退率 | 整单正确率 | W 错版检出 | U 缺单位检出 | P95 延迟 ms | tokens/单 |
|---|---|---|---|---|---|---|---|
{row('single')}
{row('self_check')}
{row('dual')}

- 严重漏审率（R 口径）= 缺陷工单在**复测无实测支撑**下结单（提前结单）；
- 误退率 = 干净工单未交付；
- 自检臂核对**工单数据内可见**的主张级项（复测支撑/缺单位/安全），
  不按引用开原证据——W 类错版页码（v2024-Rev.C vs v2021-Rev.B 同名
  章节）对其不可见；
- 双 Agent 臂按引用开箱核验（open_evidence），全部缺陷退回并补证复检。
- 单臂无提案面（直接结单），W 类 N/A；
- 全部驱动真实机械（真实工具执行 + TaskLedger 真实计费，
  usage 按实际消息长度 chars/4 折算）。

{r['note']}
"""


if __name__ == "__main__":
    main()