"""Web 表面层（教程 Ch.8：CLI / ACP 之外的第三种表面）。

GET  /                  查询表单页（对话 + 实时日志面板）
POST /api/query         {"text": "..."} → 在线运行 agent，返回结果/工具轨迹/用量账本
POST /api/run           {"text": ..., "session_id": ...} → 启动带日志任务，返回 {"run_id"}
GET  /api/stream/<id>   SSE 实时事件流（llm/tool/usage/耗时；?t= 令牌鉴权）
GET  /api/run/<id>      任务最终状态 JSON
POST /api/cancel/<id>   请求取消（协作式：当前操作收尾后生效）
GET  /api/audit         审计尾部（仅本地/管理员）

安全边界：并发闸（默认 1，防 API 限速雪崩）+ 输入长度护栏（loop 层已有 20 万字符）
+ 每次请求独立 workdir + 后台 key 只走环境变量（绝不进页面/响应）。
H01：取消令牌贯穿 Agent；H03：MINIAGENT_WEB_USERS 启用后按角色限工具、
会话与运行按用户归属，越权访问拒绝并落审计；H04：工具事件携带结构化状态。
"""
from __future__ import annotations

import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

from . import concurrency as _concurrency
from . import identity as _identity
from .loop import Agent
from .runstate import CancelToken, Steer
from .store import Store
from .telemetry import TaskLedger

# C01：默认维修角色（通用编码角色可用 MINIAGENT_ROLE=general 切换）。
# import 即注册维修工具到全局 REGISTRY；Agent 创建时冻结快照。
_ROLE = os.environ.get("MINIAGENT_ROLE", "repair")
if _ROLE != "general":
    from .repair import REPAIR_PROMPT as _ROLE_PROMPT
    import miniagent.repair as _repair  # noqa: F401  注册工具
    import miniagent.duo as _duo  # noqa: F401  注册双 Agent 协作工具
else:
    _ROLE_PROMPT = None

# 压测模式：MINIAGENT_LOADTEST=1 → 用确定性 LoadTestLLM（不触网不耗 token）
_LOADTEST = os.environ.get("MINIAGENT_LOADTEST", "0") == "1"
if _LOADTEST:
    from .loadtest import LoadTestLLM

MAX_CONCURRENT = int(os.environ.get("MINIAGENT_WEB_CONCURRENCY", "1"))
TASK_TIMEOUT = int(os.environ.get("MINIAGENT_WEB_TIMEOUT", "600"))
WEB_ROOT = os.environ.get("MINIAGENT_WEB_ROOT",
                          os.path.join(tempfile.gettempdir(), "miniagent_web"))

_sem = threading.Semaphore(MAX_CONCURRENT)

_USERS = _identity.parse_users(os.environ.get("MINIAGENT_WEB_USERS", ""))
_AUDIT = _identity.AuditLog(os.path.join(WEB_ROOT, "audit.jsonl"))
_STORE = Store(os.path.join(WEB_ROOT, "state.db"))


def _sched_on_start(job) -> None:
    _STORE.mark_running_if_active(job.run_id)   # F2：cancelling 不被覆盖
    _STORE.record_event(job.run_id, "run.started", user=job.user,
                        session_id=job.session_id)


def _sched_on_end(job) -> None:
    row = _STORE.get_run(job.run_id)
    _STORE.record_event(job.run_id, "run.finished",
                        status=(row or {}).get("status", "?"))


# 多任务并发：调度器 + 队列 + Worker 池 + 分层限流（并发管理层）
_SCHED = _concurrency.TaskScheduler(
    _STORE, on_start=_sched_on_start, on_end=_sched_on_end)

# ---- 带日志任务注册表：run_id -> RunState ----
# run 结果与事件日志全部落在内存 + 独立 workdir 的 transcript；页面刷新后可回捞。
_RUNS: dict[str, "RunState"] = {}
_RUNS_LOCK = threading.Lock()
_RUNS_MAX = 50  # 防内存无界：最多保留最近 50 个已完成任务

# ---- 多轮会话注册表：session_id -> {"agent": Agent, "workdir": str, "user": str} ----
# 同一 session_id 的后续轮次复用同一 Agent 实例：消息列表连续（模型记得
# 上文）、workdir 连续（上一轮创建的文件这一轮还在）。会话绑定创建者（H03）。
_SESSIONS: dict[str, dict] = {}
_SESSIONS_LOCK = threading.Lock()
_SESSIONS_MAX = 20


