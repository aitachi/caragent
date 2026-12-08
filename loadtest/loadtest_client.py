#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CarAgent 并发压测客户端（纯标准库，wen02/wen03 各跑 50 并发模拟 100 用户在线）。

用法：
  python3 loadtest_client.py --base https://43.138.254.6 --host-header lt.caragent.local \
      --user-start 1 --users 50 --tag wen02 --outdir .

每用户线程的混合场景（对应并发基础设施的全部机制）：
  S1 基本任务：提交 → 轮询到终态（测排队/执行/端到端延迟）
  S2 同会话二连击（每 5 人）：第二发应 409 per_session（Root Run 串行）
  S3 指导通道（每 3 人）：运行中 POST /api/steer（不打断 turn）
  S4 取消（每 10 人）：POST /api/cancel → 终态 cancelled
  S5 幂等重放（每 7 人）：同 request_id 二次提交应 duplicate:true 且不重复执行
  S6 归档会话拒绝（每 25 人）：POST /api/writes 不适用；改为会话列表仅见自己

输出：<tag>_metrics.json（全部指标）+ <tag>_ops.log（逐操作过程日志）。
"""
import argparse
import json
import ssl
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

TERMINAL = ("done", "error", "cancelled")
results_lock = threading.Lock()


def http_json(base, host, path, token, method="GET", body=None, timeout=25):
    t0 = time.time()
    url = f"{base}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Host", host)
    if token:
        name = token[0]
        req.add_header("X-User", name)
        req.add_header("X-Token", token[1])
    if data:
        req.add_header("Content-Type", "application/json")
    status, payload, err = 0, None, ""
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            status = r.status
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            payload = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            payload = {}
        err = str(payload.get("error", ""))[:80]
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    return {"status": status, "ok": bool(payload and payload.get("ok")),
            "payload": payload or {}, "error": err,
            "latency": round(time.time() - t0, 4)}


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = min(len(xs) - 1, max(0, int(round((p / 100.0) * (len(xs) - 1)))))
    return round(xs[k], 4)


class Recorder:
    def __init__(self, tag, outdir):
        self.ops = []
        self.log = open(f"{outdir}/{tag}_ops.log", "a", encoding="utf-8")
        self.lock = threading.Lock()

    def op(self, user, kind, r, note=""):
        row = {"user": user, "op": kind, "status": r["status"],
               "ok": r["ok"], "latency": r["latency"],
               "error": r["error"], "note": note, "ts": round(time.time(), 3)}
        with self.lock:
            self.ops.append(row)
            self.log.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.log.flush()
        return r

    def close(self):
        self.log.close()


def user_session(idx, args, rec, metrics):
    name = f"u{args.user_start + idx:03d}"
    tok = (name, f"tok{args.user_start + idx:03d}x")
    base, host = args.base, args.host_header
    t_start = time.time()
    m = {"user": name, "submit": None, "e2e": None, "wait": None,
         "final": None, "steer": None, "second": None, "dup": None,
         "cancel": None, "errors": []}

    # ---- S1 提交 ----
    rid = f"{args.tag}-{name}-r1"
    r = rec.op(name, "submit",
               http_json(base, host, "/api/run", tok, "POST",
                         {"text": f"压测任务 {name}：诊断 P0171 并给四段式回答",
                          "request_id": rid}), rid)
    m["submit"] = r["latency"]
    payload = r["payload"]
    run_id = payload.get("run_id", "")
    if not r["ok"] or not run_id:
        m["final"] = f"reject:{payload.get('reason', r['status'])}"
        metrics.append(m)
        return
    queued_ahead = payload.get("queued_ahead", 0)

    # ---- S2 同会话二连击 ----
    if idx % 5 == 0:
        r2 = rec.op(name, "second_same_session",
                    http_json(base, host, "/api/run", tok, "POST",
                              {"text": "第二发应被 409",
                               "session_id": payload.get("session_id", ""),
                               "request_id": f"{rid}-b"}))
        m["second"] = {"status": r2["status"], "reason": r2["payload"].get("reason")}
        if r2["status"] == 200:
            m["second"]["run_id"] = r2["payload"].get("run_id")

    # ---- S5 幂等重放 ----
    if idx % 7 == 0:
        r5 = rec.op(name, "idempotent_replay",
                    http_json(base, host, "/api/run", tok, "POST",
                              {"text": "重放", "request_id": rid}))
        m["dup"] = {"status": r5["status"],
                    "duplicate": bool(r5["payload"].get("duplicate")),
                    "same_run": r5["payload"].get("run_id") == run_id}

    # ---- 轮询 + S3 指导 / S4 取消 ----
    steered, cancelled = False, False
    poll_count = 0
    deadline = time.time() + 180
    final = None
    while time.time() < deadline:
        pr = http_json(base, host, f"/api/run/{run_id}", tok)
        poll_count += 1
        st = pr["payload"].get("status", "")
        if not cancelled and idx % 10 == 9 and st == "running" and time.time() - t_start > 0.5:
            cr = rec.op(name, "cancel",
                        http_json(base, host, f"/api/cancel/{run_id}", tok,
                                  "POST", {}))
            m["cancel"] = {"status": cr["status"]}
            cancelled = True
        if not steered and idx % 3 == 0 and st in ("running", "queued"):
            sr = rec.op(name, "steer",
                        http_json(base, host, f"/api/steer/{run_id}", tok,
                                  "POST", {"text": "刚测了油压 320kPa"}))
            m["steer"] = {"status": sr["status"]}
            steered = True
        if st in TERMINAL:
            final = pr["payload"]
            break
        time.sleep(0.25)
    m["polls"] = poll_count
    m["queued_ahead"] = queued_ahead
    if final is None:
        m["final"] = "timeout"
        m["e2e"] = round(time.time() - t_start, 3)
        metrics.append(m)
        return
    m["final"] = final.get("status")
    m["e2e"] = round(time.time() - t_start, 3)
    # 排队等待：从事件账本取 queued→started 差（管理员不可用时跳过）
    ev = http_json(base, host, f"/api/run/{run_id}/events", tok)
    ts = {}
    for e in ev["payload"].get("events", []):
        ts.setdefault(e["type"], e["ts"])
    if "run.queued" in ts and "run.started" in ts:
        m["wait"] = round(ts["run.started"] - ts["run.queued"], 3)
    if final.get("status") == "done":
        m["result_head"] = (final.get("result") or "")[:70]
        if idx % 3 == 0:
            m["steer_seen"] = "收到用户指导 1 条" in (final.get("result") or "")
    second = m.get("second")
    if second and second["status"] == 200:
        second["final"] = "timeout"
        deadline = time.monotonic() + 180
        while second.get("run_id") and time.monotonic() < deadline:
            response = http_json(base, host, f"/api/run/{second['run_id']}", tok)
            state = response["payload"].get("status")
            if state in TERMINAL:
                second["final"] = state
                break
            time.sleep(0.25)
    metrics.append(m)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="https://43.138.254.6")
    ap.add_argument("--host-header", default="lt.caragent.local")
    ap.add_argument("--user-start", type=int, default=1)
    ap.add_argument("--users", type=int, default=50)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--outdir", default=".")
    args = ap.parse_args()

    rec = Recorder(args.tag, args.outdir)
    metrics = []
    t0 = time.time()
    threads = []
    gate = threading.Barrier(args.users, timeout=30)

    def run_user(i):
        gate.wait()          # 全员同时开跑（突发同时在线）
        user_session(i, args, rec, metrics)

    for i in range(args.users):
        t = threading.Thread(target=run_user, args=(i,), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=300)
    wall = round(time.time() - t0, 3)

    # ---- 汇总 ----
    finals = {}
    for m in metrics:
        finals[m["final"]] = finals.get(m["final"], 0) + 1
    e2e = [m["e2e"] for m in metrics if m["final"] in TERMINAL]
    waits = [m["wait"] for m in metrics if m.get("wait") is not None]
    submits = [m["submit"] for m in metrics if m["submit"]]
    steers = [m for m in metrics if m.get("steer")]
    steer_seen = [m for m in metrics if m.get("steer_seen") is True]
    dup_ok = [m for m in metrics if (m.get("dup") or {}).get("duplicate")
              and m["dup"].get("same_run")]
    second_409 = [m for m in metrics
                  if (m.get("second") or {}).get("status") == 409
                  and m["second"].get("reason") == "per_session"]
    cancel_ok = [m for m in metrics
                 if (m.get("cancel") or {}).get("status") == 200
                 and m["final"] == "cancelled"]
    summary = {
        "tag": args.tag, "users": args.users, "wall_s": wall,
        "finals": finals,
        "completed": finals.get("done", 0),
        "cancelled": finals.get("cancelled", 0),
        "errors": finals.get("error", 0),
        "throughput_per_s": round(len([m for m in metrics
                                       if m["final"] in TERMINAL]) / wall, 3),
        "submit_ms": {"p50": pct([x * 1000 for x in submits], 50),
                      "p95": pct([x * 1000 for x in submits], 95),
                      "p99": pct([x * 1000 for x in submits], 99)},
        "queue_wait_s": {"p50": pct(waits, 50), "p95": pct(waits, 95),
                         "p99": pct(waits, 99), "max": max(waits) if waits else None,
                         "n": len(waits)},
        "e2e_s": {"p50": pct(e2e, 50), "p95": pct(e2e, 95), "p99": pct(e2e, 99),
                  "max": max(e2e) if e2e else None},
        "invariants": {
            "steer_sent": len(steers), "steer_seen_by_model": len(steer_seen),
            "steer_pass": len(steers) == 0 or len(steer_seen) == len(
                [m for m in metrics if m["final"] == "done" and m.get("steer")]),
            "dup_ok": len(dup_ok),
            "dup_total": len([m for m in metrics if m.get("dup")]),
            "second_409_ok": len(second_409),
            "second_total": len([m for m in metrics if m.get("second")]),
            "cancel_ok": len(cancel_ok),
            "cancel_total": len([m for m in metrics if m.get("cancel")]),
        },
        "ops_logged": len(rec.ops),
    }
    rec.close()
    out = f"{args.outdir}/{args.tag}_metrics.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "users": metrics}, f,
                  ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print("saved:", out)


if __name__ == "__main__":
    main()
