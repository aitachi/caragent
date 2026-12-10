"""CarAgent 端到端回归（H06）：一次接车案件的完整走线（离线 FakeLLM）。

叙事线：建单（含安全关键词）→ 查工单（暴露缺口+复核标记）→ 追问建议 →
适配手册检索（引用带版本页码）→ 记录实测 → 结单回流案例 → 重启续聊。

这组测试是「换模型、改角色提示、改维修工具」后的发布回归基线——失败即
对应能力退化，可按用例名定位。
运行：python tests/test_e2e.py
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import miniagent.repair as _repair  # noqa: E402  注册维修工具
from miniagent import runstate  # noqa: E402
from miniagent import tools  # noqa: E402
from miniagent import workorder as _wo  # noqa: E402
from miniagent import identity as _identity  # noqa: E402
from miniagent.loop import Agent  # noqa: E402
from miniagent.store import Store  # noqa: E402
from miniagent.sandbox import Sandbox  # noqa: E402


class FakeLLM:
    def __init__(self, responses, seen=None):
        self.responses = list(responses)
        self.calls = []
        self.seen = seen if seen is not None else []

    def chat(self, messages, tools=None):
        self.calls.append(messages)
        self.seen.append(messages)
        if not self.responses:
            return {"content": "(fake 兜底)", "tool_calls": [],
                    "finish_reason": "stop", "usage": {}}
        return self.responses.pop(0)


def tc(tid, name, args):
    return {"id": tid, "name": name, "arguments": args}


def tc_resp(tool_calls):
    return {"content": "", "tool_calls": tool_calls,
            "finish_reason": "tool_calls", "usage": {}}


def text_resp(content):
    return {"content": content, "tool_calls": [], "finish_reason": "stop",
            "usage": {}}


FINAL_ANSWER = (
    "【已知事实】工单 WO 存在 P0171，实测长时燃油修正 +18%（过稀成立）。\n"
    "【待确认】燃油压力实测值。\n"
    "【建议检查】按手册测量怠速燃油压力（标准 380-420 kPa）。\n"
    "【依据】《A200 系列维修手册 · 发动机与排放（1.5T）》 v2021-Rev.B "
    "§3 燃油与排放 · P0171 系统过稀 (p.3-12)"
)


class TestRepairE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = self.tmp.name
        tools.bind(sandbox=Sandbox(self.workdir, mode="auto"))
        self.addCleanup(tools.bind, sandbox=None)
        self.store = _wo.WorkOrderStore(self.workdir)
        self.order = self.store.create_work_order({
            "vehicle_id": "V001", "model": "A200", "year": 2021,
            "powertrain": "1.5T", "mileage_km": 52000,
            "customer_desc": "冷车启动抖动，刹车偶尔发软",
            "fault_conditions": "冷车怠速 2 分钟内",
            "dtcs": ["P0171"],
        })
        self.wid = self.order["id"]

    def test_full_intake_to_case_narrative(self):
        seen = []
        llm = FakeLLM([
            tc_resp([tc("t1", "query_workorder",
                        {"workorder_id": self.wid})]),
            tc_resp([tc("t2", "suggest_next_check",
                        {"workorder_id": self.wid})]),
            tc_resp([tc("t3", "search_manuals",
                        {"query": "P0171 过稀", "model": "A200",
                         "year": 2021, "powertrain": "1.5T"})]),
            tc_resp([tc("t4", "record_test_result",
                        {"workorder_id": self.wid, "item": "长时燃油修正",
                         "value": "+18", "unit": "%", "conclusion": "过稀成立"})]),
            text_resp(FINAL_ANSWER.replace("WO", self.wid)),
        ], seen=seen)
        agent = Agent(self.workdir, llm=llm,
                      system_prompt=_repair.REPAIR_PROMPT)
        result = agent.run(f"处理工单 {self.wid}，先自查再给结论")

        # 工具走线：查单 → 追问 → 手册 → 记录
        msgs = agent.transcript.reconstruct_messages()
        tool_calls = [(m.get("tool_calls") or [])[0]["function"]["name"]
                      for m in msgs if m.get("tool_calls")]
        self.assertEqual(tool_calls, ["query_workorder", "suggest_next_check",
                                      "search_manuals", "record_test_result"])
        tool_results = [m["content"] for m in msgs if m.get("role") == "tool"]
        self.assertIn("missing_fields", tool_results[0])       # 查单暴露缺口
        self.assertIn("追问建议", tool_results[1])
        self.assertIn("v2021-Rev.B", tool_results[2])          # 适配版本引用
        self.assertIn("(p.3-12)", tool_results[2])             # 页码引用
        self.assertIn("已记录", tool_results[3])

        # 最终回答：四段式 + 手册引用回到原文
        self.assertIn("【已知事实】", result)
        self.assertIn("【待确认】", result)
        self.assertIn("【建议检查】", result)
        self.assertIn("【依据】", result)
        self.assertIn("v2021-Rev.B", result)

        # 工单状态推进 + 实测落单
        order = self.store.get(self.wid)
        self.assertEqual(order["status"], _wo.STATUS_IN_PROGRESS)
        self.assertEqual(order["measurements"][0]["item"], "长时燃油修正")

        # 安全关键词 → 查单结果带复核标记（技师可据此转 pending_review）
        self.assertIn("复核", tool_results[0])

        # 结单回流：猜测被拒 → 安全关键单需人工签审（Agent 不得代签）→
        # 签审后证实结单入案例库（经注册表执行，runtime 已绑定）
        r = tools.execute("close_workorder",
                          {"workorder_id": self.wid, "verified_cause": "",
                           "retest_result": "", "confirmed_by": "李工"})
        self.assertTrue(r.startswith("error:"))
        from miniagent import duo as _duo
        r = tools.execute("close_workorder",
                          {"workorder_id": self.wid,
                           "verified_cause": "燃油泵压力不足",
                           "repair_actions": "更换燃油泵总成",
                           "retest_result": "怠速 400kPa，路试正常",
                           "confirmed_by": "李工"})
        self.assertIn("人工签审", r)               # 未签审：数据层拒绝
        _duo.human_signoff(self.store, _duo.DuoJournal(self.workdir),
                           self.wid, "李工")
        r = tools.execute("close_workorder",
                          {"workorder_id": self.wid,
                           "verified_cause": "燃油泵压力不足",
                           "repair_actions": "更换燃油泵总成",
                           "retest_result": "怠速 400kPa，路试正常",
                           "confirmed_by": "李工"})
        self.assertIn("已结单", r)
        cases = self.store.search_cases("燃油泵")
        self.assertEqual(len(cases), 1)

    def test_restart_resume_keeps_repair_context(self):
        seen = []
        llm1 = FakeLLM([text_resp("第一轮：已了解工单背景。")], seen=seen)
        agent1 = Agent(self.workdir, llm=llm1,
                       system_prompt=_repair.REPAIR_PROMPT)
        agent1.run(f"开始处理 {self.wid}")
        transcript = agent1.transcript.path

        # 「重启」：丢弃 Agent，用 transcript 重建续聊
        llm2 = FakeLLM([text_resp("第二轮：继续。")], seen=seen)
        agent2 = Agent(self.workdir, llm=llm2,
                       system_prompt=_repair.REPAIR_PROMPT,
                       transcript_path=transcript)
        agent2.run("继续处理")
        flat = json.dumps(seen[-1], ensure_ascii=False)
        self.assertIn(self.wid, flat)          # 记得工单号
        self.assertIn("维修顾问", flat)        # 角色提示仍在（重建一致）


class TestE2EMultiUserConcurrency(unittest.TestCase):
    """多用户会话与并发（调度器 + 身份 + 会话管理 + 指导通道）联演。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = self.tmp.name


    def test_two_users_two_sessions_run_in_parallel_and_isolated(self):
        from miniagent import concurrency as _conc
        from miniagent.store import SessionManager
        import queue as _q

        s = Store(os.path.join(self.workdir, "mu.db"))
        self.addCleanup(s.close)
        mgr = SessionManager(s)
        sched = _conc.TaskScheduler(
            s, limits=_conc.Limits(workers=2, per_user_runs=2, queue_maxlen=10))
        results: dict[str, str] = {}
        ready = _q.Queue()

        def make_work(user, sid):
            def work():
                results[user] = f"{sid}-ok"
                s.finish_run(f"mu-{user}", "done", "ok")
                ready.put(user)
            return work

        for user, sid in (("alice", "musessA"), ("bob", "musessB")):
            mgr.create(sid, user, os.path.join(self.workdir, sid))
            s.create_run(f"mu-{user}", sid, "", user, self.workdir, "t")
            a = sched.submit(f"mu-{user}", user, sid, make_work(user, sid))
            self.assertTrue(a.ok, a.reason)

        got = {ready.get(timeout=8), ready.get(timeout=8)}
        self.assertEqual(got, {"alice", "bob"})      # 两用户并行完成
        sched.wait_idle(timeout=8)
        # 每用户配额在结束后释放
        self.assertEqual(s.active_runs_of_user("alice"), [])
        # 会话归属：旁人解析不到，本人与本地管理员可以
        self.assertIsNone(mgr.resolve("musessA", "mallory"))
        self.assertIsNotNone(mgr.resolve("musessA", "alice"))
        self.assertIsNotNone(mgr.resolve("musessA", "local"))

        # 同会话第二个提交被拒（Root Run 串行）：伪造一个活跃 run
        s.create_run("mu-a2", "musessA", "", "alice", self.workdir, "t2")
        s.update_run_status("mu-a2", "running")
        s.create_run("mu-a3", "musessA", "", "alice", self.workdir, "t3")
        a3 = sched.submit("mu-a3", "alice", "musessA", lambda: None)
        self.assertFalse(a3.ok)
        self.assertEqual(a3.reason, "per_session")
        sched.wait_idle(timeout=8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
