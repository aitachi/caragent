"""DuoAgent 双 Agent 协作闭环离线测试（unittest，零额外依赖）。

对应验收表（P0/P1 六行）：
- P0-1 角色权限：安全工单双 Agent 同意仍拒结单；Agent 主体不可代签；
- P0-2 结构化交接：他年款页码被识别退回；证据可按引用打开；
- P0-3 协作状态机：待复核/待补证/待人工/可交付；分歧反复转人工；
  旧裁决不覆盖新证据；
- P0-4 委派传递：父取消→子在安全点停；子不得继承未授予的写权限；
  双角色用量共账；
- P1 阶段恢复：提案已提交复核未确认→只跑复核；同一提案不会被签两次。

运行：python tests/test_duo.py  或  python -m pytest tests/test_duo.py
全部离线：LLM 用 FakeLLM 脚本化响应队列，不触网。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import miniagent.duo as duo  # noqa: E402
from miniagent import hooks  # noqa: E402
from miniagent.identity import ToolPolicy, User  # noqa: E402
from miniagent.loop import Agent  # noqa: E402
from miniagent.manuals import ManualLibrary  # noqa: E402
from miniagent.runstate import CancelToken  # noqa: E402
from miniagent.sandbox import Sandbox  # noqa: E402
from miniagent.telemetry import TaskLedger  # noqa: E402
from miniagent.workorder import WorkOrderStore  # noqa: E402

# 正确引用（随仓手册：A200 2023-2025 版 v2024-Rev.C §3 在 p.3-15）
REF_OK = {"kind": "manual", "model": "A200", "year": 2024, "powertrain": "1.5T",
          "version": "2024-Rev.C", "page": "3-15"}
# 他年款同名章节（A200 2019-2022 版 v2021-Rev.B 的 §3 在 p.3-12）
REF_WRONG_YEAR = {"kind": "manual", "model": "A200", "year": 2024,
                  "powertrain": "1.5T", "version": "2021-Rev.B", "page": "3-12"}
# 版本正确但页码不存在（编造页码）
REF_FAKE_PAGE = {"kind": "manual", "model": "A200", "year": 2024,
                 "powertrain": "1.5T", "version": "2024-Rev.C", "page": "9-99"}


class FakeLLM:
    """脚本化响应队列：预设每步返回 content 或 tool_calls（含 usage）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat(self, messages, tools=None):
        self.calls.append(messages)
        if not self.responses:
            return {"content": "(fake 兜底)", "tool_calls": [],
                    "finish_reason": "stop", "usage": {}}
        return self.responses.pop(0)

    @staticmethod
    def text(content, prompt=0, completion=0):
        return {"content": content, "tool_calls": [], "finish_reason": "stop",
                "usage": {"prompt_tokens": prompt,
                          "completion_tokens": completion}}

    @staticmethod
    def tool(tid, name, args, prompt=0, completion=0):
        return {"content": "", "tool_calls": [
            {"id": tid, "name": name, "arguments": args}],
            "finish_reason": "tool_calls",
            "usage": {"prompt_tokens": prompt,
                      "completion_tokens": completion}}


class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = self.tmp.name
        hooks.clear()
        self.addCleanup(hooks.clear)

    def make_store(self) -> WorkOrderStore:
        return WorkOrderStore(self.workdir)

    def make_journal(self) -> duo.DuoJournal:
        return duo.DuoJournal(self.workdir)

    def seed_order(self, store, safety=False, **kw):
        fields = {
            "customer_desc": "制动踏板软、制动距离变长" if safety else "怠速抖动",
            "model": "A200", "year": 2024, "powertrain": "1.5T",
            "verified_cause": "燃油压力偏高", "retest_result": "复测通过",
        }
        fields.update(kw)
        order = store.create_work_order(fields)
        # create_work_order 只登记接车与车辆字段；收尾字段走 update
        store.update(order["id"], {
            "verified_cause": fields["verified_cause"],
            "retest_result": fields["retest_result"]})
        return order

    def seed_full_circle(self, safety=False):
        """建单 + 实测（含单位与复测支撑）+ 已验证原因与复测 → 可结单状态。"""
        store = self.make_store()
        order = self.seed_order(store, safety=safety)
        store.add_measurement(order["id"], "燃油压力复测", "380", "kPa", "复测通过",
                              by="agent:diagnostic")
        return store, order


# ---------------- P0-1 角色权限与人工签审强制 ----------------

