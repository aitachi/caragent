"""Reconcile each HTTPS result with run, checkpoint, tool and end events in PostgreSQL."""

import argparse
import json
import math
from pathlib import Path
from production.state import pool


def pct(values):
    v = sorted(values)
    return {str(p): round(v[math.ceil(len(v) * p / 100) - 1], 2) for p in [50, 95, 99]}


def main(path, out):
    waves = [json.loads(x) for x in path.read_text().splitlines()]
    assert sorted((w["rep"], w["n"]) for w in waves) == [
        (r, n) for r in [1, 2, 3] for n in [100, 200, 500]
    ]
    seen, sessions = set(), set()
    with pool().connection() as c:
        for w in waves:
            rows = w["rows"]
            assert w["online"] == w["n"] == len(rows) == w["ok"] and not w["errors"]
            assert len({r["user"] for r in rows}) == w["n"]
            ids = [r["run"] for r in rows]
            sql = """SELECT r.*,p.messages,p.turn,
            (SELECT count(*) FROM events e WHERE e.run_id=r.id AND e.body->>'type'='end') ends,
            (SELECT count(*) FROM events e WHERE e.run_id=r.id AND e.body->>'type'='tool_end') tools
            FROM runs r JOIN checkpoints p ON p.session_id=r.session_id WHERE r.id=ANY(%s)"""
            ledger = {r["id"]: r for r in c.execute(sql, (ids,))}
            for a in rows:
                r = ledger[a["run"]]
                assert r["id"] not in seen and r["session_id"] not in sessions
                assert (
                    r["owner"],
                    r["session_id"],
                    r["attempts"],
                    r["status"],
                    r["ends"],
                    r["turn"],
                ) == (a["user"], a["session"], 1, "done", 1, 1)
                assert r["tools"] >= 1 and [
                    m["content"] for m in r["messages"] if m["role"] == "user"
                ] == [r["text"]]
                assert (
                    abs(
                        (r["started"] - r["created"]).total_seconds() * 1000
                        - a["queue_ms"]
                    )
                    < 0.001
                )
                assert (
                    abs(
                        (r["finished"] - r["started"]).total_seconds() * 1000
                        - a["execution_ms"]
                    )
                    < 0.001
                )
                seen.add(r["id"])
                sessions.add(r["session_id"])
    stats = {}
    for n in [100, 200, 500]:
        selected = [w for w in waves if w["n"] == n]
        items = [a for w in selected for a in w["rows"]]
        stats[n] = dict(
            completed=len(items),
            errors=0,
            online_per_wave=n,
            throughput=round(len(items) / sum(w["wall_s"] for w in selected), 2),
            wave_throughput=[round(w["throughput"], 2) for w in selected],
            **{
                metric: pct([a[metric] for a in items])
                for metric in ["submit_ms", "queue_ms", "execution_ms", "end_ms"]
            },
        )
    out.write_text(json.dumps(dict(verified=len(seen), tiers=stats), indent=2) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("waves", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    main(args.waves, args.out)
