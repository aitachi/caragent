"""Redis delivers run IDs. A PostgreSQL advisory lock fences duplicate deliveries."""

import os
import time
import logging
from pathlib import Path
import psycopg
from celery import Celery
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from miniagent.loop import Agent
from miniagent.identity import User, ToolPolicy, parse_users
from miniagent.runstate import CancelToken
from miniagent.repair import REPAIR_PROMPT
from .state import DSN, BROKER, pool, cache, fetch, event, end, TERMINAL

app = Celery("caragent", broker=BROKER)
app.conf.update(
    task_default_queue="caragent-session",
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
)


class RemoteCancel(CancelToken):
    def __init__(self, rid):
        super().__init__(deadline_s=600)
        self.rid = rid
        self.next_check = 0

    @property
    def requested(self):
        if time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + 0.15
            with pool().connection() as c:
                if (
                    fetch(c, "SELECT status FROM runs WHERE id=%s", (self.rid,))[
                        "status"
                    ]
                    == "cancelling"
                ):
                    self.request("user")
        return super().requested


class RemoteSteer:
    def __init__(self, rid):
        self.rid = rid

    def drain(self, close=False):
        with pool().connection() as c:
            r = fetch(
                c, "SELECT steering FROM runs WHERE id=%s FOR UPDATE", (self.rid,)
            )
            if close or r["steering"]:
                c.execute(
                    "UPDATE runs SET steering='{}',steer_closed=steer_closed OR %s WHERE id=%s",
                    (close, self.rid),
                )
            return r["steering"]

    def close_if_empty(self):
        with pool().connection() as c:
            return bool(
                fetch(
                    c,
                    "UPDATE runs SET steer_closed=true WHERE id=%s AND cardinality(steering)=0 RETURNING id",
                    (self.rid,),
                )
            )