class TestHumanSignoffGate(TmpDirCase):
    def test_refuse_close_when_both_agents_agree(self):
        """验收：需要人工复核的工单，即使两个 Agent 都同意，系统仍拒绝结单。"""
        store, order = self.seed_full_circle(safety=True)
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "证据齐备，可以结单", [dict(REF_OK)], order["updated"])
        h = j.latest_handoff(wo)
        # 两个 Agent 一致同意（pass）：复核统一入口守门拒绝
        with self.assertRaises(duo.DuoError):
            duo.review_verdict(store, j, wo, "pass", [])
        # 即使强行裁决 pass（绕过统一入口），数据层仍然拒绝结单
        j.record_verdict(h, "pass", [])
        with self.assertRaises(Exception) as cm:
            store.close_with_case(wo, "燃油压力偏低", ["换泵"], "复测通过",
                                  "agent:reviewer")
        self.assertIn("人工签审", str(cm.exception))

    def test_agent_principal_cannot_signoff(self):
        """验收：Agent 主体（agent:*）不得代签。"""
        store, order = self.seed_full_circle(safety=True)
        j = self.make_journal()
        j.record_handoff(order["id"], 1, "结单", [dict(REF_OK)], order["updated"])
        with self.assertRaises(duo.DuoError):
            duo.human_signoff(store, j, order["id"], "agent:reviewer")
        with self.assertRaises(duo.DuoError):
            j.record_signoff(order["id"], 1, "agent:diagnostic")

    def test_human_signoff_then_close_succeeds(self):
        """人工签审（幂等）后，结单放行。"""
        store, order = self.seed_full_circle(safety=True)
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "证据齐备，可以结单", [dict(REF_OK)], order["updated"])
        duo.escalate_to_human(store, wo, "安全关键：制动系统")
        signed = duo.human_signoff(store, j, wo, "李持证技师")
        self.assertEqual(signed["human_signed_by"], "李持证技师")
        # 幂等：同人同轮不重复签
        duo.human_signoff(store, j, wo, "李持证技师")
        self.assertEqual(len(j.signoffs(wo)), 1)
        closed = store.close_with_case(wo, "燃油压力偏低", ["换泵"],
                                       "复测通过", "agent:diagnostic")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["human_signed_by"], "李持证技师")


