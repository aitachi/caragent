"""OpenAI 兼容 LLM 客户端（教程 Ch.1 附属：结构化重试）。

环境变量：
  MINIAGENT_API_KEY   必填
  MINIAGENT_BASE_URL  默认 https://dashscope.aliyuncs.com/compatible-mode/v1
  MINIAGENT_MODEL     默认 qwen3.7-max
"""
from __future__ import annotations

import json
import os
import random
import threading
import time

import requests

from .runstate import CancelledError as _CancelledError  # noqa: N813

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3.7-max"
TIMEOUT = 300
MAX_RETRIES = 5


class LLMError(Exception):
    pass


class _RateLimiter:
    """RPM 滑窗限流（模型资源层）：MINIAGENT_RPM_LIMIT=0 关闭。

    clock/sleeper 可注入（测试假时钟），sleep 期间 clock 需前进。
    F4：内部加锁——多线程并发 acquire 时窗口计数不超发。
    """

    def __init__(self, rpm: int, window_s: float = 60.0,
                 clock=None, sleeper=None):
        self.rpm = max(0, int(rpm or 0))
        self.window_s = float(window_s or 60.0)
        self._calls: list[float] = []
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep

    def acquire(self) -> None:
        if self.rpm <= 0:
            return
        while True:
            with self._lock:
                now = self._clock()
                self._calls = [t for t in self._calls
                               if now - t < self.window_s]
                if len(self._calls) < self.rpm:
                    self._calls.append(now)
                    return
                wait_for = self._calls[0] + self.window_s - now + 0.001
            self._sleep(wait_for)


class LLM:
    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, rpm_limit: int | None = None,
                 clock=None, sleeper=None):
        self.api_key = api_key or os.environ.get("MINIAGENT_API_KEY")
        self.base_url = (base_url or os.environ.get("MINIAGENT_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("MINIAGENT_MODEL") or DEFAULT_MODEL
        self._limiter = _RateLimiter(
            int(os.environ.get("MINIAGENT_RPM_LIMIT", "0") or 0)
            if rpm_limit is None else rpm_limit,
            clock=clock, sleeper=sleeper)
        self._session = requests.Session()

    def stream(self, messages: list[dict], tools: list[dict] | None = None,
               on_delta=None, cancel=None) -> dict:
        """SSE 流式 chat：文本增量经 on_delta 回调；返回与 chat 同构的规范化 dict。

        - 工具参数按 index 拼装，只有完整收齐且可 JSON 解析才进入 tool_calls
          （未收齐的半截参数绝不执行，M02 验收点）；
        - cancel（CancelToken）在流中被请求 → 立即断流并抛 runstate.CancelledError
          （在途 LLM 调用可中断，H01 的流式强化）；
        - provider 不支持流式/任何 HTTP 错误 → 降级回非流式 chat()。
        """
        if not self.api_key:
            raise LLMError("MINIAGENT_API_KEY 未设置")
        self._limiter.acquire()
        body: dict = {"model": self.model, "messages": messages,
                      "enable_thinking": False, "stream": True}
        if tools:
            body["tools"] = tools
        url = self.base_url + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json"}
        try:
            resp = self._session.post(url, json=body, headers=headers,
                                      timeout=TIMEOUT, stream=True)
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError):
            return self.chat(messages, tools)
        if resp.status_code >= 400:
            resp.close()
            return self.chat(messages, tools)

        content_parts: list[str] = []
        tool_frags: dict[int, dict] = {}
        finish_reason = ""
        usage: dict = {}
        try:
            for raw in resp.iter_lines(decode_unicode=True):
                if cancel is not None and cancel.requested:
                    raise _CancelledError("stream-abort: 取消在流中生效")
                if not raw or not raw.startswith("data:"):
                    continue
                data = raw[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage = chunk["usage"]
                choices = chunk.get("choices") or [{}]
                choice = choices[0]
                delta = choice.get("delta") or {}
                piece = delta.get("content") or ""
                if piece:
                    content_parts.append(piece)
                    if on_delta:
                        try:
                            on_delta(piece)
                        except Exception:
                            pass
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index") or 0)
                    frag = tool_frags.setdefault(idx, {"id": "", "name": "",
                                                       "args": ""})
                    if tc.get("id"):
                        frag["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    frag["name"] += fn.get("name") or ""
                    frag["args"] += fn.get("arguments") or ""
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
        except _CancelledError:
            raise CancelledError("stream-abort: 用户取消在流中生效")
        finally:
            resp.close()

        tool_calls = []
        for idx in sorted(tool_frags):
            frag = tool_frags[idx]
            entry = {"id": frag["id"] or f"stream-{idx}", "name": frag["name"]}
            try:
                entry["arguments"] = json.loads(frag["args"]) if frag["args"] else {}
            except (json.JSONDecodeError, TypeError):
                # 半截参数：标记错误，绝不执行（loop 会作为工具错误回填）
                entry["arguments"] = {}
                entry["error"] = (f"流式参数未收齐/解析失败: "
                                  f"{frag['args'][:200]}")
            tool_calls.append(entry)
        return {"content": "".join(content_parts), "tool_calls": tool_calls,
                "finish_reason": finish_reason or "stop",
                "usage": usage, "streamed": True}

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """返回规范化 dict：{content, tool_calls[{id,name,arguments}], finish_reason, usage}。"""
        if not self.api_key:
            raise LLMError("MINIAGENT_API_KEY 未设置")
        self._limiter.acquire()
        body: dict = {
            "model": self.model,
            "messages": messages,
            "enable_thinking": False,
        }
        if tools:
            body["tools"] = tools
        url = self.base_url + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        delay = 1.0
        last_err: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = self._session.post(url, json=body, headers=headers,
                                          timeout=TIMEOUT)
            except (requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError) as e:
                last_err = e
                time.sleep(delay + random.uniform(0, delay * 0.2))
                delay = min(delay * 2, 30)
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = float(retry_after)
                    except ValueError:
                        wait = delay
                else:
                    wait = delay
                time.sleep(wait + random.uniform(0, wait * 0.2))
                delay = min(delay * 2, 30)
                last_err = LLMError(f"HTTP {resp.status_code}: {resp.text[:500]}")
                continue

            if resp.status_code >= 400:
                raise LLMError(f"HTTP {resp.status_code}: {resp.text[:1000]}")

            try:
                data = resp.json()
            except ValueError as e:
                raise LLMError(f"响应不是合法 JSON: {e}") from e
            return self._normalize(data)

        raise LLMError(f"重试 {MAX_RETRIES} 次仍失败: {last_err}")

    @staticmethod
    def _normalize(data: dict) -> dict:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            entry = {
                "id": tc.get("id", ""),
                "name": fn.get("name", ""),
            }
            raw_args = fn.get("arguments", "")
            try:
                entry["arguments"] = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (json.JSONDecodeError, TypeError):
                entry["arguments"] = {}
                entry["error"] = f"arguments JSON 解析失败: {str(raw_args)[:200]}"
            tool_calls.append(entry)
        return {
            "content": msg.get("content") or "",
            "tool_calls": tool_calls,
            "finish_reason": choice.get("finish_reason", ""),
            "usage": data.get("usage") or {},
        }