def _trim_sessions() -> None:
    """会话 LRU：超上限删最老会话（其 Agent 随之可被 GC，transcript 留在磁盘）。"""
    with _SESSIONS_LOCK:
        for sid in list(_SESSIONS)[:max(0, len(_SESSIONS) - _SESSIONS_MAX)]:
            del _SESSIONS[sid]


class RunState:
    """一次后台任务的全部状态：事件队列(多消费者) + 终态。"""

    def __init__(self, run_id: str, workdir: str, text: str,
                 session_id: str | None = None, turn: int = 1,
                 user: str = "local",
                 user_ref: "_identity.User | None" = None):
        self.run_id = run_id
        self.workdir = workdir
        self.text = text
        self.session_id = session_id or ""   # 非空=多轮复用会话
        self.turn = turn                     # 会话内第几轮
        self.user = user                     # 归属用户（H03）
        self.user_ref = user_ref             # User 对象（工具策略用）
        self.cancel = CancelToken(deadline_s=float(
            os.environ.get("MINIAGENT_WEB_RUN_DEADLINE", "0") or 0) or None)
        self.steer = Steer()        # 指导通道：运行中投递，不打断 turn
        self.events: list[dict] = []          # 全量事件（回放用）
        self.subscribers: list[queue.Queue] = []  # SSE 订阅者
        self.status = "queued"   # queued/running/cancelling/done/error/cancelled
        self.result: str = ""
        self.error: str = ""
        self.usage: dict = {}
        self.cost: dict = {}       # H05：用量/耗时分解（ledger.summary()）
        self.started = time.time()
        self.finished: float | None = None
        self._lock = threading.Lock()

    def publish(self, event: dict) -> None:
        """事件落档并广播给所有 SSE 订阅者。"""
        with self._lock:
            self.events.append(event)
            for q in self.subscribers:
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            # 新订阅者先拿历史，再接增量
            for ev in self.events:
                q.put_nowait(ev)
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def finish(self, status: str, result: str = "", error: str = "",
               usage: dict | None = None) -> None:
        if status == "done" and self.cancel.requested:
            status = "cancelled"   # 取消先于正常完成判定时如实标注
        self.status = status
        self.result = result
        self.error = error
        self.usage = usage or {}
        self.finished = time.time()
        end = {"type": "end", "status": status, "run_id": self.run_id,
               "usage": self.usage, "elapsed": round(self.finished - self.started, 2)}
        if error:
            end["error"] = error
        if result:
            end["result"] = result
        self.publish(end)

    def summary(self) -> dict:
        return {"run_id": self.run_id, "status": self.status,
                "text": self.text, "workdir": self.workdir,
                "session_id": self.session_id, "turn": self.turn,
                "user": self.user,
                "usage": self.usage, "result": self.result, "error": self.error,
                "cost": self.cost,
                "elapsed": (round((self.finished or time.time()) - self.started, 2))}


def _trim_runs() -> None:
    """保留最近 _RUNS_MAX 个任务，防止注册表无界增长。"""
    with _RUNS_LOCK:
        if len(_RUNS) <= _RUNS_MAX:
            return
        done_ids = [rid for rid, r in _RUNS.items()
                    if r.status in ("done", "error")]
        for rid in done_ids[:len(_RUNS) - _RUNS_MAX]:
            del _RUNS[rid]


def _fmt_args(args: dict) -> str:
    """工具参数 → 单行展示文本（长值截断）。"""
    parts = []
    for k, v in args.items():
        s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
        if len(s) > 160:
            s = s[:160] + "…"
        parts.append(f"{k}={s}")
    return " ".join(parts)


