"""任务级预算与可观测性（H05）。

TaskLedger = 一次任务的统一事件账本 + 预算守门：
- 事件流：llm / tool / compact / subagent_start / budget_stop，带 ts 与 elapsed；
- 用量分解：主代理 / 子代理 / 压缩摘要 的 prompt+completion 分别记账，
  回答「一单花了多少」；
- 耗时分解：慢在哪一步（top-N 慢事件），回答「慢在哪」；
- 任务预算：MINIAGENT_TASK_TOKEN_BUDGET（默认 0=不限）——主代理 + 子代理 +
  压缩全部计入同一预算；耗尽时 loop 停止启动新步骤并做一次 grace 收尾，
  给出已有结果（对应 max_steps 耗尽的同款语义）。

三表面共用：CLI 收尾打印摘要、Web 把 ledger 事件推给 SSE、ACP 落 stderr。
线程安全（子代理与主循环同线程串行，但防御性加锁）。
"""
from __future__ import annotations

import contextvars
import os
import threading
import time

SOURCES = ("main", "subagent", "compaction")

# 当前任务的 ledger（delegate_task 派生子代理时自动回卷到同一预算）
_current_ledger: contextvars.ContextVar["TaskLedger | None"] = (
    contextvars.ContextVar("miniagent_task_ledger", default=None))


def set_current_ledger(ledger: "TaskLedger | None"):
    return _current_ledger.set(ledger)


def reset_current_ledger(token) -> None:
    _current_ledger.reset(token)


def current_ledger() -> "TaskLedger | None":
    return _current_ledger.get()


class TaskLedger:
    def __init__(self, budget_tokens: int | None = None):
        if budget_tokens is None:
            budget_tokens = int(os.environ.get("MINIAGENT_TASK_TOKEN_BUDGET", "0") or 0)
        self.budget = max(0, int(budget_tokens))
        self.events: list[dict] = []
        self.totals = {s: {"prompt": 0, "completion": 0, "calls": 0}
                       for s in SOURCES}
        self._lock = threading.Lock()

    # ---- 记账 ----

    def record(self, etype: str, **fields) -> None:
        ev = {"type": etype, "ts": round(time.time(), 3), **fields}
        with self._lock:
            self.events.append(ev)

    def add_usage(self, prompt: int, completion: int, source: str = "main",
                  elapsed: float = 0.0) -> None:
        with self._lock:
            bucket = self.totals.setdefault(
                source, {"prompt": 0, "completion": 0, "calls": 0})
            bucket["prompt"] += int(prompt or 0)
            bucket["completion"] += int(completion or 0)
            bucket["calls"] += 1

    @property
    def used_tokens(self) -> int:
        return sum(b["prompt"] + b["completion"] for b in self.totals.values())

    @property
    def remaining(self) -> int | None:
        return None if self.budget == 0 else max(0, self.budget - self.used_tokens)

    @property
    def budget_exceeded(self) -> bool:
        return self.budget > 0 and self.used_tokens >= self.budget

    # ---- 摘要 ----

    def slowest(self, n: int = 5) -> list[dict]:
        with self._lock:
            timed = [e for e in self.events if e.get("elapsed")]
        timed.sort(key=lambda e: -float(e["elapsed"]))
        out = []
        for e in timed[:n]:
            out.append({"type": e["type"], "detail": e.get("detail", e.get("tool", "")),
                        "source": e.get("source", ""),
                        "elapsed": round(float(e["elapsed"]), 2)})
        return out

    def summary(self) -> dict:
        with self._lock:
            totals = {s: dict(b) for s, b in self.totals.items()
                      if b["calls"] or b["prompt"] or b["completion"]}
        return {
            "used_tokens": self.used_tokens,
            "budget": self.budget or None,
            "remaining": self.remaining,
            "by_source": totals,
            "llm_calls": sum(b["calls"] for b in totals.values()),
            "events": len(self.events),
            "slowest": self.slowest(),
        }

    def summary_text(self) -> str:
        s = self.summary()
        parts = []
        for source, b in s["by_source"].items():
            parts.append(f"{source}: ↑{b['prompt']}+↓{b['completion']} tok"
                         f"（{b['calls']} 次）")
        head = (f"任务用量: {s['used_tokens']} tok"
                + (f" / 预算 {s['budget']}" if s["budget"] else "（无预算上限）")
                + (f"，剩余 {s['remaining']}" if s["remaining"] is not None else ""))
        slow = "；".join(
            f"{e['type']}{'·' + e['source'] if e['source'] else ''}"
            f" {e['elapsed']}s" for e in s["slowest"][:3])
        return head + " | " + " · ".join(parts) + (f" | 最慢: {slow}" if slow else "")
