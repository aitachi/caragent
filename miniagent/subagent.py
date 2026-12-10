"""子代理派生（教程 Ch.9 最小设计，对照 kimi-code 扁平子代理）。

防"多子代理上下文压缩污染"的设计答案：**不共享会话运行时状态**。
- 子代理 = 全新 Agent 实例：独立 messages、独立 transcript（自己的
  wire.jsonl 等价物）、ToolRuntime、HookManager、max_steps 预算、stop 闩锁；
- 父代理的 maybe_compact 只作用于父 messages，物理上碰不到子代理
  的上下文（反之亦然）——不存在 Hermes #38727 那种"父子共享 session
  并发压缩产生双 sibling"的前置条件；
- 只回传最终文本（distill，截断上限），探索过程不灌回主线窗口；
- 子代理 system prompt 与父一致（同前缀），缓存友好（kimi fork 暖 cache）。

为操作同一项目，父子有意共享 workdir、项目文件与该目录的 MEMORY.md；
因此这里保证的是 context/runtime 不串绑，不是文件系统写入隔离。
"""
from __future__ import annotations

import os

DISTILL_LIMIT = 10_000

# 测试可注入的 Agent 工厂（签名同 loop.Agent），默认 None = 用真 Agent
AGENT_FACTORY = None


def run_subagent(task: str, workdir: str, permission_mode: str | None = None,
                 ledger=None, cancel=None, tool_policy=None) -> str:
    """派生一个隔离子代理执行任务，只回传最终文本（distill）。

    H05：ledger 不显式给时回卷当前任务账本（ContextVar）——子代理用量
    计入父任务同一预算；上下文/步数仍然隔离。
    D 系（委派传递）：cancel 透传父任务的取消令牌——父取消时子代理在
    安全点（下一步模型调用 / 下一个工具前）停；tool_policy 显式下传
    父级工具策略——子代理不得取得父级未授予的写权限（此前串行路径
    两项都缺省，子代理反而比父级权限更宽）。
    """
    from . import telemetry as _telemetry
    factory = AGENT_FACTORY
    if factory is None:
        from .loop import Agent  # 延迟导入，避免 tools → loop 循环依赖
        factory = Agent

    ledger = ledger if ledger is not None else _telemetry.current_ledger()
    try:
        child = factory(workdir, permission_mode=permission_mode,
                        ledger=ledger, ledger_source="subagent",
                        tool_policy=tool_policy)
    except TypeError:   # 测试注入的旧签名工厂
        child = factory(workdir, permission_mode=permission_mode)
    if ledger is not None:
        ledger.record("subagent_start", detail=task[:120])
    # 独立预算（kimi 子代理默认 50 的最小对应物），不侵蚀父代理步数
    child.max_steps = int(os.environ.get("MINIAGENT_SUBAGENT_MAX_STEPS", "30"))
    # cancel=None（无父令牌的旧宿主/测试注入工厂）时退化为旧签名调用
    result = child.run(task, cancel=cancel) if cancel is not None else child.run(task)
    if len(result) > DISTILL_LIMIT:
        result = result[:DISTILL_LIMIT] + "\n...[子代理报告已截断]"
    return result


# ---- M05：受限并行子代理（只读调查） ----

PARALLEL_REPORT_LIMIT = 4_000


def _subagent_concurrency() -> int:
    """每任务子代理并发上限：与 TaskScheduler 共用同一 env（分层限流的
    「Agent 限制」层）。"""
    try:
        return max(1, int(os.environ.get("MINIAGENT_SUBAGENT_CONCURRENCY", "3") or 3))
    except ValueError:
        return 3


def run_parallel_readonly(tasks: list[str], workdir: str,
                          permission_mode: str | None = None,
                          max_workers: int | None = None,
                          cancel=None) -> list[str]:
    """并行运行**只读调查**子任务：每个子代理强制 viewer 工具策略（禁止一切
    写工具），独立上下文与步数，报告截断回传；用量回卷当前任务账本；
    cancel 透传父任务取消令牌（父取消 → 各并行子代理在安全点停）。

    边界（有意）：不做独立工作区与写入合并——并行写入的冲突与预算归属
    是下一级演化；本版只放开只读探索。
    """
    from concurrent.futures import ThreadPoolExecutor
    from .identity import ToolPolicy, User
    from . import telemetry as _t

    ledger = _t.current_ledger()
    viewer = User("parallel-probe", ("viewer",))
    policy = ToolPolicy(viewer)
    factory = AGENT_FACTORY
    if factory is None:
        from .loop import Agent
        factory = Agent

    def one(task: str) -> str:
        try:
            child = factory(workdir, permission_mode=permission_mode or "auto",
                            tool_policy=policy,
                            ledger=ledger, ledger_source="subagent")
        except TypeError:
            child = factory(workdir, permission_mode=permission_mode)
        if ledger is not None:
            ledger.record("subagent_start", source="subagent",
                          detail=f"[parallel] {task[:100]}")
        child.max_steps = int(os.environ.get("MINIAGENT_SUBAGENT_MAX_STEPS", "30"))
        prompt = ("[只读调查任务] 不得修改任何文件；只使用只读工具收集信息，"
                  "输出简明调查报告。\n" + task)
        result = (child.run(prompt, cancel=cancel) if cancel is not None
                  else child.run(prompt))
        if len(result) > PARALLEL_REPORT_LIMIT:
            result = result[:PARALLEL_REPORT_LIMIT] + "\n...[并行报告已截断]"
        return result

    tasks = [t for t in tasks if str(t).strip()][:10]   # 上限 10 防失控
    with ThreadPoolExecutor(max_workers=max_workers or _subagent_concurrency()) as ex:
        return list(ex.map(one, tasks))


def register_parallel() -> str:
    """注册 delegate_parallel 工具（宿主显式调用，核心注册表默认不变）。"""
    from .tools import tool

    @tool("delegate_parallel", "并行派生多个只读调查子代理（禁止写操作），"
                               "适合分别梳理调用方/现有测试等独立调查。", {
        "type": "object",
        "properties": {
            "tasks": {"type": "string", "description": "子任务列表，分号分隔"},
        },
        "required": ["tasks"],
    }, readonly=True)
    def delegate_parallel(tasks: str) -> str:
        parts = [t for t in str(tasks).split("；") if t.strip()]
        reports = run_parallel_readonly(parts, _cwd_workdir(),
                                        cancel=_runtime_cancel())
        head = [f"[调查 {i+1}] {parts[i]}" for i in range(len(parts))]
        return "\n".join(f"{h}\n{r}" for h, r in zip(head, reports))

    def _runtime_cancel():
        from .tools import _runtime
        return _runtime().cancel

    def _cwd_workdir() -> str:
        from .tools import _workdir
        return _workdir()

    return "delegate_parallel"
