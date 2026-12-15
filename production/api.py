"""Distributed HTTP entry point. Every read, mutation and stream is owner-scoped."""

import asyncio
import json
import os
import uuid
from functools import lru_cache
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, StreamingResponse
from redis.exceptions import RedisError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from miniagent.identity import parse_users
from miniagent.web_ui import FORM
from . import state as db

app = FastAPI(title="CarAgent Sessions")


@lru_cache
def users():
    return parse_users(Path(os.environ["CARAGENT_USERS"]).read_text())


def owner(req: Request):
    token = req.headers.get("X-Token") or req.query_params.get("t", "")
    name = req.headers.get("X-User") or req.query_params.get("u", "")
    user = users().get(token)
    if not user or user.name != name:
        raise HTTPException(401, "invalid credentials")
    req.state.actor = user
    return user.name


class Job(BaseModel):
    text: str = Field(min_length=1, max_length=32000)
    session_id: str | None = Field(None, max_length=64)
    request_id: str | None = Field(None, max_length=128)
    # Duo 模式：带工单号的提交在根任务下跑双角色协作（诊断→复核）。
    workorder_id: str | None = Field(None, max_length=16)


def owned(c, rid, user, lock=False):
    r = db.fetch(
        c,
        "SELECT * FROM runs WHERE id=%s AND owner=%s" + (" FOR UPDATE" if lock else ""),
        (rid, user),
    )
    if not r:
        raise HTTPException(404, "run")
    return r


@app.get("/", response_class=HTMLResponse)
def home():
    return FORM


@app.get("/health")
def health():
    with db.pool().connection() as c:
        c.execute("SELECT 1")
    return {"postgres": True, "redis": db.cache.ping()}


@app.post("/api/new_session")
def new(user=Depends(owner)):
    with db.pool().connection() as c:
        return {"ok": True, "session_id": db.session(c, user)["id"]}


@app.get("/api/sessions")
def sessions(user=Depends(owner)):
    with db.pool().connection() as c:
        return {
            "sessions": c.execute(
                "SELECT * FROM sessions WHERE owner=%s ORDER BY created DESC LIMIT 100",
                (user,),
            ).fetchall()
        }


def operator(req):
    actor = req.state.actor
    if actor.name.lower().startswith("agent:") or not {"operator", "admin"}.intersection(actor.roles):
        raise HTTPException(403, "operator required")
    return actor


class Intake(BaseModel):
    model: str = Field(min_length=1, max_length=128)
    year: int = Field(ge=1886, le=2100)
    powertrain: str = Field(max_length=128)
    customer_desc: str = Field(min_length=1, max_length=4096)
    verified_cause: str = Field("", max_length=1024)


class Measurement(BaseModel):
    item: str = Field(min_length=1, max_length=128)
    value: str = Field(min_length=1, max_length=128)
    unit: str = Field(min_length=1, max_length=64)
    conclusion: str = Field(min_length=1, max_length=1024)
    verified_cause: str = Field("", max_length=1024)


def record(req, user, sid, data, wo=None):
    from .duo import _session_store
    operator(req)
    try:
        with db.pool().connection() as c:
            db.idle(c, user, sid)
            store, _ = _session_store(sid)
            fields = data.model_dump()
            cause = fields.pop("verified_cause").strip()
            if not all(str(v).strip() for v in fields.values()):
                raise HTTPException(422, "empty field")
            if wo is None:
                wo = store.create_work_order(dict(fields, operator=user))["id"]
                db.bind(c, sid, wo)
            else:
                if not db.fetch(c, "SELECT 1 FROM duo_orders WHERE session_id=%s AND workorder_id=%s", (sid, wo)):
                    raise KeyError(wo)
                if store.get(wo)["status"] == "closed":
                    raise db.Conflict("closed")
                store.add_measurement(wo, by=user, **fields)
            if cause:
                store.update(wo, {"verified_cause": cause})
            return {"workorder_id": wo, "ok": True}
    except KeyError:
        raise HTTPException(404, "session or workorder")
    except db.Conflict as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/sessions/{sid}/workorders")
def intake(sid: str, data: Intake, req: Request, user=Depends(owner)):
    return record(req, user, sid, data)


@app.post("/api/sessions/{sid}/workorders/{wo}/measurements")
def supplement(sid: str, wo: str, data: Measurement, req: Request, user=Depends(owner)):
    return record(req, user, sid, data, wo)