@app.task(name="caragent.execute", acks_late=True)
def execute(rid):
    with psycopg.connect(
        DSN,
        autocommit=True,
        row_factory=dict_row,
        application_name=f"caragent:{rid}:{os.getpid()}",
    ) as guard:
        if not fetch(
            guard, "SELECT pg_try_advisory_lock(hashtextextended(%s,2)) AS ok", (rid,)
        )["ok"]:
            return
        with pool().connection() as c:
            r = fetch(c, "SELECT * FROM runs WHERE id=%s FOR UPDATE", (rid,))
            if not r or r["status"] in TERMINAL:
                return
            if r["status"] != "queued":
                end(
                    c,
                    r,
                    "interrupted",
                    error="Worker lost during execution; inspect side effects before new request.",
                )
                return
            c.execute(
                "UPDATE runs SET status='running',started=clock_timestamp(),attempts=attempts+1 WHERE id=%s",
                (rid,),
            )
            cp = fetch(
                c, "SELECT * FROM checkpoints WHERE session_id=%s", (r["session_id"],)
            )
            turn = fetch(c, "SELECT turn FROM sessions WHERE id=%s", (r["session_id"],))["turn"] + 1
            event(
                c,
                rid,
                "session_start",
                turn=turn,
                task=r["text"],
                session_id=r["session_id"],
            )
        try:
            model = None
            if os.getenv("MINIAGENT_LOADTEST") == "1":
                from miniagent.loadtest import LoadTestLLM

                model = LoadTestLLM()
            wd = Path(os.environ["CARAGENT_WORKDIR"]) / r["session_id"]

            recorded_write = False

            def log(kind, payload):
                nonlocal recorded_write
                with pool().connection() as c:
                    if kind.startswith("duo_"):
                        event(c, rid, kind, **payload)
                        return
                    event(c, rid, kind, tool=payload.get("tool", ""))
                    info = payload.get("structured") or {}
                    if (
                        kind == "tool_end"
                        and info.get("status") == "ok"
                        and not info.get("replay_safe", True)
                    ):
                        recorded_write = True
                        c.execute(
                            "INSERT INTO writes(run_id,tool,args) VALUES(%s,%s,%s)",
                            (rid, payload["tool"], Jsonb(payload.get("args", {}))),
                        )

            token = RemoteCancel(rid)
            if r["duo_workorder"]:
                # Duo 模式：根任务下双角色子任务 + PG 交接日志（同一提案
                # 不会被签两次；崩溃后按 duo 日志恢复阶段）。检查点不写
                # ——协作权威状态在 duo 日志与工单文件；消息落角色代理历史。
                # 模型选择交给 run_duo（loadtest=1 时用角色化脚本 LLM，
                # 否则真实 API 模型）。
                from .duo import run_duo

                result, usage, role_msgs, cp_msgs = run_duo(
                    r, str(wd), None, token, log)
            else:
                agent = Agent(
                    str(wd),
                    permission_mode="auto",
                    llm=model,
                    system_prompt=REPAIR_PROMPT,
                    tool_policy=ToolPolicy(
                        next(
                            (
                                u
                                for u in parse_users(
                                    Path(os.environ["CARAGENT_USERS"]).read_text()
                                ).values()
                                if u.name == r["owner"]
                            ),
                            User(r["owner"], ["viewer"]),
                        )
                    ),
                    on_event={
                        "before_tool": lambda payload: log("tool_start", payload),
                        "after_tool": lambda payload: log("tool_end", payload),
                    },
                )
                if cp:
                    agent.messages = cp["messages"]
                start = len(agent.messages)
                result = agent.run(r["text"], cancel=token, steer=RemoteSteer(rid))
                usage = agent.usage
                role_msgs = agent.messages[start:]
                cp_msgs = agent.messages
            cancelled = token.requested
            with pool().connection() as c:
                current = fetch(
                    c, "SELECT status FROM runs WHERE id=%s FOR UPDATE", (rid,)
                )
                status = (
                    "cancelled"
                    if cancelled or current["status"] == "cancelling"
                    else "done"
                )
                if status == "done":
                    if recorded_write:
                        c.execute(
                            "UPDATE writes SET status='confirmed' WHERE run_id=%s AND status='open'",
                            (rid,),
                        )
                    c.execute(
                        "UPDATE sessions SET turn=%s WHERE id=%s",
                        (turn, r["session_id"]),
                    )
                    if cp_msgs is not None:
                        c.execute(
                            "INSERT INTO checkpoints VALUES(%s,%s,%s) ON CONFLICT(session_id) DO UPDATE SET turn=excluded.turn,messages=excluded.messages",
                            (r["session_id"], turn, Jsonb(cp_msgs)),
                        )
                    for i, m in enumerate(role_msgs):
                        c.execute(
                            "INSERT INTO messages VALUES(%s,%s,%s)", (rid, i, Jsonb(m))
                        )
                event(c, rid, "session_bound", session_id=r["session_id"])
                end(c, r, status, result, usage=usage)
        except Exception as exc:
            logging.exception("run %s failed", rid)
            with pool().connection() as c:
                end(c, r, "error", error=type(exc).__name__)


def dispatch():
    # Rows remain eligible until claimed; a broker outage cannot lose an accepted run.
    while True:
        try:
            with cache.lock("caragent:dispatch", timeout=15, blocking_timeout=1):
                with pool().connection() as c:
                    rows = c.execute("""SELECT id FROM runs WHERE status IN ('queued','running','cancelling')
                        AND (published IS NULL OR published < now()-interval '30 seconds')
                        ORDER BY published NULLS FIRST,created LIMIT 48 FOR UPDATE SKIP LOCKED""").fetchall()
                    for r in rows:
                        execute.apply_async(
                            args=[r["id"]], task_id=r["id"], retry=False
                        )
                        c.execute(
                            "UPDATE runs SET published=clock_timestamp() WHERE id=%s",
                            (r["id"],),
                        )
            if not rows:
                time.sleep(0.05)
        except Exception:
            logging.exception("dispatch retry")
            time.sleep(1)


if __name__ == "__main__":
    dispatch()