class TestRoleGates(TmpDirCase):
    """角色门（工具 handler 层）+ 业务数据权限分层（ToolPolicy 层）。"""

    def _rt(self, roles):
        from miniagent.tools import ToolRuntime
        return ToolRuntime(sandbox=Sandbox(self.workdir, mode="auto"),
                            tool_policy=ToolPolicy(User("tester", roles)))

    def test_reviewer_cannot_submit_proposal(self):
        rt = self._rt(("viewer", "reviewer"))
        r = rt.execute_ex("submit_proposal", {
            "workorder_id": "WO-11111111", "claim": "x", "evidence": "[]"})
        self.assertEqual(r.status, "error")
        self.assertIn("diagnostic", r)

    def test_diagnostic_cannot_review_proposal(self):
        store, order = self.seed_full_circle()
        j = self.make_journal()
        j.record_handoff(order["id"], 1, "结单", [dict(REF_OK)], order["updated"])
        rt = self._rt(("operator", "diagnostic"))
        r = rt.execute_ex("review_proposal", {
            "workorder_id": order["id"], "decision": "pass", "reasons": "[]"})
        self.assertEqual(r.status, "error")
        self.assertIn("reviewer", r)

    def test_local_mode_allows_all_roles(self):
        """无 ToolPolicy（本地单用户）时角色门放行——宿主自治。"""
        from miniagent.tools import ToolRuntime
        store, order = self.seed_full_circle()
        rt = ToolRuntime(sandbox=Sandbox(self.workdir, mode="auto"))
        r = rt.execute_ex("submit_proposal", {
            "workorder_id": order["id"], "claim": "证据齐备",
            "evidence": json.dumps([dict(REF_OK),
                                     {"kind": "measurement", "index": 0}])})
        self.assertEqual(r.status, "ok")
        self.assertIn("提案已交接", r)

    def test_reviewer_agent_cannot_write_business_data(self):
        """复核 Agent（viewer 策略）改不了业务数据：record_test_result 在
        loop 裁决链被 ToolPolicy 拒绝（工具 handler 之上的第二道门）。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        before = len(store.get(wo)["measurements"])
        rev = FakeLLM([
            FakeLLM.tool("r1", "record_test_result", {
                "workorder_id": wo, "item": "歧管压力", "value": "20"}),
            FakeLLM.text("结束")])
        agent = Agent(self.workdir, llm=rev, permission_mode="auto",
                      tool_policy=ToolPolicy(
                          User("agent:reviewer", ("viewer", "reviewer"))))
        agent.run("记录一项实测")
        tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
        self.assertIn("permission denied", str(tool_msgs[0]["content"]))
        self.assertEqual(len(store.get(wo)["measurements"]), before)
        # 同一策略下只读工具可用（复核方查原记录不受限）
        rt = agent.tools
        self.assertTrue(rt.execute_ex("query_workorder", {
            "workorder_id": wo}).ok)


# ---------------- P0-2 结构化交接与证据引用 ----------------

class TestEvidenceResolution(TmpDirCase):
    def _lib(self):
        return ManualLibrary(workdir=self.workdir)

    def test_wrong_year_same_named_section_detected(self):
        """验收：正确页码换成另一年款的同名章节，复核识别并退回。"""
        store, order = self.seed_full_circle()
        lib = self._lib()
        # 证明「另一年款手册里确实有同名章节」（同 §3 燃油喷射 P0171）：
        old = lib.search("P0171", model="A200", year=2021, powertrain="1.5T")
        self.assertTrue(old and "2021-Rev.B" in old[0]["citation"])
        # 提案引用了 2021 版页码（p.3-12），2024 车款 → 版本适配核验不通过
        j = self.make_journal()
        h = j.record_handoff(order["id"], 1, "证据齐备，可以结单",
                             [dict(REF_WRONG_YEAR)], order["updated"])
        issues = duo.review_issues(h, store.get(order["id"]), lib)
        self.assertIn("manual_version_mismatch", [i["code"] for i in issues])
        # 确定性复核 → 识别并退回，而非放行
        decision, _ = duo.deterministic_verdict(store, j, order["id"])
        self.assertEqual(decision, "return")

    def test_fabricated_page_detected(self):
        store, order = self.seed_full_circle()
        h = self.make_journal().record_handoff(
            order["id"], 1, "结单", [dict(REF_FAKE_PAGE)], order["updated"])
        codes = [i["code"] for i in
                 duo.review_issues(h, store.get(order["id"]), self._lib())]
        self.assertIn("page_not_found", codes)

    def test_missing_unit_detected(self):
        """验收场景：复核打开检测记录，发现读数缺单位，针对该记录退回。"""
        store, order = self.seed_full_circle()
        o = store.get(order["id"])
        o["measurements"][0]["unit"] = ""      # 注入缺单位
        store._save(o)
        h = self.make_journal().record_handoff(
            order["id"], 1, "证据齐备，可以结单",
            [dict(REF_OK), {"kind": "measurement", "index": 0}], o["updated"])
        issues = duo.review_issues(h, store.get(order["id"]), self._lib())
        missing = [i for i in issues if i["code"] == "missing_unit"]
        self.assertEqual(len(missing), 1)
        self.assertIn("#0", missing[0]["detail"])     # 针对该记录退回

    def test_retest_missing_detected(self):
        """188 张需复测工单的典型漏项：复测无实测支撑时结单主张被退回；
        复测结果字段文本非空不算证据（防止填一行字就结单）。"""
        store, order = self.seed_full_circle()
        o = store.get(order["id"])
        # 注入：实测条目不是复测（item/conclusion 不含 复测）
        o["measurements"][0]["item"] = "燃油压力"
        o["measurements"][0]["conclusion"] = "偏低"
        store._save(o)
        h = self.make_journal().record_handoff(
            order["id"], 1, "证据齐备，可以结单", [dict(REF_OK)], o["updated"])
        codes = [i["code"] for i in
                 duo.review_issues(h, store.get(order["id"]), self._lib())]
        self.assertIn("retest_missing", codes)
        # 即使复测结果字段非空（编造文本），无复测实测仍退回
        o["retest_result"] = "复测通过"
        store._save(o)
        h2 = self.make_journal().record_handoff(
            order["id"], 2, "复测已通过，可以结单", [dict(REF_OK)],
            store.get(order["id"])["updated"])
        codes2 = [i["code"] for i in
                  duo.review_issues(h2, store.get(order["id"]), self._lib())]
        self.assertIn("retest_missing", codes2)

    def test_open_evidence_returns_original_section(self):
        """接收方可按引用打开原证据（手册章节文本/实测记录原条目）。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        h = self.make_journal().record_handoff(
            wo, 1, "结单", [dict(REF_OK), {"kind": "measurement", "index": 0}],
            order["updated"])
        for ref in h["evidence"]:
            r = duo.resolve_evidence(ref, store.get(wo), self._lib())
            self.assertTrue(r["ok"], r)
        manual = duo.resolve_evidence(REF_OK, store.get(wo), self._lib())
        self.assertIn("P0171", manual["excerpt"])
        meas = duo.resolve_evidence({"kind": "measurement", "index": 0},
                                     store.get(wo), self._lib())
        self.assertEqual(meas["entry"]["item"], "燃油压力复测")
        self.assertEqual(meas["entry"]["unit"], "kPa")

    def test_handoff_records_structured_fields(self):
        """交接记录结构化字段：工单号/发收角色/轮次/主张/证据/工单版本。"""
        store, order = self.seed_full_circle()
        h = self.make_journal().record_handoff(
            order["id"], 1, "证据齐备，可以结单",
            [dict(REF_OK), {"kind": "measurement", "index": 0}],
            order["updated"])
        self.assertEqual(h["workorder_id"], order["id"])
        self.assertEqual(h["from_role"], duo.ROLE_DIAGNOSTIC)
        self.assertEqual(h["to_role"], duo.ROLE_REVIEWER)
        self.assertEqual(h["round"], 1)
        self.assertIn("结单", h["claim"])
        self.assertEqual(h["workorder_version"], order["updated"])
        self.assertEqual(h["evidence"][0]["version"], "2024-Rev.C")
        self.assertEqual(h["evidence"][0]["page"], "3-15")


