"""身份、归属与工具权限（H03）。

共享部署时最小完备的身份层：
- 用户表来自环境变量 MINIAGENT_WEB_USERS="alice:token1:admin;bob:token2:viewer"
  （未配置 = 本地单用户模式，全权限，向后兼容）；
- 角色 → ToolPolicy：viewer 只读；写操作需角色命中写白名单；
- AuditLog JSONL 追加审计（谁在何时启动/取消/越权/写操作）；
- 会话/工单归属校验：跨用户访问拒绝并留痕。

设计边界：这是进程内身份与授权，不是防外网入侵的完整方案——共享部署
应放在反向认证之后；本层回答「谁能用哪些工具、看哪些会话」。
"""
from __future__ import annotations

import json
import os
import threading
import time

# 角色（写白名单外的角色默认只读）
ROLE_ADMIN = "admin"       # 全工具
ROLE_OPERATOR = "operator" # 读写业务数据（caragent=技师/接待，miniagent=开发者）
ROLE_VIEWER = "viewer"     # 只读问答

WRITE_ROLES = {ROLE_ADMIN, ROLE_OPERATOR}


class User:
    def __init__(self, name: str, roles: list[str] | tuple[str, ...] = (),
                 token: str = ""):
        self.name = name or "anonymous"
        self.roles = set(roles) or {ROLE_VIEWER}
        self.token = token

    @property
    def is_local(self) -> bool:
        return self.name == "local"

    def can_write(self) -> bool:
        return bool(self.roles & WRITE_ROLES)

    def to_dict(self) -> dict:
        return {"name": self.name, "roles": sorted(self.roles)}


LOCAL_USER = User("local", (ROLE_ADMIN,))


def parse_users(spec: str | None) -> dict[str, User]:
    """解析 "name:token:role[,role];name2:..." → {token: User}。"""
    users: dict[str, User] = {}
    if not spec:
        return users
    for entry in str(spec).split(";"):
        parts = [p.strip() for p in entry.split(":") if p.strip()]
        if len(parts) < 2:
            continue
        name, token = parts[0], parts[1]
        roles = [r for r in parts[2].split(",") if r.strip()] if len(parts) > 2 else [ROLE_VIEWER]
        users[token] = User(name, roles, token)
    return users


class ToolPolicy:
    """角色 → 工具放行策略：只读默认放行；写工具需写角色。

    deny 回调用于审计（可选）：policy 拒绝时通知宿主落审计日志。
    """

    def __init__(self, user: User = LOCAL_USER, write_tools: set[str] | None = None,
                 on_deny=None):
        self.user = user
        self.write_tools = set(write_tools) if write_tools else None  # None=按 readonly 属性判定
        self.on_deny = on_deny

    def allows(self, tool_name: str, readonly: bool) -> tuple[bool, str]:
        is_write = (not readonly) if self.write_tools is None else (tool_name in self.write_tools)
        if not is_write:
            return True, "readonly 放行"
        if self.user.can_write():
            return True, f"角色 {sorted(self.user.roles)} 允许写"
        reason = (f"permission denied: 用户 {self.user.name} 角色为 "
                  f"{sorted(self.user.roles)}，仅只读；写工具 {tool_name!r} 需 "
                  f"{sorted(WRITE_ROLES)} 之一")
        if self.on_deny:
            try:
                self.on_deny(self.user.name, tool_name, reason)
            except Exception:
                pass
        return False, reason


class AuditLog:
    """JSONL 追加式审计账本（单进程内线程安全）。"""

    def __init__(self, path: str | None = None):
        self.path = path
        self._lock = threading.Lock()
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def append(self, event: str, **fields) -> None:
        if not self.path:
            return
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "event": event, **fields}
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def tail(self, limit: int = 50, user: str | None = None) -> list[dict]:
        """按权限读取审计：user 给定且非 local 时只看自己的记录。"""
        if not self.path or not os.path.exists(self.path):
            return []
        out: list[dict] = []
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if user and user != "local" and rec.get("user") not in (user, None):
                        continue
                    out.append(rec)
        except OSError:
            return []
        return out[-limit:]


def resolve_user(headers, users: dict[str, User]) -> User:
    """从请求头解析用户：X-User + X-Token 与用户表匹配；未配置表→本地管理员。

    headers 只需支持 .get(name, default)（兼容 http.client 风格头）。
    """
    if not users:
        return LOCAL_USER
    name = (headers.get("X-User") or "").strip() if headers else ""
    token = (headers.get("X-Token") or "").strip() if headers else ""
    user = users.get(token)
    if user is None or (name and user.name != name):
        return User("unknown", (ROLE_VIEWER,), token)
    return user