def run_task_logged(run: RunState, session_id: str | None = None) -> None:
    """跑一轮 agent；通过 hooks 收集 LLM/工具/耗时事件。

    多轮：session_id 已存在 → 复用同一 Agent（消息列表与 workdir 连续）；
    新会话 → 建新 Agent。埋点全部走 Agent 自带的 on_event 机制（进程内
    回调），不侵入 loop 窄腰核心 —— 符合"表面层只挂边上"的设计宪法。
    """
    if run.status != "cancelling":   # F2：排队期取消的任务启动时保持 cancelling
        run.status = "running"
    step_counter = [0]   # 闭包可变：本轮工具调用序号（before/after 配对）
    ledger = TaskLedger()   # H05：任务级预算与用量/耗时分解（子代理/压缩回卷）

    def ev_session_start(payload):
        run.publish({"type": "session_start", "ts": time.time(),
                     "workdir": payload.get("workdir", ""),
                     "task": payload.get("task", "")[:500],
                     "session_id": session_id or "",
                     "turn": run.turn})

    def ev_before_tool(payload):
        step_counter[0] += 1
        run.publish({"type": "tool_start", "ts": time.time(),
                     "step": step_counter[0],
                     "tool": payload.get("tool", "?"),
                     "args": payload.get("args", {}),
                     "preview": _fmt_args(payload.get("args", {}))})

    def ev_after_tool(payload):
        result = str(payload.get("result", ""))
        st = payload.get("structured") or {}
        ok = st.get("status", "ok") == "ok" if st else not (
            result.startswith("error:")
            or result.startswith("permission denied:")
            or result.startswith("blocked by hook:"))
        ev = {"type": "tool_end", "ts": time.time(),
              "step": step_counter[0],
              "tool": payload.get("tool", "?"),
              "ok": ok,
              "result_preview": (result[:1500] + "…") if len(result) > 1500 else result,
              "result_len": len(result)}
        if st:  # H04：结构化错误语义（界面四类 + 可重试 + 产物引用）
            ev.update({"kind": st.get("label", ""),
                       "error_code": st.get("error_code", ""),
                       "retryable": bool(st.get("retryable")),
                       "artifact": st.get("artifact", "")})
        if ok and st and not st.get("replay_safe", True):
            # H02：写操作登记核对队列（正常完成批量确认；中断/取消保持 open）
            _STORE.record_write(run.run_id, session_id or "", run.workdir,
                                payload.get("tool", "?"), payload.get("args") or {})
        run.publish(ev)

    def ev_session_end(payload):
        run.publish({"type": "session_end", "ts": time.time(),
                     "steps": payload.get("steps", 0),
                     "text_preview": str(payload.get("text", ""))[:1500],
                     "turn": run.turn})

    # LLM 调用与用量没有专门 hook → 用轻量子类包一层 chat 计时
    from .llm import LLM

    class LoggedLLM(LLM):
        def chat(self, messages, tools=None):
            t = time.time()
            req_tokens_est = sum(len(str(m.get("content", ""))) for m in messages) // 4
            try:
                resp = super().chat(messages, tools)
            except Exception as e:
                run.publish({"type": "llm_error", "ts": time.time(),
                             "model": self.model,
                             "elapsed": round(time.time() - t, 2),
                             "error": f"{type(e).__name__}: {e}"})
                raise
            u = resp.get("usage") or {}
            run.publish({"type": "llm", "ts": time.time(),
                         "model": self.model,
                         "msg_count": len(messages),
                         "prompt_tokens": u.get("prompt_tokens", 0),
                         "completion_tokens": u.get("completion_tokens", 0),
                         "est_ctx_tokens": req_tokens_est,
                         "tool_calls": [tc.get("name", "?")
                                        for tc in resp.get("tool_calls", [])],
                         "content_preview": (resp.get("content") or "")[:800],
                         "elapsed": round(time.time() - t, 2)})
            return resp

    agent = None
    try:
        # 多轮：同 session_id 复用 Agent 实例（消息列表连续 → 模型记得上文）。
        # H02：内存缓存未命中但 store 有会话（服务重启过）→ 用持久化 transcript
        # 重建 Agent，续聊不丢上下文。
        agent = None
        stored_transcript = ""
        if session_id:
            with _SESSIONS_LOCK:
                entry = _SESSIONS.get(session_id)
                agent = entry["agent"] if entry else None
            if agent is None:
                stored = _STORE.get_session(session_id)
                if stored:
                    stored_transcript = stored.get("transcript") or ""
                    if not os.path.exists(stored_transcript):
                        stored_transcript = ""
        llm_obj = LoadTestLLM() if _LOADTEST else LoggedLLM()
        if agent is not None:
            # 复用：换绑本轮 hook 与 LLM（事件发到本轮 run 的流），
            # 消息列表与 workdir 连续。注意必须换 llm —— 上一轮的 LoggedLLM
            # 闭包捕获的是上一轮的 run，不换会把本轮 llm 事件发错流。
            agent.hooks.clear()
            for ev, fn in (("session_start", ev_session_start),
                           ("before_tool", ev_before_tool),
                           ("after_tool", ev_after_tool),
                           ("session_end", ev_session_end)):
                agent.hooks.on(ev, fn)
            agent.llm = llm_obj
            agent.ledger = ledger
        else:
            agent = Agent(run.workdir, permission_mode="auto", llm=llm_obj,
                          tool_policy=_identity.ToolPolicy(
                              run.user_ref or _identity.LOCAL_USER),
                          system_prompt=_ROLE_PROMPT,
                          transcript_path=stored_transcript or None,
                          ledger=ledger,
                          on_event={"session_start": ev_session_start,
                                    "before_tool": ev_before_tool,
                                    "after_tool": ev_after_tool,
                                    "session_end": ev_session_end})

        result = agent.run(run.text, cancel=run.cancel, steer=run.steer)
        # 会话登记（首轮分配 sid；复用时刷新 LRU 位）；会话绑定创建者
        sid = session_id or uuid.uuid4().hex[:12]
        with _SESSIONS_LOCK:
            _SESSIONS.pop(sid, None)
            _SESSIONS[sid] = {"agent": agent, "workdir": run.workdir,
                              "user": run.user}
        _STORE.bind_run_session(run.run_id, sid)
        run.session_id = sid
        run.publish({"type": "session_bound", "ts": time.time(),
                     "session_id": sid})
        _trim_sessions()
        run.finish("done", result=result, usage=dict(agent.usage))
    except Exception as e:
        run.finish("error", error=f"{type(e).__name__}: {e}")
    finally:
        # H02：运行终态与会话映射落库（重启可恢复；写操作核对队列随终态处置）
        try:
            run.cost = ledger.summary()
        except Exception:
            pass
        turn = run.turn
        stored = _STORE.get_session(run.session_id) if run.session_id else None
        if run.session_id:
            _STORE.upsert_session(run.session_id, run.user, run.workdir,
                                  agent.transcript.path if agent is not None else "",
                                  max(turn, (stored or {}).get("turn", 0)))
        _STORE.finish_run(run.run_id, run.status, run.result, run.error,
                          run.usage)
        _AUDIT.append("run_end", user=run.user, run_id=run.run_id,
                      status=run.status, session_id=run.session_id)
        _trim_runs()