@app.post("/api/run")
def submit(job: Job, req: Request, user=Depends(owner)):
    if job.workorder_id:
        operator(req)
    bucket = "caragent:rate:" + user
    count = db.cache.eval(
        "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],60) end; return n",
        1,
        bucket,
    )
    if count > int(os.getenv("CARAGENT_RPM", "120")):
        raise HTTPException(429, "rate limit")
    key = job.request_id or req.headers.get("Idempotency-Key") or uuid.uuid4().hex
    try:
        r = db.submit(user, job.text, job.session_id, key,
                      duo_workorder=job.workorder_id or "")
    except KeyError:
        raise HTTPException(404, "session")
    except db.Conflict as exc:
        raise HTTPException(409, str(exc))
    return {
        "ok": True,
        "run_id": r["id"],
        "session_id": r["session_id"],
        "status": r["status"],
    }


@app.get("/api/run/{rid}")
def status(rid: str, user=Depends(owner)):
    key = f"caragent:result:{user}:{rid}"
    try:
        cached = db.cache.get(key)
    except RedisError:
        cached = None
    if cached:
        return json.loads(cached)
    with db.pool().connection() as c:
        r = owned(c, rid, user)
    r["run_id"] = r["id"]
    if r["status"] in db.TERMINAL:
        try:
            db.cache.setex(key, 30, json.dumps(jsonable_encoder(r)))
        except RedisError:
            pass
    return r


@app.post("/api/cancel/{rid}")
def cancel(rid: str, user=Depends(owner)):
    with db.pool().connection() as c:
        r = owned(c, rid, user, True)
        if r["status"] == "queued":
            db.end(c, r, "cancelled")
        elif r["status"] == "running":
            if r["duo_workorder"] and r["steer_closed"]:
                raise HTTPException(409, "closing")
            c.execute("UPDATE runs SET status='cancelling' WHERE id=%s", (rid,))
        return {"ok": True, "status": owned(c, rid, user)["status"]}


def events(key, user, cursor, by_session):
    with db.pool().connection() as c:
        col = "r.session_id" if by_session else "r.id"
        return c.execute(
            f"SELECT e.seq,e.body FROM events e JOIN runs r ON r.id=e.run_id WHERE {col}=%s AND r.owner=%s AND e.seq>%s ORDER BY e.seq LIMIT 256",
            (key, user, cursor),
        ).fetchall()


@app.get("/api/run/{rid}/events")
def history(rid: str, user=Depends(owner), after: int = 0):
    with db.pool().connection() as c:
        owned(c, rid, user)
    return {
        "events": [
            dict(x["body"], id=x["seq"]) for x in events(rid, user, after, False)
        ]
    }


