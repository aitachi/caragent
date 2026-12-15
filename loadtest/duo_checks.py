"""Isolated integration test. Set DUO_ISOLATED=1, CARAGENT_USERS, CARAGENT_DSN,
CARAGENT_WORKDIR and CARAGENT_DUO_BASE for the private test instance.
Only the prefork child holding the tested run's database lease is terminated.
Use alice (admin), bob (operator), carol (viewer) and the scripted model.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path

import psycopg
import psycopg.rows
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BASE = os.environ.get("CARAGENT_DUO_BASE", "http://127.0.0.1:19121")
from miniagent.identity import parse_users
USERS = {v.name: k for k,v in parse_users(Path(os.environ["CARAGENT_USERS"]).read_text()).items()}
DSN = os.environ.get("CARAGENT_DSN", "dbname=caragent_sessions")


def call(method, path, code=200, user="alice", **kw):
    r = requests.request(
        method, BASE + path,
        headers={"X-User": user, "X-Token": USERS[user]}, timeout=15, **kw)
    assert r.status_code == code, (path, r.status_code, r.text[:120])
    return r.json()


def poll(rid, wanted, timeout_s=120):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        r = call("GET", f"/api/run/{rid}")
        if r["status"] in wanted:
            return r
        time.sleep(0.2)
    raise TimeoutError(f"{rid} -> {wanted}")


def events_of(rid):
    return call("GET", f"/api/run/{rid}/events")["events"]


def wait_event(rid, etype, timeout_s=90):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        evs = events_of(rid)
        hit = [e for e in evs if e.get("type") == etype]
        if any(e.get("type")=="end" for e in evs) and not hit:
            raise AssertionError((etype, evs[-1]))
        if hit:
            return hit[-1]
        time.sleep(0.2)
    raise TimeoutError(f"{rid}: 未见事件 {etype}")


def db_rows(sql, args=()):
    with psycopg.connect(DSN, row_factory=psycopg.rows.dict_row) as c:
        with c.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()


def duo_counts(wo_id):
    """按工单号的协作表计数：handoffs / verdicts / signoffs + 最新裁决。"""
    h = db_rows("SELECT count(*) AS n FROM duo_handoffs WHERE workorder_id=%s",
                (wo_id,))[0]["n"]
    vs = db_rows(
        "SELECT decision, count(*) AS n FROM duo_verdicts"
        " WHERE workorder_id=%s GROUP BY decision", (wo_id,))
    s = db_rows("SELECT count(*) AS n FROM duo_signoffs WHERE workorder_id=%s",
                (wo_id,))[0]["n"]
    return {"handoffs": h, "verdicts": sum(v["n"] for v in vs), "signoffs": s,
            "decisions": {v["decision"]: v["n"] for v in vs}}


def kill_celery_children(rid):
    if os.environ.get("DUO_ISOLATED") != "1" or not __debug__:
        raise RuntimeError("仅限隔离测试实例")
    rows = db_rows("SELECT application_name FROM pg_stat_activity WHERE datname=current_database() AND application_name LIKE %s",
                   ("caragent:" + rid + ":%",))
    assert len(rows) == 1
    pid = int(rows[0]["application_name"].split(":")[-1])
    assert pid > 1
    os.kill(pid, signal.SIGKILL)
    return [pid]


def seed_workorder(sid, spec):
    path = f"/api/sessions/{sid}/workorders"
    wo = call("POST", path, json=dict(customer_desc=spec["desc"],model="A200",
              year=2024,powertrain="1.5T", verified_cause="燃油泵压力不足"))["workorder_id"]
    call("POST", path + f"/{wo}/measurements", json={k:v for k,v in spec.items() if k!="desc"})
    return wo


def order_of(sid, wo):
    from miniagent.workorder import WorkOrderStore
    return WorkOrderStore(
        str(Path(os.environ["CARAGENT_WORKDIR"]) / sid)).get(wo)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "loadtest" / "evidence_duo"))
    args = ap.parse_args()
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    log = open(outdir / "checks.log", "w", encoding="utf-8")

    def say(*a):
        line = " ".join(str(x) for x in a)
        print(line)
        log.write(line + "\n")
        log.flush()

    checks = []

    def check(name, cond=True):
        assert cond, name
        checks.append(name)
        say(f"  PASS {name}")

    # ---------------- 场景 A：提案后杀 Worker → 恢复只跑复核 ----------------
    sid_a = call("POST", "/api/new_session")["session_id"]
    wo_a = seed_workorder(sid_a, dict(
        desc="怠速抖动，油耗升高", item="燃油压力复测", value="380",
        unit="kPa", conclusion="复测通过"))
    say(f"A 会话 {sid_a} 工单 {wo_a}")
    run_a = call("POST", "/api/run", json=dict(
        session_id=sid_a, text=f"处理工单 {wo_a}",
        request_id="duo-crash-" + uuid.uuid4().hex[:8],
        workorder_id=wo_a))["run_id"]
    # 等到「提案已提交」（duo_handoff）——诊断代理第一段模拟延迟后落库
    ev = wait_event(run_a, "duo_handoff")
    say(f"A 提案已提交（round={ev.get('round')}）、复核未确认——杀 Worker")
    kids = kill_celery_children(run_a)
    say(f"A 已 kill -9 prefork 子进程 {kids}")
    poll(run_a, {"interrupted", "error"}, timeout_s=30)
    check("A1 Worker 丢失后任务转 interrupted（保留协作状态）",
          call("GET", f"/api/run/{run_a}")["status"] == "interrupted")
    ca = duo_counts(wo_a)
    check("A2 提案已入库、复核未确认（1 提案 0 裁决）",
          ca["handoffs"] == 1 and ca["verdicts"] == 0)
    # 同会话在活跃任务终态后续办（新请求号）
    run_b = call("POST", "/api/run", json=dict(
        session_id=sid_a, text=f"续办工单 {wo_a}",
        request_id="duo-resume-" + uuid.uuid4().hex[:8],
        workorder_id=wo_a))["run_id"]
    rb = poll(run_b, {"done", "error", "interrupted"}, timeout_s=90)
    check("A3 恢复续办完成", rb["status"] == "done")
    roles = [e.get("role") for e in events_of(run_b)
             if e.get("type") == "duo_role_start"]
    check("A4 恢复只跑复核——诊断未重跑", roles == ["reviewer"])
    ca2 = duo_counts(wo_a)
    check("A5 同一提案不会被签两次（幂等：仍 1 提案 1 裁决）",
          ca2["handoffs"] == 1 and ca2["verdicts"] == 1)
    order_a = order_of(sid_a, wo_a)
    check("A6 工单结单交付（复检通过 → 结单回流）",
          order_a["status"] == "closed")
    evs_b = events_of(run_b)
    check("A7 SSE 事件可见（duo_verdict 供续办回放）",
          any(e.get("type") == "duo_verdict" for e in evs_b))

    # ---------------- 场景 B：安全关键工单的人工签审闭环 ----------------
    sid_b = call("POST", "/api/new_session")["session_id"]
    wo_b = seed_workorder(sid_b, dict(
        desc="制动踏板软、制动距离变长（安全关键）", item="制动压力复测",
        value="23", unit="MPa", conclusion="复测通过"))
    say(f"B 会话 {sid_b} 工单 {wo_b}")
    run_c = call("POST", "/api/run", json=dict(
        session_id=sid_b, text=f"处理工单 {wo_b}",
        request_id="duo-safety-" + uuid.uuid4().hex[:8],
        workorder_id=wo_b))["run_id"]
    rc = poll(run_c, {"done", "error", "interrupted"}, timeout_s=90)
    check("B1 双 Agent 协作在安全关键单正常收尾（待人工）", rc["status"] == "done")
    cb = duo_counts(wo_b)
    check("B2 复核裁决 human（Agent 不能代签）",
          cb["verdicts"] == 1 and "human" in cb["decisions"])
    order_b0 = order_of(sid_b, wo_b)
    check("B3 工单置 requires_human_review + pending_review",
          bool(order_b0["requires_human_review"])
          and order_b0["status"] == "pending_review")
    check("B4 无人签审前工单保持开放（签名栏空）",
          order_b0["human_signed_by"] == "")
    # viewer 不能签（403）；未带凭据的查看被拒（401）
    call("POST", f"/api/workorders/{wo_b}/signoff", code=403, user="carol")
    check("B5 viewer 签审被拒（403）", True)
    r401 = requests.get(f"{BASE}/api/workorders/{wo_b}/duo", timeout=10)
    check("B6 协作状态查看需鉴权（401）", r401.status_code == 401)
    # 人工签审（幂等落 PG + 工单签名栏）：会话所有者 alice（admin）
    # 可签；非所有者 operator（bob）被归属门拒（403）
    call("POST", f"/api/workorders/{wo_b}/signoff", code=403, user="bob")
    check("B7 非所有者签审被拒（归属门 403）", True)
    sb = call("POST", f"/api/workorders/{wo_b}/signoff", user="alice")
    check("B8 所有人工签审成功并写入签名栏", sb["human_signed_by"] == "alice")
    call("POST", f"/api/workorders/{wo_b}/signoff", user="alice")
    check("B9 签审幂等（同人同轮仍 1 条）", duo_counts(wo_b)["signoffs"] == 1)
    view = call("GET", f"/api/workorders/{wo_b}/duo", user="alice")
    check("B10 协作状态视图：阶段/历史/签审齐全",
          view["human_signed_by"] == "alice" and view["phase"] == "deliverable")
    # 签审后障碍解除 → 续办结单
    run_d = call("POST", "/api/run", json=dict(
        session_id=sid_b, text=f"签审完毕，结单 {wo_b}",
        request_id="duo-close-" + uuid.uuid4().hex[:8],
        workorder_id=wo_b))["run_id"]
    rd = poll(run_d, {"done", "error", "interrupted"}, timeout_s=90)
    check("B11 签审后障碍解除——续办结单成功", rd["status"] == "done")
    order_b = order_of(sid_b, wo_b)
    check("B12 工单 closed 且签审人入档",
          order_b["status"] == "closed" and order_b["human_signed_by"] == "alice")
    check("B13 同一提案裁决仍只有一次",
          duo_counts(wo_b)["verdicts"] == 1)

    # ---------------- 场景 C：同会话并发（per-session 单活跃） ----------------
    sid_c = call("POST", "/api/new_session")["session_id"]
    wo_c = seed_workorder(sid_c, dict(
        desc="空调不制冷", item="冷媒压力复测", value="1.2",
        unit="MPa", conclusion="复测通过"))
    run_e = call("POST", "/api/run", json=dict(
        session_id=sid_c, text=f"处理工单 {wo_c}",
        request_id="duo-race-" + uuid.uuid4().hex[:8],
        workorder_id=wo_c))["run_id"]
    # 活跃中重复提交（同会话）→ 409 per_session
    call("POST", "/api/run", json=dict(
        session_id=sid_c, text="并发第二单",
        request_id="duo-race2-" + uuid.uuid4().hex[:8],
        workorder_id=wo_c), code=409)
    check("C1 同会话并发提交被拒（409 per_session）", True)
    poll(run_e, {"done", "error", "interrupted"}, timeout_s=120)
    check("C2 首单照常完成（协作继承会话隔离）",
          call("GET", f"/api/run/{run_e}")["status"] == "done")

    sid = call("POST", "/api/new_session")["session_id"]
    wo = seed_workorder(sid, dict(desc="检测压力", item="压力复测",value="0",unit="kPa",conclusion="复测失败"))
    path = f"/api/sessions/{sid}/workorders/{wo}/measurements"
    body = dict(session_id=sid,workorder_id=wo,text="续办")
    sample = dict(item="压力复测",value="380",unit="kPa",conclusion="复测正常")
    call("POST","/api/run",code=403,user="carol",json=body)
    call("POST","/api/run",code=404,json=dict(body,session_id=sid_a))
    call("POST",path,code=404,user="bob",json=sample)
    call("POST",f"/api/workorders/{wo}/signoff",code=409)
    check("D1 拒绝只读提交、跨会话运行、跨用户补证及提前签审")
    key = uuid.uuid4().hex
    def run(**kw):
        return call("POST","/api/run",json=dict(body,**kw))["run_id"]
    rid = run(request_id=key)
    check("D2 同请求幂等", run(request_id=key)==rid)
    call("POST","/api/run",code=409,json=dict(body,workorder_id=wo_b,request_id=key))
    wait_event(rid,"duo_handoff")
    call("POST",path,code=409,json=sample)
    call("POST",f"/api/cancel/{rid}")
    check("D3 运行中取消，不执行复核", poll(rid,{"cancelled","error","done"})["status"]=="cancelled"
          and duo_counts(wo)["verdicts"]==0)
    check("D4 取消后续办，失败复测退回", poll(run(),{"done","error"})["status"]=="done"
          and duo_counts(wo)["decisions"]=={"return":1})
    call("POST",path,json=sample)
    check("D5 补测后重新交接，复核通过", poll(run(),{"done","error"})["status"]=="done"
          and duo_counts(wo)["decisions"]=={"return":1,"pass":1}
          and order_of(sid,wo)["status"]=="closed")
    call("POST",path,code=409,json=sample)
    check("D6 重放不重复裁决，生成两版报告", poll(run(),{"done","error"})["status"]=="done"
          and duo_counts(wo)["verdicts"]==2 and all(
          (Path(os.environ["CARAGENT_WORKDIR"])/sid/"deliverables"/f"{wo}-{name}.md").is_file()
          for name in ("owner","technician")))

    call("GET",f"/api/workorders/{wo}/reports",code=404,user="bob")
    reports = call("GET",f"/api/workorders/{wo}/reports")
    call("POST","/api/run",code=409,json=dict(session_id=sid,text="绕开复核"))
    check("D7 交付物仅所属用户可读，协作会话禁止绕过工单入口",
          all(wo in reports[k] for k in ("owner","technician")))

    if os.getenv("DUO_TEST_POOL") == "2":
        # Fill both prefork slots so cancellation is observable before dispatch.
        jobs = []
        for n in range(3):
            queue_sid = call("POST", "/api/new_session")["session_id"]
            queue_wo = seed_workorder(queue_sid, dict(desc="压力检测",**sample))
            jobs.append((queue_sid,queue_wo))
        first = [run(session_id=s,workorder_id=w) for s,w in jobs[:2]]
        for r in first:
            poll(r, {"running"}, timeout_s=10)
        s,w = jobs[2]
        queued = run(session_id=s,workorder_id=w)
        check("E1 双进程占满时第三单排队", call("GET",f"/api/run/{queued}")["status"]=="queued")
        call("POST",f"/api/cancel/{queued}")
        for r in first:
            assert poll(r,{"done","error"})["status"]=="done"
        check("E2 取消排队任务，空出进程后仍无提案",
              call("GET",f"/api/run/{queued}")["status"]=="cancelled"
              and duo_counts(w)["handoffs"]==0)

    # ---------------- 收尾 ----------------
    result = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "checks": checks, "n": len(checks),
        "pg_tables": {
            "duo_handoffs": db_rows("SELECT * FROM duo_handoffs ORDER BY round"),
            "duo_verdicts": db_rows(
                "SELECT * FROM duo_verdicts ORDER BY created_at"),
            "duo_signoffs": db_rows(
                "SELECT * FROM duo_signoffs ORDER BY signed_at"),
        },
    }
    (outdir / "checks.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1, default=str),
        encoding="utf-8")
    (outdir / "REPORT.md").write_text(_md(result), encoding="utf-8")
    say(f"全部通过：{len(checks)} 项 → {outdir}")


def _md(r: dict) -> str:
    lines = [f"# DuoAgent 生产栈故障注入实测（{r['generated']}）",
             "", "FastAPI + PostgreSQL + Redis + Celery prefork · 隔离部署",
             f"脚本模型延迟参数 {os.environ.get('MINIAGENT_LOADTEST_LATENCY_MS')} ms",
             "", f"**{r['n']} 项检查全过**：", ""]
    lines += [f"- PASS {c}" for c in r["checks"]]
    lines += ["", "## PG 协作表（终态快照）", "",
              f"- duo_handoffs: {len(r['pg_tables']['duo_handoffs'])} 行",
              f"- duo_verdicts: {len(r['pg_tables']['duo_verdicts'])} 行",
              f"- duo_signoffs: {len(r['pg_tables']['duo_signoffs'])} 行",
              "",
              "破坏性操作：仅终止目标任务所属的 prefork 子进程（提案已提交、复核未"
              "确认窗口内）→ 任务 interrupted → 新请求号续办只跑复核 → "
              "幂等约束保证同一提案只被签一次。"]
    return "\n".join(lines)


if __name__ == "__main__":
    main()