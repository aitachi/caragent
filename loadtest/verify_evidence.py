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
from collections import Counter, defaultdict
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "loadtest/evidence_20261209"


def pc(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))], 3)


def main():
    S, users_all = {}, []
    expected = {}
    scenario_coverage = True
    expected_rejections = {}
    for tag in ("wen02", "wen03"):
        d = json.load(io.open(f"{BASE}/{tag}_metrics.json", encoding="utf-8"))
        S[tag] = d["summary"]
        users_all.extend(d["users"])
        for u in d["users"]:
            rid = f"{tag}-{u['user']}-r1"
            final = u["final"]
            expected[rid] = (u["user"], "rejected" if final.startswith("reject:") else final)
            index = (int(u["user"][1:]) - 1) % 50
            accepted = not final.startswith("reject:")
            scenario_coverage &= bool(u.get("dup")) == (accepted and index % 7 == 0)
            scenario_coverage &= bool(u.get("second")) == (accepted and index % 5 == 0)
            if not accepted:
                expected_rejections[rid] = final.removeprefix("reject:")
            second = u.get("second")
            if second and second["status"] != 200:
                expected_rejections[rid + "-b"] = second.get("reason")
            if second and second["status"] in (200, 409, 503):
                expected[rid + "-b"] = (u["user"], second.get("final", "done") if second["status"] == 200 else "rejected")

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

    wal = Path(BASE) / "server_state.db-wal"
    if wal.is_file() and wal.stat().st_size:
        raise ValueError("Expected a consolidated evidence snapshot")
    db = sqlite3.connect((Path(BASE) / "server_state.db").resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    runs = [dict(r) for r in db.execute("SELECT * FROM runs")]
    sess = [dict(r) for r in db.execute("SELECT * FROM sessions")]
    evs = [dict(r) for r in db.execute("SELECT run_id, type, ts, payload_json FROM events")]
    print(f"\n=== 服务端 DB：runs={len(runs)} sessions={len(sess)} events={len(evs)} ===")

    rids = [r["request_id"] for r in runs if r["request_id"]]
    inv1 = len(rids) - len(set(rids))

    payloads = {}
    by_run = defaultdict(dict)
    for e in evs:
        by_run[e["run_id"]][e["type"]] = e["ts"]
        payloads[e["run_id"], e["type"]] = json.loads(e["payload_json"])
    sessions_by_id = {s["id"]: s for s in sess}
    ends = defaultdict(list)
    with (Path(BASE) / "server_audit.jsonl").open(encoding="utf8") as stream:
        for line in stream:
            record = json.loads(line)
            if record["event"] == "run_end":
                ends[record["run_id"]].append(record)
    lifecycle = defaultdict(Counter)
    for event in evs:
        lifecycle[event["run_id"]][event["type"]] += 1

    per_sess = defaultdict(list)
    inv3 = inv4 = 0
    for r in runs:
        rid = r["id"]
        ts = by_run[rid]
        counts = lifecycle[rid]
        if r["status"] == "rejected":
            inv3 += counts != {"run.rejected": 1}
            inv3 += payloads.get((rid, "run.rejected"), {}).get("reason") != expected_rejections.get(r["request_id"])
            continue
        # Archived burst: all accepted runs started, including cancellations.
        stages = ("run.queued", "run.started", "run.finished")
        if any(counts[k] != 1 for k in stages):
            inv3 += 1
            continue
        if not ts[stages[0]] <= ts[stages[1]] <= ts[stages[2]]:
            inv3 += 1
        inv3 += payloads[rid, "run.finished"].get("status") != r["status"]
        records = ends.pop(rid, [])
        if len(records) != 1:
            inv4 += 1
            continue
        record = records[0]
        sid = record["session_id"]
        session = sessions_by_id.get(sid)
        if (record["status"] != r["status"] or record["user"] != r["user"]
                or (r["session_id"] and r["session_id"] != sid)):
            inv4 += 1
        if session is None or (session["user"], session["workdir"]) != (r["user"], r["workdir"]):
            inv4 += 1
            continue
        per_sess[session["id"]].append((ts["run.started"], ts["run.finished"]))
    inv4 += len(ends)
    inv2 = 0
    for intervals in per_sess.values():
        end = float("-inf")
        for start, finish in sorted(intervals):
            inv2 += start < end
            end = max(end, finish)
    print("session intervals:", sum(map(len, per_sess.values())),
          "sessions with multiple runs:", sum(len(v) > 1 for v in per_sess.values()))
    actual = {r["request_id"]: (r["user"], r["status"]) for r in runs}
    population = Counter(u["user"] for u in users_all)
    inv5 = (actual != expected or len(runs) != len(expected)
            or population != Counter(f"u{i:03}" for i in range(1, 101))
            or Counter(u["final"] for u in users_all) != finals)
    inv3 += len(set(lifecycle) - {r["id"] for r in runs})

    waits = [round(by_run[r["id"]]["run.started"] - by_run[r["id"]]["run.queued"], 3)
             for r in runs
             if "run.started" in by_run.get(r["id"], {})
             and "run.queued" in by_run.get(r["id"], {})]
    statuses = defaultdict(int)
    for r in runs:
        statuses[r["status"]] += 1
    print("server runs_by_status:", dict(statuses))
    span = max(r["finished"] for r in runs if r["finished"] is not None) - min(r["created"] for r in runs)
    print(f"server_success_per_s: {statuses['done'] / span:.3f} (window={span:.3f}s)")
    print(f"server_queue_wait_s: n={len(waits)} p50={pc(waits,50)} "
          f"p95={pc(waits,95)} p99={pc(waits,99)} max={pc(waits,100)}")

    verdicts = {
        "INV1_request_id_unique": inv1 == 0,
        "INV2_no_same_session_overlap": inv2 == 0,
        "INV3_events_monotonic": inv3 == 0,
        "INV4_session_single_owner": inv4 == 0,
        "INV5_client_server_done_match": inv5 == 0,
        "scheduled_replay_and_second": scenario_coverage,
        "client_terminals": all(u["final"] in ("done", "cancelled", "reject:queue_full")
                                for u in users_all),
        "client_replay": all(d.get("same_run") and d.get("duplicate") and d.get("status") == 200
                             for u in users_all if (d := u.get("dup"))),
        "client_cancel": all(u["final"] == "cancelled" and u["cancel"]["status"] == 200
                             for u in users_all if u.get("cancel")),
        "client_steer": all(u["steer"]["status"] == 200 and
                            (u["final"] == "cancelled" or u.get("steer_seen") is True)
                            for u in users_all if u.get("steer")),
        "client_second": all(
            (d["status"] == 503 and d.get("reason") == "queue_full")
            or (d["status"] == 409 and d.get("reason") == "per_session")
            or (d["status"] == 200 and d.get("final", "done") == "done")
            for u in users_all if (d := u.get("second"))),
    }
    print("\n=== 不变量核验 ===")
    ok = True
    for k, v in verdicts.items():
        print(("PASS" if v else "FAIL"), k)
        ok = ok and v
    if not any(len(v) > 1 for v in per_sess.values()):
        print("COVERAGE: same-session repeat execution absent from burst snapshot")
    print("VERDICT:", "OBSERVED-CHECKS-PASS" if ok else "VIOLATIONS-FOUND")
    db.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
