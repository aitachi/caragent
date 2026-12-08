"""SQLite 状态存储与会话恢复（H02）。

web 表面层的运行时状态从「内存字典」升级为「SQLite 持久 + 内存缓存」：
- sessions：会话 ID → 用户/workdir/最新 transcript/轮次，服务重启后按原 ID 续聊；
- runs：任务状态机落库（含 request_id 幂等键），重复提交同一请求只生成一次运行；
- writes（核对队列）：任务运行中的写操作逐条入队，正常完成确认、
  中断/取消时保持 open——「结果未知的写操作进入核对流程」。

设计边界：单文件 SQLite（WAL），面向单进程多线程 web 表面层；
不做跨机多写（那是上一级演化），锁粒度 = 全库串行（web 并发闸本就=1）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user TEXT NOT NULL DEFAULT 'local',
    workdir TEXT NOT NULL,
    transcript TEXT NOT NULL DEFAULT '',
    turn INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    request_id TEXT NOT NULL DEFAULT '',
    user TEXT NOT NULL DEFAULT 'local',
    workdir TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    usage_json TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL,
    finished REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_request ON runs(request_id, user);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
CREATE TABLE IF NOT EXISTS writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    workdir TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    created REAL NOT NULL,
    resolved REAL
);
"""

ACTIVE_STATUSES = ("pending", "running", "cancelling", "interrupted")


class Store:
    """线程安全的单文件 SQLite 状态存储。"""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock, self._conn:
            return self._conn.execute(sql, params)

    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ---- sessions ----

    def upsert_session(self, sid: str, user: str, workdir: str,
                       transcript: str, turn: int) -> None:
        now = time.time()
        self._exec(
            "INSERT INTO sessions(id,user,workdir,transcript,turn,created,updated)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET user=excluded.user,"
            " workdir=excluded.workdir, transcript=excluded.transcript,"
            " turn=excluded.turn, updated=excluded.updated",
            (sid, user, workdir, transcript, turn, now, now))

    def get_session(self, sid: str) -> dict | None:
        rows = self._query("SELECT * FROM sessions WHERE id=?", (sid,))
        return rows[0] if rows else None

    def list_sessions(self, user: str | None = None, limit: int = 50) -> list[dict]:
        if user and user != "local":
            rows = self._query(
                "SELECT * FROM sessions WHERE user=? ORDER BY updated DESC LIMIT ?",
                (user, limit))
        else:
            rows = self._query(
                "SELECT * FROM sessions ORDER BY updated DESC LIMIT ?", (limit,))
        return rows

    # ---- runs（含幂等）----

    def create_run(self, run_id: str, session_id: str, request_id: str,
                   user: str, workdir: str, text: str) -> tuple[str, dict]:
        """幂等创建：同一 (request_id, user) 已有运行 → 返回 ("duplicate", 旧运行)。"""
        if request_id:
            rows = self._query(
                "SELECT * FROM runs WHERE request_id=? AND user=? ORDER BY created DESC",
                (request_id, user))
            if rows:
                return "duplicate", rows[0]
        self._exec(
            "INSERT INTO runs(id,session_id,request_id,user,workdir,text,status,"
            "created) VALUES(?,?,?,?,?,?, 'pending', ?)",
            (run_id, session_id, request_id, user, workdir, text, time.time()))
        return "created", self.get_run(run_id)  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict | None:
        rows = self._query("SELECT * FROM runs WHERE id=?", (run_id,))
        return rows[0] if rows else None

    def find_run_by_request(self, request_id: str, user: str) -> dict | None:
        rows = self._query(
            "SELECT * FROM runs WHERE request_id=? AND user=? ORDER BY created DESC",
            (request_id, user))
        return rows[0] if rows else None

    def update_run_status(self, run_id: str, status: str) -> None:
        self._exec("UPDATE runs SET status=? WHERE id=?", (status, run_id))

    def finish_run(self, run_id: str, status: str, result: str = "",
                   error: str = "", usage: dict | None = None) -> None:
        self._exec(
            "UPDATE runs SET status=?, result=?, error=?, usage_json=?, finished=?"
            " WHERE id=?",
            (status, result[:20000], error[:2000],
             json.dumps(usage or {}, ensure_ascii=False), time.time(), run_id))
        # 正常结束 → 该运行登记的写操作全部确认；中断/取消保持 open 待核对
        resolve = "confirmed" if status in ("done", "cancelled") else "open"
        self._exec(
            "UPDATE writes SET status=?, resolved=? WHERE run_id=? AND status='open'",
            (resolve, time.time(), run_id))

    def active_run_of_session(self, session_id: str) -> dict | None:
        rows = self._query(
            "SELECT * FROM runs WHERE session_id=? AND status IN "
            "('pending','running','cancelling') ORDER BY created DESC",
            (session_id,))
        return rows[0] if rows else None

    # ---- 重启恢复 ----

    def recover_interrupted(self) -> list[dict]:
        """服务启动时调用：把崩溃/重启遗留的活跃运行标记为 interrupted。

        这些运行「结果未知」；其已登记写操作保持 open，进入核对队列。
        """
        orphans = self._query(
            "SELECT * FROM runs WHERE status IN ('pending','running','cancelling')")
        for r in orphans:
            self.finish_run(r["id"], "interrupted",
                            error="服务重启时任务中断，执行结果未知，请核对")
        return orphans

    # ---- 写操作核对队列 ----

    def record_write(self, run_id: str, session_id: str, workdir: str,
                     tool: str, args: dict) -> None:
        self._exec(
            "INSERT INTO writes(run_id,session_id,workdir,tool,args_json,status,"
            "created) VALUES(?,?,?,?,?,'open',?)",
            (run_id, session_id, workdir, tool,
             json.dumps(args, ensure_ascii=False)[:4000], time.time()))

    def list_writes(self, status: str = "open", limit: int = 100) -> list[dict]:
        return self._query(
            "SELECT * FROM writes WHERE status=? ORDER BY created DESC LIMIT ?",
            (status, limit))

    def resolve_write(self, write_id: int, status: str,
                      note: str = "") -> None:
        self._exec("UPDATE writes SET status=?, resolved=? WHERE id=?",
                   (status, time.time(), write_id))

    # ---- 统计 ----

    def stats(self) -> dict:
        out = {}
        for table in ("sessions", "runs", "writes"):
            rows = self._query(f"SELECT COUNT(*) AS n FROM {table}")
            out[table] = rows[0]["n"]
        rows = self._query(
            "SELECT status, COUNT(*) AS n FROM runs GROUP BY status")
        out["runs_by_status"] = {r["status"]: r["n"] for r in rows}
        rows = self._query(
            "SELECT status, COUNT(*) AS n FROM writes GROUP BY status")
        out["writes_by_status"] = {r["status"]: r["n"] for r in rows}
        return out