from .web_ui import FORM


def run_task(text: str) -> dict:
    """在独立 workdir 里跑一次 agent，收集结果/工具轨迹/用量。"""
    wd = os.path.join(WEB_ROOT, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                      + "-" + uuid.uuid4().hex[:6])
    os.makedirs(wd, exist_ok=True)
    agent = Agent(wd, permission_mode="auto")
    result = agent.run(text)
    tools: list[str] = []
    for e in agent.transcript.resume():
        if e.get("type") != "message":
            continue
        m = e["message"]
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                tools.append((tc.get("function") or {}).get("name", "?"))
    return {"result": result, "usage": agent.usage,
            "tools": tools, "steps": len(tools)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body: str,
              ctype: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _user(self) -> "_identity.User":
        """鉴权：优先请求头 X-User/X-Token；SSE（EventSource 无法带自定义头）
        支持 ?u=&t= 查询参数。未配置用户表 = 本地单用户。"""
        parsed = urlsplit(self.path)
        if parsed.query:
            qs = parse_qs(parsed.query)
            headers = {"X-User": (qs.get("u") or [""])[0],
                       "X-Token": (qs.get("t") or [""])[0]}
            return _identity.resolve_user(headers, _USERS)
        return _identity.resolve_user(self.headers, _USERS)

    def _owns(self, run: "RunState", user: "_identity.User") -> bool:
        return user.is_local or run.user == user.name

    def _deny_access(self, user: "_identity.User", action: str,
                     run_id: str = "") -> None:
        _AUDIT.append("access_denied", user=user.name, action=action, run_id=run_id)

    def do_GET(self) -> None:
        route = urlsplit(self.path).path
        if route in ("/", "/index.html"):
            self._send(200, FORM)
            return
        if route.startswith("/api/stream/"):
            self._handle_stream(route[len("/api/stream/"):])
            return
        if route.startswith("/api/run/") and route.endswith("/events"):
            run_id = route[len("/api/run/"):-len("/events")]
            user = self._user()
            with _RUNS_LOCK:
                run = _RUNS.get(run_id)
            owner = run.user if run is not None else \
                (_STORE.get_run(run_id) or {}).get("user")
            if owner is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and owner != user.name:
                self._deny_access(user, "read_events", run_id)
                return self._json(403, {"ok": False, "error": "无权访问该任务"})
            return self._json(200, {"ok": True,
                                    "events": _STORE.list_events(run_id)})
        if route.startswith("/api/run/"):
            run_id = route[len("/api/run/"):]
            user = self._user()
            with _RUNS_LOCK:
                run = _RUNS.get(run_id)
            if run is not None:
                if not self._owns(run, user):
                    self._deny_access(user, "read_run", run_id)
                    return self._json(403, {"ok": False, "error": "无权访问该任务"})
                return self._json(200, {"ok": True, **run.summary()})
            stored = _STORE.get_run(run_id)   # H02：重启后从持久层回捞
            if stored is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and stored["user"] != user.name:
                self._deny_access(user, "read_run", run_id)
                return self._json(403, {"ok": False, "error": "无权访问该任务"})
            return self._json(200, {"ok": True, "run_id": stored["id"],
                                    "status": stored["status"],
                                    "result": stored["result"],
                                    "error": stored["error"],
                                    "user": stored["user"],
                                    "session_id": stored["session_id"],
                                    "usage": json.loads(stored["usage_json"] or "{}")})
        if route == "/api/sessions":
            user = self._user()
            return self._json(200, {"ok": True,
                                    "sessions": _STORE.list_sessions(
                                        user=user.name, status="active")})
        if route == "/api/queue":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False, "error": "仅管理员可看全局队列"})
            return self._json(200, {"ok": True, "scheduler": _SCHED.snapshot()})
        if route == "/api/writes":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False,
                                        "error": "仅管理员可查看核对队列"})
            status = "open"
            if "status=" in self.path:
                status = self.path.split("status=")[1].split("&")[0] or "open"
            return self._json(200, {"ok": True,
                                    "writes": _STORE.list_writes(status=status)})
        if route == "/api/stats":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False, "error": "仅管理员可看统计"})
            return self._json(200, {"ok": True, "store": _STORE.stats(),
                                    "scheduler": _SCHED.snapshot(),
                                    "runs_in_memory": len(_RUNS)})
        if route == "/api/audit":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False, "error": "仅管理员可读审计"})
            return self._json(200, {"ok": True,
                                    "events": _AUDIT.tail(limit=100,
                                                          user=user.name)})
        self._send(404, "not found", "text/plain; charset=utf-8")

    def _handle_stream(self, run_id: str) -> None:
        """SSE：先回放历史事件，再实时推增量，直到 end 事件或客户端断开。"""
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
        if run is None:
            self._json(404, {"ok": False, "error": "run_id 不存在"})
            return
        q = run.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            import selectors
            sel = selectors.DefaultSelector()
            sel.register(self.connection, selectors.EVENT_READ)
            while True:
                try:
                    ev = q.get(timeout=5)
                except queue.Empty:
                    # 心跳保活 + 探测客户端断开
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    if sel.select(0):
                        break
                    continue
                data = json.dumps(ev, ensure_ascii=False)
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
                if ev.get("type") == "end":
                    break
                if sel.select(0):
                    break  # 客户端已断开
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            run.unsubscribe(q)

    def do_POST(self) -> None:
        route = urlsplit(self.path).path
        if route == "/api/run":
            return self._handle_run()
        if route == "/api/new_session":
            return self._json(200, {"ok": True,
                                    "session_id": uuid.uuid4().hex[:12]})
        if route.startswith("/api/cancel/"):
            return self._handle_cancel(route[len("/api/cancel/"):])
        if route.startswith("/api/steer/"):
            return self._handle_steer(route[len("/api/steer/"):])
        if route.startswith("/api/writes/"):
            return self._handle_resolve_write(route[len("/api/writes/"):])
        if route == "/api/query":
            return self._handle_query()
        self._send(404, "not found", "text/plain; charset=utf-8")

    def _read_text_payload(self) -> dict | None:
        """解析 {"text": ..., "session_id": ...} 请求体；非法返回 None（响应已发）。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 1_000_000:
            self._json(400, {"ok": False, "error": "请求体长度非法"})
            return None
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            payload.setdefault("text", "")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return None
        if not str(payload["text"]).strip():
            self._json(400, {"ok": False, "error": "任务为空"})
            return None
        return payload

    def _handle_run(self) -> None:
        """启动带日志的后台任务，立即返回 run_id；日志走 /api/stream/<id> SSE。

        请求体 {"text": ..., "session_id": ...}：带 session_id 且会话存在 →
        多轮续聊（复用 Agent，消息与 workdir 连续）；否则开新会话。
        """
        payload = self._read_text_payload()
        if payload is None:
            return
        text = str(payload["text"])
        user = self._user()
        if _USERS and user.name == "unknown":
            return self._json(401, {"ok": False,
                                    "error": "服务已启用用户表，请提供有效的 X-User/X-Token"})
        # H02 幂等：原子判定在 create_run 库锁内完成（并发重放不产生第二行）
        request_id = str(payload.get("request_id")
                         or self.headers.get("Idempotency-Key") or "").strip()[:64]
        # session_id 只接受十六进制串，防注入
        session_id = payload.get("session_id") or None
        if session_id and not re.fullmatch(r"[0-9a-f]{6,32}", str(session_id)):
            session_id = None
        turn = 1
        wd = None
        if session_id:
            owner = None
            with _SESSIONS_LOCK:
                entry = _SESSIONS.get(session_id)
                if entry:
                    owner = entry.get("user")
                    wd = entry["workdir"]  # 多轮沿用同一 workdir
            if wd is None:
                stored = _STORE.get_session(session_id)
                if stored:
                    owner = stored["user"]
                    wd = stored["workdir"]
                    turn = int(stored.get("turn") or 0)
            if wd is not None and not user.is_local and owner not in (user.name, None):
                self._deny_access(user, "resume_session", "")
                return self._json(403, {"ok": False, "error": "该会话不属于当前用户"})
            if wd is not None and (_STORE.get_session(session_id) or {}).get(
                    "status") == "archived":
                return self._json(409, {"ok": False, "error": "会话已归档，请开新会话"})
        try:
            if wd is None:
                wd = os.path.join(WEB_ROOT, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                                  + "-" + uuid.uuid4().hex[:6])
                os.makedirs(wd, exist_ok=True)
            run_id = uuid.uuid4().hex[:12]
            how, created = _STORE.create_run(run_id, session_id or "",
                                             request_id, user.name, wd, text)
            if how == "duplicate":
                return self._json(200, {"ok": True, "duplicate": True,
                                        "run_id": created["id"],
                                        "status": created["status"]})
            with _RUNS_LOCK:
                # Persisted turns already include completed runs retained in memory.
                turn = 1
                if session_id:
                    turn += int((_STORE.get_session(session_id) or {}).get("turn") or 0)
                run = RunState(run_id, wd, text, session_id=session_id, turn=turn,
                               user=user.name, user_ref=user)
                _RUNS[run_id] = run

            # 多任务并发：经调度器准入（每会话串行/每用户上限/队列有界）
            admission = _SCHED.submit(run_id, user.name, session_id or "",
                                      work=lambda: run_task_logged(
                                          run, session_id=session_id))
            if not admission.ok:
                _STORE.update_run_status(run_id, "rejected")
                _STORE.record_event(run_id, "run.rejected",
                                    reason=admission.reason)
                code = {"per_session": 409, "per_user": 429,
                        "queue_full": 503}.get(admission.reason, 429)
                return self._json(code, {"ok": False, "error": admission.detail,
                                         "reason": admission.reason})
            run.publish({"type": "queued", "ts": time.time(), "run_id": run_id,
                         "queued_ahead": admission.queued_ahead})
            _AUDIT.append("run_start", user=user.name, run_id=run_id,
                          session_id=session_id or "", turn=turn,
                          roles=sorted(user.roles), text_len=len(text),
                          status=admission.status)
            self._json(200, {"ok": True, "run_id": run_id, "workdir": wd,
                             "session_id": session_id or "",
                             "status": admission.status,
                             "queued_ahead": admission.queued_ahead})
        except Exception as e:
            self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def _handle_cancel(self, run_id: str) -> None:
        """H01：请求取消。cancelling = 已请求、等待当前操作收尾；真实终态
        由后台线程在收尾后置为 cancelled/error。"""
        user = self._user()
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
        if run is None:
            return self._json(404, {"ok": False, "error": "run_id 不存在"})
        if not self._owns(run, user):
            self._deny_access(user, "cancel_run", run_id)
            return self._json(403, {"ok": False, "error": "无权取消该任务"})
        run.cancel.request("user")
        if run.status in ("queued", "pending", "running"):
            run.status = "cancelling"
            _STORE.update_run_status(run_id, "cancelling")
            run.publish({"type": "cancelling", "ts": time.time(),
                         "run_id": run.run_id})
        _AUDIT.append("run_cancel", user=user.name, run_id=run_id)
        self._json(200, {"ok": True, "status": run.status})

    def _handle_steer(self, run_id: str) -> None:
        """指导通道：向运行中任务投递用户指导——不打断 turn，下一个检查点生效。

        与「停止」(cancel) 互补：cancel 终止任务；steer 让模型看到新指示。
        """
        user = self._user()
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
        if run is None:
            stored = _STORE.get_run(run_id)
            if stored is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and stored["user"] != user.name:
                return self._json(403, {"ok": False, "error": "无权操作该任务"})
            return self._json(409, {"ok": False,
                                    "error": "任务已不在内存（可能已结束或服务重启）"})
        if not self._owns(run, user):
            self._deny_access(user, "steer", run_id)
            return self._json(403, {"ok": False, "error": "无权操作该任务"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            payload = {}
        text = str(payload.get("text") or "").strip()
        if not text:
            return self._json(400, {"ok": False, "error": "指导内容为空"})
        if run.status in ("done", "error", "cancelled"):
            return self._json(409, {"ok": False,
                                    "error": f"任务已结束（{run.status}），请发起新任务"})
        if not run.steer.send(text[:4000]):
            return self._json(409, {"ok": False, "reason": "steer_closed",
                                    "error": "本轮指导窗口已关闭"})
        run.publish({"type": "steered", "ts": time.time(), "run_id": run_id,
                     "preview": text[:200]})
        _STORE.record_event(run_id, "run.steered", preview=text[:200])
        _AUDIT.append("run_steer", user=user.name, run_id=run_id,
                      text_len=len(text))
        return self._json(200, {"ok": True, "status": run.status,
                                "pending": run.steer.pending})

    def _handle_resolve_write(self, tail: str) -> None:
        """H02 核对队列处置：{"status": "confirmed" | "rolled_back"}。"""
        user = self._user()
        if not user.is_local and "admin" not in user.roles:
            return self._json(403, {"ok": False, "error": "仅管理员可处置核对项"})
        try:
            write_id = int(tail.split("/")[0])
        except ValueError:
            return self._json(400, {"ok": False, "error": "非法 write id"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            payload = {}
        status = str(payload.get("status") or "").strip()
        if status not in ("confirmed", "rolled_back"):
            return self._json(400, {"ok": False,
                                    "error": "status 须为 confirmed/rolled_back"})
        _STORE.resolve_write(write_id, status)
        _AUDIT.append("write_resolved", user=user.name, write_id=write_id,
                      status=status)
        self._json(200, {"ok": True})

    def _handle_query(self) -> None:
        """旧接口：同步阻塞跑完返回（保留兼容）。"""
        payload = self._read_text_payload()
        if payload is None:
            return
        text = str(payload["text"])
        if not _sem.acquire(blocking=False):
            return self._json(429, {"ok": False,
                                    "error": "当前有任务在运行，请稍后重试（并发闸=1）"})
        box: dict = {}

        def work() -> None:
            try:
                box["r"] = run_task(text)
            except Exception as e:  # agent 内部异常不拖死服务
                box["e"] = f"{type(e).__name__}: {e}"
            finally:
                # Python 线程无法安全强杀；超时响应后仍保持占位，直到后台任务实际结束。
                _sem.release()

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(TASK_TIMEOUT)
        if t.is_alive():
            return self._json(504, {"ok": False,
                                    "error": f"任务超时（{TASK_TIMEOUT}s），已放弃等待"})
        if "e" in box:
            return self._json(500, {"ok": False, "error": box["e"][:500]})
        self._json(200, {"ok": True, **box["r"]})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[web] {fmt % args}", file=sys.stderr)


def main() -> None:
    port = int(os.environ.get("MINIAGENT_WEB_PORT", "19120"))
    os.makedirs(WEB_ROOT, exist_ok=True)
    _STORE.cleanup_events(ttl_days=7)          # F8：事件账本保留期
    orphans = _STORE.recover_interrupted()   # H02：重启恢复中断运行
    if orphans:
        print(f"[web] 重启恢复：{len(orphans)} 个中断运行已标记 interrupted，"
              f"其写操作进入核对队列", file=sys.stderr)
    print(f"[web] miniagent web listening on :{port}, workroot={WEB_ROOT}",
          file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