# ---------------- P0-3 协作状态机 ----------------

class TestCollabStateMachine(TmpDirCase):
    def test_phase_flow(self):
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PROPOSAL)
        self.assertEqual(info["owner"], duo.ROLE_DIAGNOSTIC)
        # 提案 → 待复核（谁在等谁：复核方）
        j.record_handoff(wo, 1, "结单", [dict(REF_OK)], order["updated"])
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_REVIEW)
        self.assertEqual(info["owner"], duo.ROLE_REVIEWER)
        # 裁决退回 → 待补证（缺哪项写明）
        duo.review_verdict(store, j, wo, "return",
                           [{"code": "missing_unit", "detail": "实测#0缺单位"}])
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PENDING_EVIDENCE)
        self.assertEqual(info["owner"], duo.ROLE_DIAGNOSTIC)
        self.assertEqual(info["evidence_gap"], ["missing_unit"])
        self.assertIn("missing_unit", info["next_step"])
        # 补证后第二轮提案 → 复核通过 → 可交付
        j.record_handoff(wo, 2, "已补证，可以结单", [dict(REF_OK)],
                         store.get(wo)["updated"])
        duo.review_verdict(store, j, wo, "pass", [])
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_DELIVERABLE)

    def test_repeated_disagreement_stops_and_escalates(self):
        """验收：同一分歧反复出现（连续两轮同 code 退回）→ 停止互答转人工。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        same = [{"code": "missing_unit", "detail": "实测#0缺单位"}]
        for rnd in (1, 2):
            j.record_handoff(wo, rnd, f"第{rnd}轮提案", [dict(REF_OK)],
                             order["updated"])
            duo.review_verdict(store, j, wo, "return", same)
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PENDING_HUMAN)
        self.assertTrue(info["escalated"])
        self.assertEqual(info["owner"], "human")
        self.assertTrue(info["next_step"])          # 有负责人和下一步

    def test_different_reasons_do_not_escalate_early(self):
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "r1", [dict(REF_OK)], order["updated"])
        duo.review_verdict(store, j, wo, "return",
                           [{"code": "missing_unit", "detail": "a"}])
        j.record_handoff(wo, 2, "r2", [dict(REF_OK)], order["updated"])
        duo.review_verdict(store, j, wo, "return",
                           [{"code": "retest_missing", "detail": "b"}])
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PENDING_EVIDENCE)

    def test_round_cap_escalates(self):
        """轮次耗尽（默认 3 轮）→ 转人工。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        reasons = [{"code": "missing_unit", "detail": "x"}]
        for rnd, code in ((1, "missing_unit"), (2, "retest_missing"),
                          (3, "cause_unverified")):
            j.record_handoff(wo, rnd, f"r{rnd}", [dict(REF_OK)],
                             order["updated"])
            duo.review_verdict(store, j, wo, "return", reasons)
            reasons = [{"code": code, "detail": "x"}]
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PENDING_HUMAN)

    def test_stale_verdict_cannot_override_new_evidence(self):
        """验收：旧版本意见不能覆盖新证据（新轮提案后旧轮裁决失效）。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        h1 = j.record_handoff(wo, 1, "r1", [dict(REF_OK)], order["updated"])
        j.record_handoff(wo, 2, "r2", [dict(REF_OK)], order["updated"])
        # 最新轮（r2）先正常裁决退回
        j.record_verdict(j.latest_handoff(wo), "return",
                         [{"code": "missing_unit", "detail": "0"}])
        # 对已被取代的第 1 轮提案（无裁决）提交新裁决 → stale 拒绝：
        # 旧意见不能覆盖新证据
        with self.assertRaises(duo.DuoError) as cm:
            j.record_verdict(h1, "pass", [])
        self.assertIn("stale", str(cm.exception))
        # 状态机只认最新轮：第 2 轮已裁决退回 → 待补证（第 1 轮裁决不影响）
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PENDING_EVIDENCE)

    def test_escalation_persisted_to_order(self):
        store, order = self.seed_full_circle(safety=True)
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "结单", [dict(REF_OK)], order["updated"])
        duo.escalate_to_human(store, wo, "安全关键：制动")
        order2 = store.get(wo)
        self.assertTrue(order2["requires_human_review"])
        self.assertIn("制动", order2["human_review_reason"])
        self.assertEqual(order2["status"], "pending_review")

    def test_pass_on_safety_order_stays_pending_human(self):
        store, order = self.seed_full_circle(safety=True)
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "结单", [dict(REF_OK)], order["updated"])
        h = j.latest_handoff(wo)
        j.record_verdict(h, "pass", [])     # 绕过统一入口的强 pass（模型盲签）
        info = duo.next_phase(j, store.get(wo))
        self.assertEqual(info["phase"], duo.PHASE_PENDING_HUMAN)
        self.assertEqual(info["owner"], "human")


# ---------------- P0-4 委派传递（取消/权限/预算） ----------------

class TestDelegationPropagation(TmpDirCase):
    def setUp(self):
        super().setUp()
        import miniagent.subagent as sub
        self.subagent = sub
        self.addCleanup(setattr, sub, "AGENT_FACTORY", None)

    def _factory(self, llm):
        """注入真实 Agent + 指定 FakeLLM；捕获每次派生的子代理。"""
        import miniagent.subagent as sub
        created = []

        def factory(workdir, permission_mode=None, ledger=None,
                    ledger_source="subagent", tool_policy=None):
            child = Agent(workdir, permission_mode=permission_mode,
                          llm=llm(), tool_policy=tool_policy)
            created.append(child)
            return child

        sub.AGENT_FACTORY = factory
        return created

    def test_cancel_propagates_to_child_safety_point(self):
        """验收：父任务取消后，子任务在安全点停止（已启动操作自然收尾）。"""
        cancel = CancelToken()
        # 子代理第一次 chat 时请求父取消：子执行一个工具（自然收尾），
        # 在 before_llm 检查点停——不再发起后续模型调用。
        class CancellingLLM(FakeLLM):
            def chat(self, messages, tools=None):
                cancel.request("user")
                return super().chat(messages, tools)

        created = self._factory(lambda: CancellingLLM([
            FakeLLM.tool("t1", "read_file", {"path": "x.txt"}),
            FakeLLM.text("不会到达")]))
        parent_llm = FakeLLM([
            FakeLLM.tool("p1", "delegate_task", {"task": "调查"}),
            FakeLLM.text("结束")])
        parent = Agent(self.workdir, llm=parent_llm)
        result = parent.run("委派调查", cancel=cancel)
        child = created[0]
        # 子代理在安全点停：第二条响应未消耗（未发起下一次模型调用）
        self.assertEqual(len(child.llm.responses), 1)
        self.assertIn("已取消", result)

    def test_child_inherits_parent_policy_no_extra_writes(self):
        """验收：子任务不能取得父级未授予的写权限——串行委派显式下传
        父级 ToolPolicy（子代理与父级权限完全一致，不会更宽）；复核方
        （viewer 策略）delegate_task 属写工具，父级即拒绝、无从派生。"""
        # ① operator/diagnostic 父 → 子继承同一策略对象（权限同父）
        created = self._factory(lambda: FakeLLM([
            FakeLLM.tool("t1", "write_file",
                         {"path": "note.txt", "content": "x"}),
            FakeLLM.text("结果")]))
        parent_policy = ToolPolicy(
            User("agent:diagnostic", ("operator", "diagnostic")))
        parent_llm = FakeLLM([
            FakeLLM.tool("p1", "delegate_task", {"task": "调查"}),
            FakeLLM.text("结束")])
        parent = Agent(self.workdir, llm=parent_llm,
                       tool_policy=parent_policy)
        parent.run("委派")
        child = created[0]
        self.assertIs(child.tool_policy, parent_policy)
        # 子代理用继承的 Operator 策略执行写工具：与父级一致（不越界也不缩水）
        self.assertTrue(any(m.get("role") == "tool" and "已写入" in str(m.get("content"))
                            for m in child.messages))
        # ② viewer/reviewer 父：delegate_task 是写工具 → 父级策略拒绝，无新增子代理
        rev_llm = FakeLLM([
            FakeLLM.tool("r1", "delegate_task", {"task": "调查"}),
            FakeLLM.text("结束")])
        reviewer = Agent(self.workdir, llm=rev_llm, permission_mode="auto",
                          tool_policy=ToolPolicy(
                              User("agent:reviewer", ("viewer", "reviewer"))))
        reviewer.run("委派")
        self.assertIn("permission denied",
                      str([m for m in reviewer.messages
                           if m.get("role") == "tool"][0]["content"]))
        self.assertEqual(len(created), 1)   # 未新增子代理

    def test_shared_budget_counts_both_roles(self):
        """验收：两个角色的调用共同计入工单预算（同一账本）。"""
        ledger = TaskLedger(budget_tokens=10_000_000)
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        evidence = json.dumps([dict(REF_OK), {"kind": "measurement", "index": 0}])
        diag = FakeLLM([
            FakeLLM.tool("d1", "submit_proposal", {
                "workorder_id": wo, "claim": "证据齐备，可以结单",
                "evidence": evidence}, prompt=120, completion=30),
            FakeLLM.text("已提案", prompt=40, completion=10)])
        rev = FakeLLM([
            FakeLLM.tool("r1", "review_proposal", {
                "workorder_id": wo, "decision": "pass", "reasons": "[]"},
                prompt=150, completion=20),
            FakeLLM.text("已通过", prompt=30, completion=10)])
        orch = duo.DuoOrchestrator(store, j, self.workdir, diag_llm=diag,
                                   review_llm=rev, reviewer_mode="model",
                                   ledger=ledger)
        out = orch.run(wo)
        self.assertEqual(out["phase"], "delivered")
        by = ledger.summary()["by_source"]
        self.assertIn("duo:diagnostic", by)
        self.assertIn("duo:reviewer", by)
        self.assertGreater(ledger.totals["duo:diagnostic"]["calls"], 0)
        self.assertGreater(ledger.totals["duo:reviewer"]["calls"], 0)
        total = (ledger.totals["duo:diagnostic"]["prompt"]
                 + ledger.totals["duo:diagnostic"]["completion"]
                 + ledger.totals["duo:reviewer"]["prompt"]
                 + ledger.totals["duo:reviewer"]["completion"])
        self.assertEqual(ledger.used_tokens, total)
        self.assertGreater(ledger.used_tokens, 0)

    def test_shared_budget_stops_before_review(self):
        """预算耗尽：诊断 Agent 在 grace 收尾处停（未提案），协作停在该轮，
        复核不再启动——双角色共同守同一预算。"""
        ledger = TaskLedger(budget_tokens=100)
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        diag = FakeLLM([
            FakeLLM.text("先分析工单…", prompt=200, completion=20),
            FakeLLM.text("预算耗尽收尾", prompt=10, completion=5)])
        orch = duo.DuoOrchestrator(store, j, self.workdir, diag_llm=diag,
                                   reviewer_mode="rules", ledger=ledger)
        out = orch.run(wo)
        self.assertIn("预算", out["reason"])
        self.assertNotIn(duo.PHASE_REVIEW, out["phases_run"])
        self.assertTrue(ledger.budget_exceeded)


# ---------------- P1 阶段恢复与去重 ----------------

class TestResumeAndDedup(TmpDirCase):
    def test_proposal_crash_then_resume_runs_review_only(self):
        """验收：提案已提交、复核未确认时杀掉 Worker。恢复后只处理
        待复核步骤，同一提案不会被签两次。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        # 第 1 次编排：诊断提交提案后「崩溃」（复核 LLM 抛异常模拟 Worker 被杀）
        diag = FakeLLM([
            FakeLLM.tool("d1", "submit_proposal", {
                "workorder_id": wo, "claim": "证据齐备，可以结单",
                "evidence": json.dumps([dict(REF_OK),
                                        {"kind": "measurement", "index": 0}])}),
            FakeLLM.text("已提案")])

        class CrashLLM(FakeLLM):
            def chat(self, messages, tools=None):
                raise KeyboardInterrupt("worker killed")

        orch = duo.DuoOrchestrator(store, j, self.workdir, diag_llm=diag,
                                   review_llm=CrashLLM([]))
        with self.assertRaises(KeyboardInterrupt):
            orch.run(wo)
        hid = j.latest_handoff(wo)["handoff_id"]
        self.assertIsNotNone(hid)
        self.assertIsNone(j.verdict_for(wo, hid))
        # 第 2 次编排（新进程等价物：全新 store/journal/编排器，同一 workdir）
        store2 = self.make_store()
        j2 = self.make_journal()
        diag2 = FakeLLM([])      # 诊断不应再被调用
        rev2 = FakeLLM([
            FakeLLM.tool("r1", "review_proposal", {
                "workorder_id": wo, "decision": "pass", "reasons": "[]"}),
            FakeLLM.text("复核完成")])
        orch2 = duo.DuoOrchestrator(store2, j2, self.workdir, diag_llm=diag2,
                                    review_llm=rev2, reviewer_mode="model")
        out = orch2.run(wo)
        # 恢复后只跑复核：诊断 Agent 未被调用
        self.assertEqual(diag2.calls, [])
        self.assertEqual(out["phase"], "delivered")
        self.assertIn(duo.PHASE_REVIEW, out["phases_run"])
        self.assertNotIn(duo.PHASE_PROPOSAL, out["phases_run"])
        # 同一提案只被签一次：1 条提案 + 1 条裁决（无重复签署）
        self.assertEqual(len(j2.handoffs(wo)), 1)
        self.assertEqual(len(j2.verdicts(wo)), 1)

    def test_handoff_same_round_is_idempotent(self):
        store, order = self.seed_full_circle()
        j = self.make_journal()
        h1 = j.record_handoff(order["id"], 1, "c", [dict(REF_OK)],
                              order["updated"])
        h_dup = j.record_handoff(order["id"], 1, "c-dup", [], "")
        self.assertEqual(h1["handoff_id"], h_dup["handoff_id"])
        self.assertEqual(len(j.handoffs(order["id"])), 1)

    def test_verdict_not_recorded_twice(self):
        """同一提案不会被签两次；改判被拒。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "c", [dict(REF_OK)], order["updated"])
        v1 = duo.review_verdict(store, j, wo, "pass", [])
        v2 = duo.review_verdict(store, j, wo, "pass", [])
        self.assertEqual(v1["verdict_id"], v2["verdict_id"])
        self.assertEqual(len(j.verdicts(wo)), 1)
        with self.assertRaises(duo.DuoError):
            j.record_verdict(j.latest_handoff(wo), "human", [])

    def test_signoff_idempotent_per_signer(self):
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        j.record_signoff(wo, 1, "李技师")
        j.record_signoff(wo, 1, "李技师")
        j.record_signoff(wo, 1, "王技师")
        self.assertEqual(len(j.signoffs(wo)), 2)


# ---------------- 编排器端到端（model 模式脚本化） ----------------

class TestOrchestratorEndToEnd(TmpDirCase):
    def test_full_loop_with_evidence_gap_then_fix(self):
        """主场景：缺单位+错版页码提案 → 复核退回 → 诊断补证 → 复核通过 →
        结单交付；全程留痕（谁提出、谁退回、改了什么）。"""
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        o = store.get(wo)
        o["measurements"][0]["unit"] = ""     # 注入缺陷：缺单位
        store._save(o)
        bad_evidence = json.dumps([dict(REF_WRONG_YEAR),
                                    {"kind": "measurement", "index": 0}])
        good_evidence = json.dumps([dict(REF_OK),
                                    {"kind": "measurement", "index": 1}])
        diag = FakeLLM([
            FakeLLM.tool("d1", "submit_proposal", {
                "workorder_id": wo, "claim": "证据齐备，可以结单",
                "evidence": bad_evidence}),
            FakeLLM.text("已提交1"),
            FakeLLM.tool("d2", "record_test_result", {
                "workorder_id": wo, "item": "燃油压力复测", "value": "380",
                "unit": "kPa", "conclusion": "复测正常"}),
            FakeLLM.tool("d3", "submit_proposal", {
                "workorder_id": wo, "claim": "已补证，可以结单",
                "evidence": good_evidence}),
            FakeLLM.text("已提交2")])
        rev = FakeLLM([
            FakeLLM.tool("r1", "review_proposal", {
                "workorder_id": wo, "decision": "return",
                "reasons": json.dumps([
                    {"code": "manual_version_mismatch", "detail": "引用了2021版页码"},
                    {"code": "missing_unit", "detail": "实测#0缺单位"}])}),
            FakeLLM.text("退回1"),
            FakeLLM.tool("r2", "review_proposal", {
                "workorder_id": wo, "decision": "pass", "reasons": "[]"}),
            FakeLLM.text("通过")])
        orch = duo.DuoOrchestrator(store, j, self.workdir, diag_llm=diag,
                                   review_llm=rev, reviewer_mode="model",
                                   fixture_measurements=True)
        out = orch.run(wo)
        self.assertEqual(out["phase"], "delivered")
        # 全程留痕：两轮提案、一次退回（含原因）、一次通过
        self.assertEqual(len(j.handoffs(wo)), 2)
        vs = j.verdicts(wo)
        self.assertEqual([v["decision"] for v in vs], ["return", "pass"])
        self.assertTrue(any(r["code"] == "manual_version_mismatch"
                            for r in vs[0]["reasons"]))
        # 工单数据被补证修复（改了什么）：新增带单位的复测实测
        final = store.get(wo)
        self.assertTrue(any(m["unit"] == "kPa" for m in final["measurements"]))

    def test_rules_reviewer_rejects_defect_and_human_gate(self):
        """确定性复核（rules）：安全工单 pass 被守门拒绝转人工；签审后结单。"""
        store, order = self.seed_full_circle(safety=True)
        wo = order["id"]
        j = self.make_journal()
        diag = FakeLLM([
            FakeLLM.tool("d1", "submit_proposal", {
                "workorder_id": wo, "claim": "证据齐备，可以结单",
                "evidence": json.dumps([dict(REF_OK),
                                        {"kind": "measurement", "index": 0}])}),
            FakeLLM.text("已提案")])
        orch = duo.DuoOrchestrator(store, j, self.workdir, diag_llm=diag,
                                   reviewer_mode="rules")
        out = orch.run(wo)
        self.assertEqual(out["phase"], duo.PHASE_PENDING_HUMAN)
        self.assertTrue(store.get(wo)["requires_human_review"])
        # Agent 一致同意也不能结单；人工签审后可结单
        with self.assertRaises(Exception):
            store.close_with_case(wo, "燃油压力偏低", ["换泵"], "复测通过",
                                  "agent:diagnostic")
        duo.human_signoff(store, j, wo, "李持证技师")
        closed = store.close_with_case(wo, "燃油压力偏低", ["换泵"], "复测通过",
                                        "agent:diagnostic")
        self.assertEqual(closed["status"], "closed")


class TestDuoToolsInRegistry(TmpDirCase):
    def test_duo_tools_registered(self):
        from miniagent import tools
        for name in duo.DUO_TOOLS:
            self.assertIn(name, tools.REGISTRY)
        rt = tools.ToolRuntime(sandbox=Sandbox(self.workdir, mode="auto"))
        known = rt.readonly_map()
        for name in duo.DUO_TOOLS:
            self.assertIn(name, known)
        # 协作协议工具只读放行（verdict/handoff 是审计记录）；业务写工具仍受限
        self.assertTrue(known["submit_proposal"])
        self.assertFalse(known["record_test_result"])
        self.assertFalse(known["delegate_task"])


class TestReleaseGates(TmpDirCase):
    def test_latest_retest_and_neutral_claim(self):
        store, order = self.seed_full_circle()
        wo = order["id"]
        for conclusion, unit in [("复测失败","kPa"), ("未复测","kPa"),
                                 ("复测正常",""), ("复测不通过","kPa")]:
            with self.subTest(conclusion=conclusion):
                store.add_measurement(wo, "压力复测", "380", unit, conclusion)
                j = self.make_journal()
                if not j.handoffs(wo):
                    j.record_handoff(wo, 1, "请检查", [dict(REF_OK)], order["updated"])
                with self.assertRaisesRegex(duo.DuoError, "retest_missing"):
                    duo.review_verdict(store, j, wo, "pass", [])

    def test_matching_other_year_manual_is_blocked(self):
        store, order = self.seed_full_circle()
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "请检查", [dict(REF_WRONG_YEAR, year=2021)], order["updated"])
        with self.assertRaisesRegex(duo.DuoError, "manual_version_mismatch"):
            duo.review_verdict(store, j, wo, "pass", [])

    def test_new_evidence_requires_new_approval(self):
        store, order = self.seed_full_circle(True)
        wo = order["id"]
        j = self.make_journal()
        j.record_handoff(wo, 1, "结单", [dict(REF_OK)], duo.snapshot(store.get(wo)))
        duo.review_verdict(store, j, wo, "human", [])
        duo.human_signoff(store,j,wo,"技师")
        self.assertEqual(duo.next_phase(j,store.get(wo))["phase"],duo.PHASE_DELIVERABLE)
        store.add_measurement(wo,"压力复测","0","kPa","复测失败")
        self.assertFalse(store.get(wo)["human_signed_by"])
        self.assertEqual(duo.next_phase(j,store.get(wo))["round"],2)
        with self.assertRaisesRegex(duo.DuoError,"变更"):
            duo.review_verdict(store,j,wo,"pass",[])

    def test_invalid_measurement_reference(self):
        for index in (False, 0.4):
            with self.assertRaises(duo.DuoError):
                duo.make_evidence(dict(kind="measurement",index=index))

    def test_stale_signature_and_machine_alias(self):
        store, order = self.seed_full_circle(True)
        j = self.make_journal()
        wo = order["id"]
        j.record_handoff(wo,1,"请签审",[dict(REF_OK)],duo.snapshot(store.get(wo)))
        with self.assertRaises(duo.DuoError):
            duo.human_signoff(store,j,wo," Agent:reviewer")
        store.update(wo,dict(verified_cause="重新核实"))
        with self.assertRaises(duo.DuoError):
            duo.human_signoff(store,j,wo,"技师")
        self.assertEqual(j.signoffs(wo),[])

    def test_delegate_factory_failure_keeps_policy(self):
        from miniagent import subagent
        from unittest.mock import patch
        def broken(wd,permission_mode=None,**kwargs):
            if "tool_policy" in kwargs:
                raise TypeError("factory failure")
            self.fail("retried without tool policy")
        with patch.object(subagent,"AGENT_FACTORY",broken):
            with self.assertRaisesRegex(TypeError,"factory failure"):
                subagent.run_subagent("read",self.workdir,tool_policy=object())
            with self.assertRaisesRegex(TypeError,"factory failure"):
                subagent.run_parallel_readonly(["read"],self.workdir)

    def test_bound_tools(self):
        store, order = self.seed_full_circle()
        orch = duo.DuoOrchestrator(store, self.make_journal(), self.workdir, FakeLLM([]))
        orch.bound_id = order["id"]
        for role in ("diagnostic","reviewer"):
            tools = orch._agent(role,FakeLLM([])).tools.registry
            self.assertEqual(set(tools), {"query_workorder","search_manuals","duo_status","open_evidence",
                "review_proposal" if role=="reviewer" else "submit_proposal"})
            self.assertIn("error",tools["query_workorder"]["handler"](workorder_id="WO-00000000"))

    def test_cancel_at_close_and_missing_case_recovery(self):
        from unittest.mock import patch
        store, order = self.seed_full_circle()
        j = self.make_journal()
        wo = order["id"]
        j.record_handoff(wo,1,"结单",[dict(REF_OK)],duo.snapshot(store.get(wo)))
        duo.review_verdict(store,j,wo,"pass",[])
        orch = duo.DuoOrchestrator(store,j,self.workdir,None,before_close=lambda:False)
        self.assertEqual(orch.run(wo)["reason"],"cancelled")
        self.assertNotEqual(store.get(wo)["status"],"closed")
        orch.before_close = None
        with patch.object(store,"ensure_case",side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                orch.run(wo)
        self.assertEqual(store.search_cases(""),[])
        for _ in range(2):
            self.assertEqual(orch.run(wo)["phase"],"delivered")
        self.assertEqual(len(store.search_cases("")),1)


if __name__ == "__main__":
    unittest.main(verbosity=2)