# -*- coding: utf-8 -*-
"""压测证据交叉核验：客户端指标聚合 + 服务端 SQLite 不变量校验。

不变量（全部应为 0 / 通过）：
  INV1 request_id 全局唯一（幂等无重复执行）
  INV2 同一会话无重叠执行区间（Root Run 串行）
  INV3 事件时间单调（queued ≤ started ≤ finished）
  INV4 会话用户唯一归属（多用户隔离）
  INV5 账实一致：客户端报 done 数 == 服务端 done 数
输出合并指标表 + 核验结论；退出码非 0 = 有不变量被破坏。
"""
import io
import json
import sqlite3
import sys
from collections import defaultdict

BASE = sys.argv[1] if len(sys.argv) > 1 else "loadtest/evidence_20261209"


def pc(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))], 3)


def main():
    S, users_all = {}, []
    for tag in ("wen02", "wen03"):
        d = json.load(io.open(f"{BASE}/{tag}_metrics.json", encoding="utf-8"))
        S[tag] = d["summary"]
        users_all.extend(d["users"])

    finals = defaultdict(int)
    for s in S.values():
        for k, v in s["finals"].items():
            finals[k] += v
    inv = defaultdict(int)
    for s in S.values():
        for k, v in s["invariants"].items():
            inv[k] += v
    submits = [u["submit"] for u in users_all if u.get("submit")]
    e2e = [u["e2e"] for u in users_all if u.get("e2e") is not None
           and u["final"] in ("done", "cancelled")]

    print("=== 客户端合并（100 用户在线突发）===")
    print("finals:", dict(finals))
    print(f"wall_s: max={max(s['wall_s'] for s in S.values())}")
    print(f"submit_ms: p50={pc([x*1000 for x in submits],50)} "
          f"p95={pc([x*1000 for x in submits],95)} "
          f"p99={pc([x*1000 for x in submits],99)}")
    print(f"client_e2e_s: p50={pc(e2e,50)} p95={pc(e2e,95)} p99={pc(e2e,99)} max={pc(e2e,100)}")
    print("invariants:", dict(inv))

    db = sqlite3.connect(f"{BASE}/server_state.db")
    db.row_factory = sqlite3.Row
    runs = [dict(r) for r in db.execute("SELECT * FROM runs")]
    sess = [dict(r) for r in db.execute("SELECT * FROM sessions")]
    evs = [dict(r) for r in db.execute("SELECT run_id, type, ts FROM events")]
    print(f"\n=== 服务端 DB：runs={len(runs)} sessions={len(sess)} events={len(evs)} ===")

    rids = [r["request_id"] for r in runs if r["request_id"]]
    inv1 = len(rids) - len(set(rids))

    by_run = defaultdict(dict)
    for e in evs:
        by_run[e["run_id"]][e["type"]] = e["ts"]
    per_sess = defaultdict(list)
    for r in runs:
        ts = by_run.get(r["id"], {})
        if "run.started" in ts and r["session_id"]:
            fin = ts.get("run.finished", 1e18)
            if fin == 1e18 and r["status"] in ("done", "error", "cancelled"):
                continue
            per_sess[r["session_id"]].append((ts["run.started"], fin))
    inv2 = 0
    for sid, ivs in per_sess.items():
        ivs.sort()
        for i in range(1, len(ivs)):
            if ivs[i][0] < ivs[i - 1][1]:
                inv2 += 1

    inv3 = 0
    for ts in by_run.values():
        if "run.queued" in ts and "run.started" in ts and ts["run.started"] < ts["run.queued"]:
            inv3 += 1
        if "run.started" in ts and "run.finished" in ts and ts["run.finished"] < ts["run.started"]:
            inv3 += 1

    su = defaultdict(set)
    for s in sess:
        su[s["id"]].add(s["user"])
    inv4 = sum(1 for v in su.values() if len(v) > 1)

    # 对账口径：服务端 done = 客户端主任务 done + 被受理的 S2 二发（新会话响应
    # session_id 为空，二发按新会话受理——见 REPORT.md 说明）+ 取证探针任务
    srv_done = sum(1 for r in runs if r["status"] == "done")
    seconds_accepted = sum(
        1 for u in users_all
        if (u.get("second") or {}).get("status") == 200)
    inv5 = abs(srv_done - finals.get("done", 0) - seconds_accepted)

    waits = [round(by_run[r["id"]]["run.started"] - by_run[r["id"]]["run.queued"], 3)
             for r in runs
             if "run.started" in by_run.get(r["id"], {})
             and "run.queued" in by_run.get(r["id"], {})]
    statuses = defaultdict(int)
    for r in runs:
        statuses[r["status"]] += 1
    print("server runs_by_status:", dict(statuses))
    print(f"server_queue_wait_s: n={len(waits)} p50={pc(waits,50)} "
          f"p95={pc(waits,95)} p99={pc(waits,99)} max={pc(waits,100)}")

    verdicts = {
        "INV1_request_id_unique": inv1 == 0,
        "INV2_no_same_session_overlap": inv2 == 0,
        "INV3_events_monotonic": inv3 == 0,
        "INV4_session_single_owner": inv4 == 0,
        "INV5_client_server_done_match": inv5 == 0,
    }
    print("\n=== 不变量核验 ===")
    ok = True
    for k, v in verdicts.items():
        print(("PASS" if v else "FAIL"), k)
        ok = ok and v
    print("VERDICT:", "ALL-PASS" if ok else "VIOLATIONS-FOUND")
    db.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
