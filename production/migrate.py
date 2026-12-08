"""Pipe a read-only legacy snapshot into PostgreSQL; reruns use a transaction marker."""

import json
import sqlite3
import sys
import uuid
from pathlib import Path


def export(path):
    from miniagent.session import Transcript

    c = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    if c.execute("pragma integrity_check").fetchone()[0] != "ok":
        raise ValueError("invalid legacy snapshot")
    tables = {
        t: [dict(row) for row in c.execute("select * from " + t)]
        for t in ("sessions", "runs", "events", "writes")
    }
    for row in tables["sessions"]:
        p = row["transcript"]
        if p and not Path(p).is_file():
            raise FileNotFoundError(p)
        row["messages"] = Transcript(p).reconstruct_messages() if p else []
    json.dump(tables, sys.stdout)


def ingest():
    from psycopg.types.json import Jsonb
    from .state import pool, fetch, event

    src = json.load(sys.stdin)
    with pool().connection() as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS legacy_snapshot(id int PRIMARY KEY, data jsonb NOT NULL)"
        )
        if fetch(c, "SELECT 1 FROM legacy_snapshot WHERE id=1"):
            return
        c.execute("INSERT INTO legacy_snapshot VALUES(1,%s)", (Jsonb(src),))
        # The old first-turn run can have an empty sid; match its owner AND workspace.
        by_dir = {}
        owners = {}
        for s in src["sessions"]:
            sid = s["id"]
            by_dir[s["user"], s["workdir"]] = sid
            owners[sid] = s["user"]
            c.execute(
                "INSERT INTO sessions(id,owner,turn,created) VALUES(%s,%s,%s,to_timestamp(%s))",
                (sid, s["user"], s["turn"], s["created"]),
            )
            c.execute(
                "INSERT INTO checkpoints VALUES(%s,%s,%s)",
                (sid, s["turn"], Jsonb(s["messages"])),
            )
        for r in src["runs"]:
            sid = r["session_id"]
            if owners.get(sid) != r["user"]:
                sid = by_dir.get((r["user"], r["workdir"]))
            if not sid:
                sid = uuid.uuid5(uuid.NAMESPACE_URL, "caragent-legacy:" + r["id"]).hex
                c.execute(
                    "INSERT INTO sessions(id,owner) VALUES(%s,%s)", (sid, r["user"])
                )
            status = (
                r["status"]
                if r["status"] in ("done", "error", "cancelled", "rejected")
                else "interrupted"
            )
            c.execute(
                """INSERT INTO runs(id,session_id,owner,request_id,text,status,result,error,created,finished)
                      VALUES(%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s))""",
                (
                    r["id"],
                    sid,
                    r["user"],
                    r["request_id"] or r["id"],
                    r["text"],
                    status,
                    r["result"],
                    r["error"],
                    r["created"],
                    r["finished"],
                ),
            )
        for e in sorted(src["events"], key=lambda x: x["id"]):
            event(
                c,
                e["run_id"],
                e["type"],
                legacy_id=e["id"],
                payload=e["payload_json"],
                ts=e["ts"],
            )
        for r in src["runs"]:
            event(
                c,
                r["id"],
                "end",
                status=fetch(c, "SELECT status FROM runs WHERE id=%s", (r["id"],))[
                    "status"
                ],
                result=r["result"],
                error=r["error"],
                usage={},
            )
        print({k: len(v) for k, v in src.items()})


if __name__ == "__main__":
    if len(sys.argv) > 1:
        export(sys.argv[1])
    else:
        ingest()
