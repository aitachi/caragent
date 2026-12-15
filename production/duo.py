"""生产侧 DuoAgent 编排：根任务下的角色子任务 + PostgreSQL 交接记录与复核决定。

- PG 表（见 schema.sql）：duo_handoffs(UNIQUE 工单+轮次)、duo_verdicts
  (UNIQUE 提案——同一提案不会被签两次)、duo_signoffs(UNIQUE 工单+轮次+
  签审人)。PG 为协作状态的权威存储；
- PGDuoJournal 实现 miniagent.duo.DuoJournal 同名协议（幂等键一致），
  由 worker 经 set_current_journal 注入工具 handler——诊断 Agent 的
  submit_proposal / 复核 Agent 的 review_proposal 直接落 PG；
- run_duo 在根任务内跑 DuoOrchestrator（阶段循环）：诊断 → 复核 →
  退回补证 → 复检 → 需签审则停在 pending_human（人工经
  POST /api/workorders/{wo}/signoff 签审后以新请求号续办结单）；
- 阶段恢复：Worker 崩溃（reject_on_worker_lost → interrupted）后，
  新请求号续办时从 PG 日志推导 next_phase——「提案已提交、复核未
  确认」→ 只跑复核；UNIQUE 约束保证同一提案不会被签两次；
- 事件（SSE 可见）：duo_phase / duo_role_start / duo_role_end /
  duo_handoff / duo_verdict / duo_pending_human / duo_signed——
  「谁正在处理、为什么被退回」。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

import psycopg

from miniagent import duo as _duo
from miniagent.workorder import WorkOrderStore
from .state import DSN, BROKER, pool, fetch, event


# ---------------- PG 协作日志 ----------------

def _norm_handoff(row: dict) -> dict:
    return {"handoff_id": row["handoff_id"], "workorder_id": row["workorder_id"],
            "round": int(row["round"]), "from_role": row["from_role"],
            "to_role": row["to_role"], "claim": row["claim"],
            "evidence": list(row["evidence"] or []),
            "workorder_version": row["workorder_version"] or "",
            "submitted_at": str(row["submitted_at"])}


def _norm_verdict(row: dict) -> dict:
    return {"verdict_id": row["verdict_id"], "handoff_id": row["handoff_id"],
            "workorder_id": row["workorder_id"], "round": int(row["round"]),
            "decision": row["decision"], "reasons": list(row["reasons"] or []),
            "by": row["by"], "created_at": str(row["created_at"])}


class PGDuoJournal:
    """协作日志的 PostgreSQL 实现（与 DuoJournal 同协议/同幂等键）。"""

    def __init__(self, rid: str, sid: str):
        self.rid = rid
        self.sid = sid

    def _evt(self, c, kind: str, **body) -> None:
        # rid 为空（API 侧签审等无根任务的上下文）不发事件——
        # events.run_id 外键要求有效运行号
        self.rid and event(c, self.rid, kind, session_id=self.sid, **body)

    # ---- 提案 ----

    def record_handoff(self, wo_id: str, round: int, claim: str,
                       evidence: list[dict], workorder_version: str,
                       from_role: str = _duo.ROLE_DIAGNOSTIC,
                       to_role: str = _duo.ROLE_REVIEWER) -> dict:
        if from_role != _duo.ROLE_DIAGNOSTIC or to_role != _duo.ROLE_REVIEWER:
            raise _duo.DuoError("提案只能由 diagnostic 提交、交接给 reviewer")
        hid = "HD-" + uuid.uuid4().hex[:8].upper()
        with pool().connection() as c:
            row = fetch(
                c,
                """INSERT INTO duo_handoffs
                     (handoff_id, session_id, run_id, workorder_id, round,
                      from_role, to_role, claim, evidence, workorder_version)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (workorder_id, round) DO NOTHING
                   RETURNING *""",
                (hid, self.sid, self.rid, wo_id, int(round), from_role, to_role,
                 claim, json.dumps(evidence or [], ensure_ascii=False),
                 workorder_version or ""))
            if row is None:      # 同轮提案已存在（重放）：返回已有
                row = fetch(
                    c,
                    "SELECT * FROM duo_handoffs WHERE workorder_id=%s AND round=%s",
                    (wo_id, int(round)))
                return _norm_handoff(row)
            self._evt(c, "duo_handoff", workorder=wo_id, round=int(round),
                      claim=claim, evidence=list(evidence or []),
                      workorder_version=workorder_version or "")
        return _norm_handoff(row)

    def handoffs(self, wo_id: str) -> list[dict]:
        with pool().connection() as c:
            rows = c.execute(
                "SELECT * FROM duo_handoffs WHERE workorder_id=%s ORDER BY round",
                (wo_id,)).fetchall()
        return [_norm_handoff(r) for r in rows]

    def latest_handoff(self, wo_id: str) -> dict | None:
        with pool().connection() as c:
            row = fetch(
                c,
                "SELECT * FROM duo_handoffs WHERE workorder_id=%s"
                " ORDER BY round DESC LIMIT 1", (wo_id,))
        return _norm_handoff(row) if row else None

    # ---- 裁决 ----

    def record_verdict(self, handoff: dict, decision: str,
                        reasons=None, by: str = _duo.ROLE_REVIEWER) -> dict:
        if by != _duo.ROLE_REVIEWER:
            raise _duo.DuoError(f"裁决只能由 reviewer 提交（got {by!r}）")
        if decision not in (_duo.DECISION_PASS, _duo.DECISION_RETURN,
                            _duo.DECISION_HUMAN):
            raise _duo.DuoError(f"未知裁决 {decision!r}（pass | return | human）")
        reasons = [
            {"code": str(r.get("code") or ""), "detail": str(r.get("detail") or "")}
            for r in (reasons or [])
        ]
        wo_id = handoff["workorder_id"]
        hid = handoff["handoff_id"]
        with pool().connection() as c:
            prior = fetch(c, "SELECT * FROM duo_verdicts WHERE handoff_id=%s",
                          (hid,))
            if prior:
                if prior["decision"] != decision:
                    raise _duo.DuoError("提案已裁决，不得改判")
                return _norm_verdict(prior)     # 幂等：同一提案不会被签两次
            latest = fetch(
                c,
                "SELECT handoff_id FROM duo_handoffs WHERE workorder_id=%s"
                " ORDER BY round DESC LIMIT 1", (wo_id,))
            if latest and latest["handoff_id"] != hid:
                raise _duo.DuoError(
                    "stale_verdict: 该提案已被新轮提案取代，旧意见不得覆盖新证据")
            vid = "VD-" + uuid.uuid4().hex[:8].upper()
            row = fetch(
                c,
                """INSERT INTO duo_verdicts
                     (verdict_id, handoff_id, workorder_id, round, decision,
                      reasons, by)
                   VALUES(%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (handoff_id) DO NOTHING RETURNING *""",
                (vid, hid, wo_id, int(handoff["round"]), decision,
                 json.dumps(reasons, ensure_ascii=False), by))
            if row is None:      # 并发竞争落败方：读取已存在裁决返回
                row = fetch(c, "SELECT * FROM duo_verdicts WHERE handoff_id=%s",
                             (hid,))
                if row["decision"] != decision:
                    raise _duo.DuoError("提案已裁决，不得改判")
                return _norm_verdict(row)
            self._evt(c, "duo_verdict", workorder=wo_id,
                       round=int(handoff["round"]), decision=decision,
                       reasons=reasons)
        return _norm_verdict(row)

    def verdicts(self, wo_id: str) -> list[dict]:
        with pool().connection() as c:
            rows = c.execute(
                "SELECT * FROM duo_verdicts WHERE workorder_id=%s ORDER BY round",
                (wo_id,)).fetchall()
        return [_norm_verdict(r) for r in rows]

    def verdict_for(self, wo_id: str, handoff_id: str) -> dict | None:
        with pool().connection() as c:
            row = fetch(
                c,
                "SELECT * FROM duo_verdicts WHERE workorder_id=%s AND handoff_id=%s",
                (wo_id, handoff_id))
        return _norm_verdict(row) if row else None

    # ---- 签审 ----

    def record_signoff(self, wo_id: str, round: int, signer: str) -> dict:
        signer = str(signer or "").strip()
        if not signer:
            raise _duo.DuoError("签审人不能为空")
        if signer.casefold().startswith(_duo.AGENT_PRINCIPAL):
            raise _duo.DuoError(f"Agent 主体不得代签（{signer}）")
        with pool().connection() as c:
            row = fetch(
                c,
                """INSERT INTO duo_signoffs(workorder_id, round, signer)
                   VALUES(%s,%s,%s)
                   ON CONFLICT (workorder_id, round, signer) DO NOTHING
                   RETURNING *""",
                (wo_id, int(round), signer))
            if row is None:
                row = fetch(
                    c,
                    "SELECT * FROM duo_signoffs WHERE workorder_id=%s AND round=%s AND signer=%s",
                    (wo_id, int(round), signer))
            else:
                self._evt(c, "duo_signed", workorder=wo_id, round=int(round),
                          signer=signer)
        return {"workorder_id": row["workorder_id"], "round": int(row["round"]),
                "signer": row["signer"], "signed_at": str(row["signed_at"])}

    def signoffs(self, wo_id: str) -> list[dict]:
        with pool().connection() as c:
            rows = c.execute(
                "SELECT * FROM duo_signoffs WHERE workorder_id=%s ORDER BY round",
                (wo_id,)).fetchall()
        return [{"workorder_id": r["workorder_id"], "round": int(r["round"]),
                 "signer": r["signer"], "signed_at": str(r["signed_at"])}
                for r in rows]


# ---------------- 角色化模拟负载（LoadTest 同款：不触网不耗 token） ----------------

class DuoLoadTestLLM:
    """压测/故障注入模式的双角色脚本 LLM：

    诊断 Agent 第一次调用 → submit_proposal（从任务文本提取工单号，
    证据引用=工单全部实测记录号）；之后返回最终文本。
    复核 Agent 第一次调用 → open_evidence（打开第一条证据）；第二次
    → review_proposal（pass）；之后返回最终文本。
    每次调用消耗 latency_ms±40% 的模拟模型耗时（取消可中断）。
    """

    def __init__(self, role: str, latency_ms: int | None = None):
        self.role = role
        import os
        self.latency_ms = latency_ms if latency_ms is not None else int(
            os.environ.get("MINIAGENT_LOADTEST_LATENCY_MS", "600") or 600)
        self.calls = 0

    def _sleep(self, cancel=None) -> None:
        import random
        total = (self.latency_ms * (0.6 + random.random() * 0.8)) / 1000.0
        deadline = time.monotonic() + total
        while time.monotonic() < deadline:
            if cancel is not None and cancel.requested:
                from miniagent.runstate import CancelledError
                raise CancelledError("duo-loadtest-abort: 取消在模拟模型调用中生效")
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    @staticmethod
    def _wo_of(messages: list[dict]) -> str:
        for m in reversed(messages):
            m2 = (m.get("role") == "user"
                  and str(m.get("content") or "")) or ""
            hit = re.search(r"WO-[0-9A-F]{8}", m2)
            if hit:
                return hit.group(0)
        return ""

    @staticmethod
    def _evidence_of(messages: list[dict]) -> list[dict]:
        for m in reversed(messages):
            if m.get("role") != "user":
                continue
            hit = re.search(r"\[[\s\S]*\]", str(m.get("content") or ""))
            if hit:
                try:
                    parsed = json.loads(hit.group(0))
                    if isinstance(parsed, list):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return [{"kind": "measurement", "index": 0}]

    def _respond(self, messages: list[dict]) -> dict:
        self._sleep()
        self.calls += 1
        usage = {"prompt_tokens": len(messages) * 120, "completion_tokens": 90}
        wo = self._wo_of(messages)
        if self.role == _duo.ROLE_DIAGNOSTIC:
            if self.calls == 1 and wo:
                return {"content": "", "tool_calls": [
                    {"id": "duo-diag-1", "name": "submit_proposal",
                     "arguments": {"workorder_id": wo,
                                   "claim": "证据齐备，可以结单",
                                   "evidence": json.dumps(
                                       self._evidence_of(messages),
                                       ensure_ascii=False)}}],
                    "finish_reason": "tool_calls", "usage": usage}
        else:
            if self.calls == 1 and wo:
                ev = self._evidence_of(messages)
                return {"content": "", "tool_calls": [
                    {"id": "duo-rev-1", "name": "open_evidence",
                     "arguments": {"workorder_id": wo,
                                   "evidence": json.dumps(
                                       ev[0] if ev else
                                       {"kind": "measurement", "index": 0},
                                       ensure_ascii=False)}}],
                    "finish_reason": "tool_calls", "usage": usage}
            if self.calls == 2 and wo:
                return {"content": "", "tool_calls": [
                    {"id": "duo-rev-2", "name": "review_proposal",
                     "arguments": {"workorder_id": wo, "decision": "pass",
                                   "reasons": "[]"}}],
                    "finish_reason": "tool_calls", "usage": usage}
        return {"content": (
            f"[duo-loadtest:{self.role}] 完成：{self.calls} 次模型调用。"),
            "tool_calls": [], "finish_reason": "stop", "usage": usage}

    def chat(self, messages, tools=None):
        return self._respond(messages)

    def stream(self, messages, tools=None, on_delta=None, cancel=None):
        resp = self._respond(messages)
        if on_delta:
            piece = resp["content"][:24]
            piece and _safe_delta(on_delta, piece)
        return resp


def _safe_delta(fn, piece) -> None:
    try:
        fn(piece)
    except Exception:
        pass


# ---------------- 根任务内的 Duo 编排 ----------------

def run_duo(r: dict, wd: str, model, token, log) -> tuple[str, dict, list, None]:
    """在根任务内执行双 Agent 协作（阶段循环 + PG 日志 + 恢复语义）。

    返回 (最终结果文本, usage, 角色代理消息历史, 检查点=None)。检查点
    不写：协作状态的权威存储是 PG duo 日志与工单文件，续办按 next_phase
    推导「谁在等谁、哪一步该谁」，不会重跑已完成的阶段。
    """
    import os
    wo_id = r["duo_workorder"]
    # 模型选择：loadtest 模式 → 角色化脚本 LLM（DuoLoadTestLLM：诊断
    # 提案 / 复核开箱+裁决，不触网不耗 token）；否则真实 API 模型
    # （Agent 默认 LLM，由角色提示词驱动）
    if os.getenv("MINIAGENT_LOADTEST") == "1":
        diag_llm = DuoLoadTestLLM(_duo.ROLE_DIAGNOSTIC)
        review_llm = DuoLoadTestLLM(_duo.ROLE_REVIEWER)
    else:
        diag_llm = None
        review_llm = None
    journal = PGDuoJournal(r["id"], r["session_id"])
    store = WorkOrderStore(wd)

    with pool().connection() as c:
        event(c, r["id"], "duo_start", workorder=wo_id,
              session_id=r["session_id"])

    # 阶段恢复：提案已提交且复核未确认 → 只跑复核（诊断不再重跑）
    def before_close():
        with pool().connection() as c:
            return bool(fetch(c, "UPDATE runs SET steer_closed=true WHERE id=%s "
                                 "AND status='running' RETURNING id", (r["id"],)))

    orch = _duo.DuoOrchestrator(
        store, journal, wd, diag_llm=diag_llm, review_llm=review_llm,
        reviewer_mode="rules" if os.getenv("MINIAGENT_DUO_RULES") == "1" else "model",
        ledger=_duo_ledger(), cancel=token, on_event=log, before_close=before_close)
    out = orch.run(wo_id)

    result = json.dumps(
        {k: out.get(k) for k in ("phase", "round", "reason", "next_step",
                                "phases_run")},
        ensure_ascii=False)
    return result, dict(orch.usage), list(orch.history), None


def _duo_ledger():
    from miniagent.telemetry import TaskLedger
    import os
    budget = int(os.environ.get("MINIAGENT_TASK_TOKEN_BUDGET", "0") or 0)
    return TaskLedger(budget_tokens=budget)


# ---------------- API 侧：签审与协作状态查看 ----------------

def workorder_session(wo_id: str) -> tuple[str, str] | None:
    """由 PG 交接日志定位工单所属会话（工作目录挂在该会话下）。"""
    with pool().connection() as c:
        h = fetch(
            c,
            "SELECT s.id AS sid, s.owner FROM duo_orders h"
            " JOIN sessions s ON s.id = h.session_id"
            " WHERE h.workorder_id=%s LIMIT 1",
            (wo_id,))
    return (h["sid"], h["owner"]) if h else None


def _session_store(sid: str) -> tuple[WorkOrderStore, PGDuoJournal]:
    wd = str(Path(os.environ["CARAGENT_WORKDIR"]) / sid)
    return WorkOrderStore(wd), PGDuoJournal("", sid)


def signoff_api(wo_id: str, user: str, roles: set[str]) -> dict:
    """人工签审（API 层）：需 operator/admin 角色**且**会话所有者或
    管理员（签审是对本人会话内工单的人工确认；管理员可代店级复核）；
    签审幂等并落 PG。viewer 不可签。"""
    if not ({"admin", "operator"} & set(roles)):
        raise PermissionError(f"用户 {user} 角色不可签审（需 operator/admin）")
    found = workorder_session(wo_id)
    if not found:
        raise KeyError(wo_id)
    sid, owner = found
    if owner != user and "admin" not in set(roles):
        raise PermissionError("工单属于其他会话所有者（签审需会话所有者或管理员）")
    store, journal = _session_store(sid)
    order = store.get(wo_id)
    if order is None:
        raise KeyError(wo_id)
    from .state import idle, Conflict
    # The journal takes short pooled connections under this lock. Avoid
    # holding a pool slot while waiting on another session's signoff.
    with psycopg.connect(DSN, row_factory=psycopg.rows.dict_row) as c:
        idle(c, owner, sid)
        order = store.get(wo_id)
        if order.get("human_signed_by") == user:
            return order
        phase = _duo.next_phase(journal, order)
        if phase["phase"] != _duo.PHASE_PENDING_HUMAN:
            raise Conflict("not awaiting signature")
        gaps = _duo.review_issues(journal.latest_handoff(wo_id), order,
                                  _duo.ManualLibrary(workdir=store.workdir))
        if any(i["code"] != "human_signoff_required" for i in gaps):
            raise Conflict("evidence incomplete")
        return _duo.human_signoff(store, journal, wo_id, user, round=phase["round"])


def duo_view(wo_id: str, user: str) -> dict:
    """协作状态查看：阶段/谁在等谁/历史裁决/签审（owner 域内）。"""
    found = workorder_session(wo_id)
    if not found:
        raise KeyError(wo_id)
    sid, owner = found
    if owner != user:
        raise PermissionError("工单属于其他会话所有者")
    store, journal = _session_store(sid)
    order = store.get(wo_id)
    if order is None:
        raise KeyError(wo_id)
    info = _duo.next_phase(journal, order)
    return {
        "workorder": wo_id, "status": order["status"],
        "phase": info["phase"], "round": info["round"],
        "owner": info["owner"], "label": info["label"],
        "next_step": info["next_step"],
        "handoffs": journal.handoffs(wo_id),
        "verdicts": journal.verdicts(wo_id),
        "signoffs": journal.signoffs(wo_id),
        "requires_human_review": bool(order.get("requires_human_review")),
        "human_signed_by": order.get("human_signed_by") or "",
    }