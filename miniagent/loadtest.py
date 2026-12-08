"""压测模式 LLM（MINIAGENT_LOADTEST=1 时 web 层启用）。

部署侧并发压测用：**不触网、不耗 token**，但走完整的 Agent 生命周期
（调度排队 → 会话复用 → 工具轮 → 流式/取消/steer 检查点 → 账本）。

行为契约（可被压测脚本断言）：
- 第 1 次调用返回一个 tool_call（memory_search），之后返回最终文本；
- 最终文本包含：任务摘要、本次上下文中 [用户指导] 的条数、本 turn 步数；
- 每次调用消耗 latency_ms±40% 的模拟模型耗时（分段睡眠，取消即中断——
  模拟流式中断语义）；
- usage 返回模拟 token 数（prompt≈消息数×120、completion≈90），
  供 telemetry 账本与 /api/stats 统计。
"""
from __future__ import annotations

import os
import random
import time

from .runstate import CancelledError


class LoadTestLLM:
    def __init__(self, latency_ms: int | None = None):
        self.latency_ms = latency_ms if latency_ms is not None else int(
            os.environ.get("MINIAGENT_LOADTEST_LATENCY_MS", "600") or 600)
        self.calls = 0

    # ---- 内部 ----

    def _sleep(self, cancel=None) -> None:
        total = (self.latency_ms * (0.6 + random.random() * 0.8)) / 1000.0
        deadline = time.monotonic() + total
        while time.monotonic() < deadline:
            if cancel is not None and cancel.requested:
                raise CancelledError("loadtest-abort: 取消在模拟模型调用中生效")
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    @staticmethod
    def _steer_count(messages: list[dict]) -> int:
        return sum(1 for m in messages
                   if str(m.get("content") or "").startswith("[用户指导]"))

    def _respond(self, messages: list[dict], cancel=None) -> dict:
        self._sleep(cancel=cancel)
        self.calls += 1
        usage = {"prompt_tokens": len(messages) * 120,
                 "completion_tokens": 90}
        if self.calls == 1 and messages:
            return {"content": "", "tool_calls": [
                {"id": "loadtest-1", "name": "memory_search",
                 "arguments": {"keyword": "loadtest"}}],
                "finish_reason": "tool_calls", "usage": usage}
        steers = self._steer_count(messages)
        return {"content": (
            f"[loadtest] 任务完成：共 {self.calls} 次模型调用；"
            f"收到用户指导 {steers} 条；上下文 {len(messages)} 条消息。"),
            "tool_calls": [], "finish_reason": "stop", "usage": usage}

    # ---- LLM 协议 ----

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        return self._respond(messages)

    def stream(self, messages: list[dict], tools: list[dict] | None = None,
               on_delta=None, cancel=None) -> dict:
        resp = self._respond(messages, cancel=cancel)
        if on_delta:
            piece = resp["content"][:24]
            if piece:
                try:
                    on_delta(piece)
                except Exception:
                    pass
        return resp
