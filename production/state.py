"""PostgreSQL is authoritative. Each transition and its event commit together."""

import os
import uuid
from functools import lru_cache
from pathlib import Path
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from redis import Redis

DSN = os.getenv("CARAGENT_DSN", "dbname=caragent_sessions")
BROKER = os.getenv("CARAGENT_REDIS", "redis://127.0.0.1:6379/13")
TERMINAL = {"done", "error", "cancelled", "interrupted", "rejected"}
cache = Redis.from_url(BROKER, socket_connect_timeout=2, socket_timeout=2)


@lru_cache
def pool():
    return ConnectionPool(
        DSN, min_size=1, max_size=8, timeout=10, kwargs={"row_factory": dict_row}
    )


def fetch(c, sql, args=()):
    return c.execute(sql, args).fetchone()


def event(c, rid, kind, **data):
    c.execute(
        "INSERT INTO events(run_id,body) VALUES(%s,%s)",
        (rid, Jsonb(dict(type=kind, **data))),
    )


class Conflict(Exception):
    pass


def session(c, owner, sid=None):
    if sid:
        obj = fetch(
            c,
            "SELECT * FROM sessions WHERE id=%s AND owner=%s FOR UPDATE",
            (sid, owner),
        )
        if not obj:
            raise KeyError(sid)
        return obj
    return fetch(
        c,
        "INSERT INTO sessions(id,owner) VALUES(%s,%s) RETURNING *",
        (uuid.uuid4().hex, owner),
    )


def submit(owner, text, sid, key, duo_workorder=""):
    with pool().connection() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (owner,))
        prior = fetch(
            c, "SELECT * FROM runs WHERE owner=%s AND request_id=%s", (owner, key)
        )
        if prior:
            if prior["text"] != text or (sid and sid != prior["session_id"]):
                raise Conflict("request_id reused with different input")
            return prior
        obj = session(c, owner, sid)
        if fetch(
            c,
            "SELECT id FROM runs WHERE session_id=%s AND status IN ('queued','running','cancelling')",
            (obj["id"],),
        ):
            raise Conflict("per_session")
        if fetch(
            c,
            "SELECT count(*) AS n FROM runs WHERE owner=%s AND status IN ('queued','running','cancelling')",
            (owner,),
        )["n"] >= int(os.getenv("CARAGENT_USER_RUNS", "5")):
            raise Conflict("per_user")
        row = fetch(
            c,
            "INSERT INTO runs(id,session_id,owner,request_id,text,duo_workorder) VALUES(%s,%s,%s,%s,%s,%s) RETURNING *",
            (uuid.uuid4().hex, obj["id"], owner, key, text, duo_workorder),
        )
        event(c, row["id"], "queued", session_id=obj["id"])
        return row


def end(c, r, status, result="", error="", usage=None):
    c.execute(
        "UPDATE runs SET status=%s,result=%s,error=%s,finished=clock_timestamp() WHERE id=%s",
        (status, result, error, r["id"]),
    )
    event(
        c,
        r["id"],
        "end",
        status=status,
        result=result,
        error=error,
        usage=usage or {},
        session_id=r["session_id"],
    )


if __name__ == "__main__":
    with pool().connection() as c:
        c.execute(Path(__file__).with_name("schema.sql").read_text())