def stream(req, key, user, session):
    with db.pool().connection() as c:
        if session:
            if not db.fetch(
                c, "SELECT 1 FROM sessions WHERE owner=%s AND id=%s", (user, key)
            ):
                raise HTTPException(404, "session")
        else:
            owned(c, key, user)
    try:
        cursor = int(req.headers.get("Last-Event-ID", "0"))
    except ValueError:
        raise HTTPException(400, "cursor")
    if cursor and not session:
        with db.pool().connection() as c:
            last = db.fetch(
                c, "SELECT max(seq) AS last FROM events WHERE run_id=%s", (key,)
            )
            if owned(c, key, user)["status"] in db.TERMINAL and cursor >= (
                last["last"] or 0
            ):
                from fastapi.responses import Response

                return Response(status_code=204)

    async def send():
        nonlocal cursor
        yield ": online\n\n"
        while True:
            rows = await asyncio.to_thread(events, key, user, cursor, session)
            for row in rows:
                cursor = row["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(row['body'], ensure_ascii=False)}\n\n"
                if row["body"]["type"] == "end":
                    return
            if not rows:
                yield ": heartbeat\n\n"
                await asyncio.sleep(0.35)

    return StreamingResponse(
        send(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/stream/{rid}")
def run_stream(req: Request, rid: str, user=Depends(owner)):
    return stream(req, rid, user, False)


@app.get("/api/sessions/{sid}/stream")
def session_stream(req: Request, sid: str, user=Depends(owner)):
    return stream(req, sid, user, True)


@app.get("/api/sessions/{sid}/checkpoint")
def checkpoint(sid: str, user=Depends(owner)):
    with db.pool().connection() as c:
        row = db.fetch(
            c,
            "SELECT s.id,s.turn,coalesce(p.messages,'[]'::jsonb) AS messages FROM sessions s LEFT JOIN checkpoints p ON s.id=p.session_id WHERE s.id=%s AND s.owner=%s",
            (sid, user),
        )
        if not row:
            raise HTTPException(404, "session")
        return row


class Guidance(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@app.post("/api/steer/{rid}")
def steer(rid: str, note: Guidance, user=Depends(owner)):
    with db.pool().connection() as c:
        r = owned(c, rid, user, True)
        if r["duo_workorder"] or r["status"] not in {"queued", "running"} or r["steer_closed"]:
            raise HTTPException(409, "steer_closed")
        c.execute(
            "UPDATE runs SET steering=array_append(steering,%s) WHERE id=%s",
            (note.text, rid),
        )
        db.event(c, rid, "steered")
        return {"ok": True}


@app.post("/api/workorders/{wo_id}/signoff")
def workorder_signoff(wo_id: str, req: Request, user=Depends(owner)):
    """Duo 人工签审：operator/admin（人工主体）可签；viewer 403；
    Agent 主体在数据层被拒（agent:* 不可代签）。幂等。"""
    u = operator(req)
    roles = set(u.roles) if u else set()
    try:
        from .duo import signoff_api
        order = signoff_api(wo_id.strip().upper(), user, roles)
    except KeyError:
        raise HTTPException(404, "workorder")
    except db.Conflict as exc:
        raise HTTPException(409, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    return {"ok": True, "workorder": order["id"],
            "human_signed_by": order["human_signed_by"],
            "status": order["status"]}


@app.get("/api/workorders/{wo_id}/reports")
def reports(wo_id: str, user=Depends(owner)):
    from .duo import workorder_session, _session_store
    from miniagent.deliverables import technician_report, owner_report
    found = workorder_session(wo_id)
    if not found or found[1] != user:
        raise HTTPException(404, "workorder")
    store, _ = _session_store(found[0])
    if store.get(wo_id)["status"] != "closed":
        raise HTTPException(409, "not delivered")
    return dict(technician=technician_report(store, wo_id), owner=owner_report(store, wo_id))


@app.get("/api/workorders/{wo_id}/duo")
def workorder_duo(wo_id: str, user=Depends(owner)):
    """协作状态：当前阶段/谁在等谁/历史裁决与理由/签审（owner 域内）。"""
    try:
        from .duo import duo_view
        return {"ok": True, **duo_view(wo_id.strip().upper(), user)}
    except KeyError:
        raise HTTPException(404, "workorder")
    except PermissionError as exc:
        raise HTTPException(403, str(exc))


@app.exception_handler(RedisError)
async def redis_unavailable(req, exc):
    return JSONResponse(
        {"detail": "broker unavailable; retry with the same request ID"},
        status_code=503,
        headers={"Retry-After": "2"},
    )


@app.post("/api/query")
async def query(job: Job, req: Request, user=Depends(owner)):
    run = await asyncio.to_thread(submit, job, req, user)
    for _ in range(2400):
        row = await asyncio.to_thread(status, run["run_id"], user)
        if row["status"] in db.TERMINAL:
            return {"ok": row["status"] == "done", **row}
        await asyncio.sleep(0.25)
    return JSONResponse(run, status_code=202)


def admin(user=Depends(owner)):
    if not any(u.name == user and "admin" in u.roles for u in users().values()):
        raise HTTPException(403, "admin required")
    return user


@app.get("/api/queue")
@app.get("/api/stats")
def stats(user=Depends(admin)):
    with db.pool().connection() as c:
        counts = {
            r["status"]: r["n"]
            for r in c.execute("SELECT status,count(*) AS n FROM runs GROUP BY status")
        }
        return {
            "ok": True,
            "runs": counts,
            "sessions": db.fetch(c, "SELECT count(*) AS n FROM sessions")["n"],
        }


@app.get("/api/audit")
def audit(user=Depends(admin)):
    with db.pool().connection() as c:
        return {
            "ok": True,
            "events": c.execute(
                "SELECT seq,run_id,body FROM events ORDER BY seq DESC LIMIT 200"
            ).fetchall(),
        }


@app.get("/api/writes")
def writes(status: str = "open", user=Depends(admin)):
    with db.pool().connection() as c:
        return {
            "ok": True,
            "writes": c.execute(
                "SELECT * FROM writes WHERE status=%s ORDER BY id DESC LIMIT 100",
                (status,),
            ).fetchall(),
        }


class Resolution(BaseModel):
    status: str


@app.post("/api/writes/{wid}/resolve")
def resolve_write(wid: int, body: Resolution, user=Depends(admin)):
    if body.status not in {"confirmed", "rolled_back"}:
        raise HTTPException(400, "invalid status")
    with db.pool().connection() as c:
        r = db.fetch(
            c,
            "UPDATE writes SET status=%s WHERE id=%s AND status='open' RETURNING run_id",
            (body.status, wid),
        )
        if not r:
            raise HTTPException(409, "missing or resolved")
        db.event(c, r["run_id"], "write_resolved", actor=user, status=body.status)
        return {"ok": True}
