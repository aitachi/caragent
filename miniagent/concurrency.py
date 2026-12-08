"""并发管理（Concurrency Manager）：调度器 + 队列 + Worker 池 + 分层限流。

三层并发问题的最小完备答案（模块化单体，SQLite + 线程池，无 Redis/Kafka）：
- 跨会话并行：TaskScheduler 的 FIFO 队列 + Worker 池（workers=全局并发上限）；
- 同会话串行：每个 Session 同一时刻只允许 1 个活跃 Root Run（queued 也占位）；
- 会话内子代理受控并行：subagent 并发上限走同一份 Limits（env 统一）。

准入控制（admission）在入队前完成，超限即拒绝（不无限排队）：
┌ 全局：队列有界（queue_maxlen），满 → 拒绝；
├ 每用户：active_runs_of_user ≥ per_user_runs → 429；
└ 每会话：active_run_of_session 存在 → 409（由调用方/web 层判定，本模块复核）。

锁的分层：同会话单写入 = 队列串行（结构性互斥）；会话状态更新 =
store 乐观锁（version）；跨进程 = 单进程部署边界（有意留白，见 README）。
"""
from __future__ import annotations

import os
import queue
import threading
import time
from dataclasses import dataclass


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Limits:
    """四层资源限制（分层限流；数值按模型配额/机器/SLA 调整）。"""

    workers: int = 2                 # 全局：Worker 池大小（同时执行的 Root Run 数）
    per_user_runs: int = 2           # 每用户：活跃 Run 上限（queued 计入）
    queue_maxlen: int = 50           # 全局：待执行队列容量（满即拒绝）
    subagent_concurrency: int = 3    # 每任务：并行子代理上限

    @classmethod
    def from_env(cls) -> "Limits":
        return cls(
            workers=_env_int("MINIAGENT_WORKERS", 2),
            per_user_runs=_env_int("MINIAGENT_USER_MAX_RUNS", 2),
            queue_maxlen=_env_int("MINIAGENT_QUEUE_MAXLEN", 50),
            subagent_concurrency=_env_int("MINIAGENT_SUBAGENT_CONCURRENCY", 3),
        )


REJECT_QUEUE_FULL = "queue_full"
REJECT_PER_USER = "per_user"
REJECT_PER_SESSION = "per_session"


@dataclass
class Admission:
    ok: bool
    status: str = ""          # 接受时：queued（入队即返回，Worker 空闲即转 running）
    reason: str = ""          # 拒绝码：queue_full / per_user / per_session
    detail: str = ""
    queued_ahead: int = 0


@dataclass
class _Job:
    run_id: str
    user: str
    session_id: str
    work: callable


class TaskScheduler:
    """FIFO 任务调度器 + 固定 Worker 池。

    submit() 做准入控制后入队即返回（非阻塞）；Worker 循环取任务，
    经 on_start/on_end 回调联动 store 与 web 的状态流转。
    """

    def __init__(self, store, limits: Limits | None = None,
                 on_start=None, on_end=None):
        self.store = store
        self.limits = limits or Limits.from_env()
        self._queue: "queue.Queue[_Job]" = queue.Queue(maxsize=self.limits.queue_maxlen)
        self._workers: list[threading.Thread] = []
        self._lock = threading.Lock()
        self.on_start = on_start    # on_start(job) → Worker 取到任务时
        self.on_end = on_end        # on_end(job) → work() 返回/异常后
        for i in range(self.limits.workers):
            t = threading.Thread(target=self._worker_loop, daemon=True,
                                 name=f"miniworker-{i}")
            t.start()
            self._workers.append(t)

    # ---- 提交（准入控制） ----

    def submit(self, run_id: str, user: str, session_id: str,
               work) -> Admission:
        # SQLite insertion order also distinguishes runs created in the same clock tick.
        with self._lock:
            if session_id and self.store.active_run_of_session(
                    session_id, exclude_run=run_id, before_run_id=run_id):
                return Admission(False, reason=REJECT_PER_SESSION,
                                 detail=f"会话 {session_id} 已有活跃任务"
                                        "（同会话 Root Run 串行）")
            active = self.store.active_runs_of_user(user, exclude_run=run_id,
                                                    before_run_id=run_id)
            if len(active) >= self.limits.per_user_runs:
                return Admission(False, reason=REJECT_PER_USER,
                                 detail=f"用户 {user} 活跃任务已达上限 "
                                        f"{self.limits.per_user_runs}")
            if self._queue.full():
                return Admission(False, reason=REJECT_QUEUE_FULL,
                                 detail=f"等待队列已满（{self.limits.queue_maxlen}）")
            ahead = self._queue.qsize()
            self.store.record_event(run_id, "run.queued", user=user,
                                    session_id=session_id, queued_ahead=ahead)
            self._queue.put_nowait(_Job(run_id, user, session_id, work))
            return Admission(True, status="queued", queued_ahead=ahead)

    # ---- Worker ----

    def _worker_loop(self) -> None:
        while True:
            job = self._queue.get()
            try:
                if self.on_start is not None:
                    try:
                        self.on_start(job)
                    except Exception:
                        pass
                try:
                    job.work()
                except Exception:
                    pass   # work 内部自负责异常收尾（web run_task_ex 已兜底）
            finally:
                if self.on_end is not None:
                    try:
                        self.on_end(job)
                    except Exception:
                        pass
                self._queue.task_done()

    # ---- 观测 ----

    def snapshot(self) -> dict:
        return {"workers": self.limits.workers,
                "queued": self._queue.qsize(),
                "queue_maxlen": self.limits.queue_maxlen,
                "per_user_runs": self.limits.per_user_runs,
                "subagent_concurrency": self.limits.subagent_concurrency}

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """测试辅助：等队列排空（生产路径不使用）。"""
        with self._queue.all_tasks_done:
            return self._queue.all_tasks_done.wait_for(
                lambda: self._queue.unfinished_tasks == 0, timeout=max(timeout, 0))
