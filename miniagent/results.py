"""统一工具结果契约（H04）。

ToolResult 是 **str 子类**：字符串本体 = 模型侧协议文本（与旧协议完全一致，
`error:` / `permission denied:` / `blocked by hook:` 前缀语义不变，模型的
「读错误文本自行换路」自愈不受影响）；结构化字段挂在属性上，供界面、
重试逻辑与调度器消费：

- status: ok / error / denied / blocked / invalid / cancelled
- error_code: not_found / permission_denied / invalid_args / timeout / exec_error / ...
- retryable + replay_safe：只在「允许重试 且 操作可安全重放」时才重试（may_retry）
- artifact：结果治理落盘产物的路径引用
"""
from __future__ import annotations

import re

# ---- 状态 ----
OK = "ok"
ERROR = "error"
DENIED = "denied"
BLOCKED = "blocked"
INVALID = "invalid"
CANCELLED = "cancelled"

# ---- 错误码 ----
E_NONE = ""
E_NOT_FOUND = "not_found"
E_PERMISSION = "permission_denied"
E_INVALID_ARGS = "invalid_args"
E_UNKNOWN_TOOL = "unknown_tool"
E_TIMEOUT = "timeout"
E_EXEC = "exec_error"
E_BLOCKED = "blocked_by_hook"
E_CANCELLED = "cancelled"
E_LLM = "llm_error"
E_OVER_LIMIT = "over_limit"

# 分类展示名（界面四类：查无资料/权限拒绝/参数错误/服务超时 + 细分）
KIND_LABELS = {
    E_NOT_FOUND: "查无资料",
    E_PERMISSION: "权限拒绝",
    E_INVALID_ARGS: "参数错误",
    E_UNKNOWN_TOOL: "参数错误",
    E_TIMEOUT: "服务超时",
    E_EXEC: "执行失败",
    E_BLOCKED: "权限拒绝",
    E_CANCELLED: "已取消",
    E_LLM: "服务超时",
    E_OVER_LIMIT: "超限",
    E_NONE: "成功",
}

_ARTIFACT_RE = re.compile(r"全量已落盘: (\S+?)\]")


class ToolResult(str):
    """一次工具调用的结果：str 本体 = 模型可见协议文本 + 结构化属性。"""

    def __new__(cls, text: str = "", *, status: str = OK,
                error_code: str = E_NONE, retryable: bool = False,
                replay_safe: bool = True, artifact: str | None = None,
                tool: str = "", elapsed: float = 0.0, extra: dict | None = None):
        obj = super().__new__(cls, text)
        obj.status = status
        obj.error_code = error_code
        obj.retryable = retryable
        obj.replay_safe = replay_safe
        obj.artifact = artifact
        obj.tool = tool
        obj.elapsed = elapsed
        obj.extra = extra or {}
        return obj

    # ---- 便捷属性 ----

    @property
    def ok(self) -> bool:
        return self.status == OK

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.error_code, self.status)

    @property
    def may_retry(self) -> bool:
        """重试裁决：允许重试 且 操作可安全重放。"""
        return (not self.ok) and self.retryable and self.replay_safe

    def render(self) -> str:
        """模型侧协议文本（即 str 本体；显式方法便于阅读意图）。"""
        return str(self)

    def to_dict(self) -> dict:
        d = {"status": self.status, "error_code": self.error_code,
             "retryable": self.retryable, "replay_safe": self.replay_safe,
             "tool": self.tool, "elapsed": round(self.elapsed, 3)}
        if self.artifact:
            d["artifact"] = self.artifact
        if not self.ok:
            d["label"] = self.label
        return d

    # ---- 旧字符串适配：从协议文本反推结构化结果 ----

    _PREFIX_MAP = (
        ("permission denied:", DENIED, E_PERMISSION, False),
        ("blocked by hook:", BLOCKED, E_BLOCKED, False),
        ("error:", ERROR, E_EXEC, False),
    )

    @classmethod
    def classify(cls, text: str, tool: str = "", elapsed: float = 0.0,
                 readonly: bool = True) -> "ToolResult":
        """旧工具结果字符串 → 结构化结果（web 界面/调度器用）。"""
        text = str(text)
        kwargs = {"tool": tool, "elapsed": elapsed, "replay_safe": readonly}
        m = _ARTIFACT_RE.search(text)
        if m:
            kwargs["artifact"] = m.group(1)
        for prefix, status, code, _retryable in cls._PREFIX_MAP:
            if text.startswith(prefix):
                kwargs["status"], kwargs["error_code"] = status, code
                if code == E_EXEC:
                    kwargs["error_code"], kwargs["retryable"] = cls._refine_error(
                        text[len(prefix):].lower())
                return cls(text, **kwargs)
        low = text.lower()
        if "[error: 命令超时" in low or "timed out" in low or "timeout" in low:
            kwargs.update(status=ERROR, error_code=E_TIMEOUT, retryable=True)
        return cls(text, **kwargs)

    @staticmethod
    def _refine_error(inner: str) -> tuple[str, bool]:
        """细分 error: 前缀内部的错误码与可重试性。"""
        if "超时" in inner or "timeout" in inner or "timed out" in inner:
            return E_TIMEOUT, True
        if ("不存在" in inner or "no such" in inner or "not found" in inner
                or "无匹配" in inner or "找不到" in inner):
            return E_NOT_FOUND, False
        if ("参数" in inner or "arguments" in inner or "缺少必填" in inner
                or "应为" in inner or "未声明" in inner or "未知工具" in inner
                or "解析失败" in inner):
            return E_INVALID_ARGS, False
        return E_EXEC, False


def make_cancelled(tool: str, where: str) -> ToolResult:
    return ToolResult("[cancelled] 用户取消，本工具未执行",
                      status=CANCELLED, error_code=E_CANCELLED,
                      tool=tool, extra={"where": where})
