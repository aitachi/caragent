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
    status TEXT NOT NULL DEFAULT 'active',
    version INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    request_id TEXT NOT NULL DEFAULT '',
    user TEXT NOT NULL DEFAULT 'local',
    workdir TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    usage_json TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL,
    finished REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_request ON runs(request_id, user);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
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

# 活跃态含 queued：排队中的任务同样占用「同会话单 root run / 每用户并发」配额
ACTIVE_STATUSES = ("queued", "pending", "running", "cancelling", "interrupted")


class StaleVersionError(Exception):
    """乐观锁冲突：会话版本已被其他写入方推进（Lost Update 防护）。"""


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
        try:   # F5：WAL——多线程读写并发下减少写锁阻塞
            with self._lock, self._conn:
                self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        self._migrate()

    def _migrate(self) -> None:
        """旧库平滑升级：补 sessions.status / sessions.version 两列。"""
        with self._lock:
            cols = {r["name"] for r in
                    self._conn.execute("PRAGMA table_info(sessions)")}
        for col, ddl in (("status",
                          "ALTER TABLE sessions ADD COLUMN status "
                          "TEXT NOT NULL DEFAULT 'active'"),
                         ("version",
                          "ALTER TABLE sessions ADD COLUMN version "
                          "INTEGER NOT NULL DEFAULT 1")):
            if col not in cols:
                with self._lock, self._conn:
                    self._conn.execute(ddl)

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

    # ---- sessions（含乐观锁版本） ----

    def upsert_session(self, sid: str, user: str, workdir: str,
                       transcript: str, turn: int,
                       expected_version: int | None = None) -> int:
        """写入会话映射，返回新版本号。

        expected_version 给定时做乐观锁：版本不匹配抛 StaleVersionError
        （防多写入方 Lost Update）。None = 无条件写（向后兼容）。
        """
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT version FROM sessions WHERE id=?", (sid,)).fetchone()
            cur_version = row["version"] if row else 0
            if expected_version is not None and row is not None \
                    and int(row["version"]) != int(expected_version):
                raise StaleVersionError(
                    f"session {sid} 版本冲突：期望 {expected_version}，"
                    f"当前 {row['version']}")
            new_version = cur_version + 1
            with self._conn:
                self._conn.execute(
                    "INSERT INTO sessions(id,user,workdir,transcript,turn,"
                    "created,updated,version) VALUES(?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(id) DO UPDATE SET user=excluded.user,"
                    " workdir=excluded.workdir, transcript=excluded.transcript,"
                    " turn=excluded.turn, updated=excluded.updated,"
                    " version=excluded.version",
                    (sid, user, workdir, transcript, turn, now, now, new_version))
        return new_version

    def get_session(self, sid: str) -> dict | None:
        rows = self._query("SELECT * FROM sessions WHERE id=?", (sid,))
        return rows[0] if rows else None

    def list_sessions(self, user: str | None = None, limit: int = 50,
                      status: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM sessions", []
        conds = []
        if user and user != "local":
            conds.append("user=?")
            params.append(user)
        if status:
            conds.append("status=?")
            params.append(status)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY updated DESC LIMIT ?"
        params.append(limit)
        return self._query(sql, tuple(params))

    def close_session(self, sid: str, user: str) -> bool:
        """归档会话（生命周期终点；transcript 保留可审计）。"""
        row = self.get_session(sid)
        if row is None:
            return False
        if user != "local" and row["user"] != user:
            return False
        self._exec("UPDATE sessions SET status='archived', updated=? WHERE id=?",
                   (time.time(), sid))
        return True

    def cleanup_sessions(self, ttl_days: int = 30) -> int:
        """会话 TTL 清理：归档超过 ttl_days 的会话行（transcript 文件另由
        session.cleanup_old_sessions 处理）。返回清理数。"""
        cutoff = time.time() - ttl_days * 86400
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM sessions WHERE status='archived' AND updated<?",
                (cutoff,))
            n = cur.rowcount
        return max(0, n)

    # ---- runs（含幂等）----

    def create_run(self, run_id: str, session_id: str, request_id: str,
                   user: str, workdir: str, text: str) -> tuple[str, dict]:
        """幂等创建：同一 (request_id, user) 已有运行 → 返回 ("duplicate", 旧运行)。"""
        with self._lock, self._conn:
            inserted = self._conn.execute(
                "INSERT INTO runs(id,session_id,request_id,user,workdir,text,status,created) "
                "SELECT ?,?,?,?,?,?,'pending',? WHERE ?='' OR NOT EXISTS "
                "(SELECT 1 FROM runs WHERE request_id=? AND user=?)",
                (run_id, session_id, request_id, user, workdir, text, time.time(),
                 request_id, request_id, user))
            if inserted.rowcount:
                row = self._conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
                return "created", dict(row)
            row = self._conn.execute(
                "SELECT * FROM runs WHERE request_id=? AND user=? ORDER BY created DESC LIMIT 1",
                (request_id, user)).fetchone()
            return "duplicate", dict(row)

    def get_run(self, run_id: str) -> dict | None:
        rows = self._query("SELECT * FROM runs WHERE id=?", (run_id,))
        return rows[0] if rows else None

    def find_run_by_request(self, request_id: str, user: str) -> dict | None:
        rows = self._query(
            "SELECT * FROM runs WHERE request_id=? AND user=? ORDER BY created DESC",
            (request_id, user))
        return rows[0] if rows else None

    def bind_run_session(self, run_id: str, sid: str) -> None:
        self._exec("UPDATE runs SET session_id=? WHERE id=?", (sid, run_id))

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

    def active_run_of_session(self, session_id: str,
                              exclude_run: str = "",
                              before_created: float | None = None, *,
                              before_run_id: str | None = None) -> dict | None:
        """会话内更早创建的活跃 Run（F1 时间戳准入：早创建者胜）。

        before_created 给定时只统计 created < before_created 的行——并发双提交
        场景下，双方互见对方 queued 行但各自只认「比我早」的，最早者必然通过，
        消灭「互相拒绝」竞态。
        """
        sql = ("SELECT * FROM runs WHERE session_id=? AND id<>? AND status IN "
               "('queued','pending','running','cancelling')")
        params: list = [session_id, exclude_run]
        if before_run_id is not None:
            sql += " AND rowid < (SELECT rowid FROM runs WHERE id=?)"
            params.append(before_run_id)
        if before_created is not None:
            sql += " AND created<?"
            params.append(before_created)
        sql += " ORDER BY created DESC"
        rows = self._query(sql, tuple(params))
        return rows[0] if rows else None

    def active_runs_of_user(self, user: str,
                            exclude_run: str = "",
                            before_created: float | None = None, *,
                            before_run_id: str | None = None) -> list[dict]:
        """每用户并发配额的判定基准（queued 也占用配额；时间戳规则同上）。"""
        sql = ("SELECT * FROM runs WHERE user=? AND id<>? AND status IN "
               "('queued','pending','running','cancelling')")
        params: list = [user, exclude_run]
        if before_run_id is not None:
            sql += " AND rowid < (SELECT rowid FROM runs WHERE id=?)"
            params.append(before_run_id)
        if before_created is not None:
            sql += " AND created<?"
            params.append(before_created)
        sql += " ORDER BY created DESC"
        return self._query(sql, tuple(params))

    def mark_running_if_active(self, run_id: str) -> bool:
        """F2：queued/pending → running 的条件迁移；cancelling 保持不变。

        取消发生在排队期间时，Worker 启动不得把 cancelling 覆盖回 running。
        返回是否发生迁移。
        """
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE runs SET status='running' WHERE id=? AND status IN "
                "('queued','pending')", (run_id,))
            return cur.rowcount > 0

    # ---- 事件账本（Event Store：断线重连后按 run 回放） ----

    def record_event(self, run_id: str, etype: str, **payload) -> None:
        self._exec(
            "INSERT INTO events(run_id,type,payload_json,ts) VALUES(?,?,?,?)",
            (run_id, etype,
             json.dumps(payload, ensure_ascii=False)[:8000], time.time()))

    def list_events(self, run_id: str, limit: int = 200) -> list[dict]:
        rows = self._query(
            "SELECT * FROM events WHERE run_id=? ORDER BY ts ASC, id ASC "
            "LIMIT ?", (run_id, limit))
        for r in rows:
            try:
                r["payload"] = json.loads(r.pop("payload_json") or "{}")
            except json.JSONDecodeError:
                r["payload"] = {}
        return rows

    def cleanup_events(self, ttl_days: int = 7) -> int:
        """F8：事件账本保留期清理（默认 7 天）。返回删除数。"""
        cutoff = time.time() - ttl_days * 86400
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM events WHERE ts<?", (cutoff,))
            return max(0, cur.rowcount)

    # ---- 重启恢复 ----

    def recover_interrupted(self) -> list[dict]:
        """服务启动时调用：把崩溃/重启遗留的活跃运行标记为 interrupted。

        这些运行「结果未知」；其已登记写操作保持 open，进入核对队列。
        """
        orphans = self._query(
            "SELECT * FROM runs WHERE status IN "
            "('queued','pending','running','cancelling')")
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


class SessionManager:
    """会话管理门面：创建 / 检索（按用户）/ 生命周期 / 归属校验 / TTL 清理。

    Session ID 只是标识符不是凭证——每次读写都以 user 做归属校验（H03）。
    """

    def __init__(self, store: Store):
        self.store = store

    def create(self, sid: str, user: str, workdir: str) -> dict:
        self.store.upsert_session(sid, user, workdir, "", 0)
        return self.store.get_session(sid)  # type: ignore[return-value]

    def resolve(self, sid: str, user: str) -> dict | None:
        """按用户解析会话：不存在或非本人（且非本地管理员）→ None。"""
        row = self.store.get_session(sid)
        if row is None:
            return None
        if user != "local" and row["user"] != user:
            return None
        return row

    def list_for_user(self, user: str, limit: int = 50) -> list[dict]:
        return self.store.list_sessions(user=user, limit=limit,
                                        status="active")

    def close(self, sid: str, user: str) -> bool:
        return self.store.close_session(sid, user)

    def cleanup(self, ttl_days: int = 30) -> int:
        return self.store.cleanup_sessions(ttl_days)
