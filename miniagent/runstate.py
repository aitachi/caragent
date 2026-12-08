"""任务运行状态与取消信号（H01）。

协作式取消：Python 线程无法安全强杀，取消是"请求→在检查点生效"的协议。
- CancelToken 线程安全，区分「已请求取消(cancelling)」与「已结束(cancelled)」；
- 检查点由 loop 在「发起下一次模型调用前 / 启动下一个工具前」轮询；
- 已启动的操作（在途 LLM 请求 / 运行中的工具）让它们自然收尾并记录结果；
- Deadline 截止时间超时视为软取消（请求取消，等待当前操作收尾，不硬杀）。
"""
from __future__ import annotations

import threading
import time

# 运行状态机：pending → running → cancelling → done/error/cancelled
PENDING = "pending"
RUNNING = "running"
CANCELLING = "cancelling"   # 已请求取消，当前操作收尾中
DONE = "done"
ERROR = "error"
CANCELLED = "cancelled"     # 取消已生效，任务结束
TERMINAL = (DONE, ERROR, CANCELLED)


class CancelledError(Exception):
    """协作式取消异常：仅在显式 check() 检查点抛出。"""


class CancelToken:
    """线程安全取消令牌：request() 由任意线程调用，check_point() 在安全点轮询。"""

    def __init__(self, deadline_s: float | None = None):
        self._event = threading.Event()
        self._reason = ""
        self._deadline = (time.monotonic() + deadline_s) if deadline_s else None
        self._lock = threading.Lock()

    # ---- 请求方（web 线程 / 其他宿主）----

    def request(self, reason: str = "user") -> None:
        with self._lock:
            if not self._event.is_set():
                self._reason = str(reason or "user")
        self._event.set()

    # ---- 执行方（loop 所在线程）----

    @property
    def requested(self) -> bool:
        """是否已请求取消（含截止时间到期）。只读不消费。"""
        if self._event.is_set():
            return True
        if self._deadline is not None and time.monotonic() > self._deadline:
            self.request("deadline")
            return True
        return False

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def remaining_s(self) -> float | None:
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - time.monotonic())

    def check(self, where: str = "") -> None:
        """检查点：已请求取消则抛 CancelledError。调用方负责捕获并收尾。"""
        if self.requested:
            raise CancelledError(f"{where}: {self.reason}")

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)


def status_after_cancel(status: str) -> str:
    """取消生效后的终态映射：error 保持 error（失败先于取消），其余 → cancelled。"""
    return ERROR if status == ERROR else CANCELLED


class Steer:
    """指导通道（Steer Channel）：向运行中的任务投递用户指导，不打断当前 turn。

    与 CancelToken 的区别：取消请求终止任务；指导消息在**下一个检查点**
    被排入消息列表（[用户指导] 前缀），当前 turn 继续执行但模型能看到。
    - send(text)：任意线程调用，累积待投递指导；
    - drain()：loop 在每步模型调用前取走全部积压（消费即清空）。
    """

    def __init__(self):
        self._items: list[str] = []
        self._closed = False
        self._lock = threading.Lock()

    def send(self, text: str) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._items.append(str(text))
            return True

    def close_if_empty(self) -> bool:
        with self._lock:
            if self._items:
                return False
            self._closed = True
            return True

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._items)

    def drain(self, close: bool = False) -> list[str]:
        with self._lock:
            if close:
                self._closed = True
            out, self._items = self._items, []
        return out
