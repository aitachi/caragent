# CarAgent · 汽车维修问答 Harness 框架

> [!TIP]
> **[打开 CarAgent 在线测试页面](http://115.190.62.87/caragent/)**

CarAgent 面向汽车维修问答。接待人员或维修技师可以把车型信息、车主描述、检测记录和适用的维修资料放入工作目录，让模型根据这些材料整理故障现象、指出缺失信息，并说明回答依据。Harness 负责读取文件、调用工具、保留多轮上下文和记录会话。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Deps](https://img.shields.io/badge/deps-requests%20only-8A2BE2)
![Tests](https://img.shields.io/badge/tests-64%2F65-yellow)
![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)

核心 12 模块约 1,700 行（另含 888 行 Web 表面层），Python 3.10+，唯一第三方依赖 `requests`，零编译，Docker 可跑。

> **命名说明**：本仓库对外名称为 **CarAgent**；内部 Python 包名沿用早期代号 `miniagent`（代码目录 `miniagent/`、`MINIAGENT_*` 环境变量、`.miniagent/` 运行时目录及随附 PDF 文档均沿用该名），二者指同一项目。

> 📄 **[完整技术报告（PDF，13 页）](docs/miniagent_report_full.pdf)** — 概览 · 模块设计 · 如何运行 · 对比报告 · 问题与解决 · 工程问答（16 题）· 压力测试
> 📄 **[工程问答独立 PDF](docs/miniagent_interview.pdf)** — DeepSeek Agent 岗三面连环追问 × 实战回答
>
> 每个模块 = 一个文件 = 一个"最小设计" + 必要的第 1~2 级演化；**每份复杂性都对应一个真实痛点**。

---

## 目录

- [维修接待示例](#一次维修接待如何使用)
- [核心特性](#核心特性)
- [设计宪法](#设计宪法)
- [系统知识图谱](#系统知识图谱)
- [三层架构](#三层架构)
- [模块依赖图](#模块依赖图)
- [核心工作流](#核心工作流)
- [一个 Turn 的时序图](#一个-turn-的时序图)
- [工具调用裁决链](#工具调用裁决链)
- [上下文压缩机制](#上下文压缩机制)
- [子代理派生与记忆生命周期](#子代理派生与记忆生命周期)
- [模块设计（13 模块）](#模块设计13-模块)
- [验证证据](#验证证据)
- [四 way 对照](#四-way-对照caragent-vs-kimi-code-vs-dshdeepseek-vs-hermes)
- [安装](#安装)
- [配置（环境变量）](#配置环境变量)
- [用法](#用法)
- [扩展点](#扩展点)
- [已知边界](#已知边界有意不修对应演化阶梯)
- [项目结构](#项目结构)

## 一次维修接待如何使用

例如，车主反映“冷车启动时偶尔抖动”。接待人员可在工作目录中准备一份脱敏接待记录，写明车型、年款、里程、发生条件及已经做过的检查；如有适用的维修手册节选，一并放入目录。启动 CLI 后可直接提问：

> 阅读接待记录，列出车主已经确认的现象、仍需追问的问题，以及技师已记录的检测结果。每项注明来源文件；缺少依据的项目标记为待确认。

现有仓库提供通用 Agent 运行时和工具。维修手册、车型适配数据和车载诊断读数由使用方提供。下文的离线测试衡量工具、沙盒及会话机制；汽车维修回答的准确率仍待领域评测。

## 核心特性

| 特性 | 一句话 |
|---|---|
| **窄腰核心** | 一个循环 + 一个消息列表 + 一个工具调用协议；沙盒/记忆/技能/Hooks/ACP 全挂在边上 |
| **Prompt Cache 神圣** | 同一 Agent 会话内 system 前缀冻结；压缩只替换中段并保留头尾 |
| **自愈语义** | 工具错误、hook 拒绝、参数校验失败一律作为文本回填，模型自行换路；429/5xx 指数退避；上下文溢出→强制压缩重试 |
| **实例级隔离** | 每个 Agent 冻结独立的 ToolRuntime / HookManager 注册表快照，线程/子代理/多 session 不串绑 |
| **安全裁决链** | hardline 14 类模式（yolo 也不放行，先去混淆）→ 未知工具 fail-closed → 只读放行 → ask/auto/yolo；路径型工具在 handler 内强制 realpath 围栏 |
| **上下文治理** | chars/4 × 漂移校准估算超 85% 触发压缩：头尾保留 + 中段 LLM 摘要 + 免疫包裹；工具结果超 50K 落盘只回 2K preview |
| **长期记忆** | MEMORY.md 会话开始冻结快照注入、`save_lesson` 追加写、下个会话生效、注入前逐行 promptware 安检 |
| **三种表面** | CLI 交互 / Web（HTTP + SSE 实时日志 + 并发闸）/ ACP（stdio JSON-RPC 多 session） |
| **可回放账本** | 消息与压缩快照逐行写 JSONL；`--resume` 按事件顺序恢复压缩后的真实上下文 |

## 设计宪法

| | 宪法 | 落地 |
|---|---|---|
| 一 | **Prompt Cache 神圣** | 同一 Agent 会话内 system 前缀冻结；压缩只替换中段并保留头尾 |
| 二 | **窄腰核心** | 核心 = 一个循环 + 一个消息列表 + 一个工具调用协议；沙盒/记忆/技能/Hooks/ACP 全部挂在边上 |

## 系统知识图谱

下图是整个项目的**概念知识图谱**：节点是模块/机制，连线是真实的控制流与数据流关系（连线上的文字即二者之间的关系语义）。

```mermaid
graph LR
    subgraph S["表面层 · 三个入口"]
        CLI["cli.py<br/>终端交互"]
        WEB["web.py<br/>HTTP + SSE"]
        ACP["acp.py<br/>stdio JSON-RPC"]
    end

    subgraph H["Harness · 窄腰核心 + 边挂模块"]
        LOOP(("loop.py<br/>Agent 主循环<br/>ask→act→append"))
        CTX["context.py<br/>preflight 压缩"]
        DRIFT["DriftCalibrator<br/>token 漂移校准"]
        TOOLS["tools.py<br/>ToolRuntime + 11 工具"]
        SBX["sandbox.py<br/>裁决链 + 路径围栏"]
        HOOK["hooks.py<br/>5 事件 + 进程外 hook"]
        MEM[("memory.py<br/>MEMORY.md")]
        SKILL["skills.py<br/>SKILL.md 索引"]
        SUB["subagent.py<br/>delegate_task"]
        SESS[("session.py<br/>JSONL 账本")]
    end

    subgraph M["模型层"]
        LLM["llm.py<br/>OpenAI 兼容客户端"]
        QWEN["qwen3.7-max<br/>30 万上下文"]
    end

    USER(("用户任务")) -->|"入口护栏·超20万字符拒"| LOOP
    CLI --> LOOP
    WEB -->|"独立 workdir + 并发闸"| LOOP
    ACP -->|"多 session 分发"| LOOP

    LOOP -->|"每步 preflight"| CTX
    CTX -->|"85%触发·头尾保留·免疫包裹"| LOOP
    LOOP -->|"messages + 工具 schema"| LLM
    LLM --> QWEN
    LLM -->|"429/5xx·指数退避≤5"| LLM
    LLM -->|"usage 锚点反馈"| DRIFT
    DRIFT -->|"校准 chars/4 估算"| CTX
    LOOP -.->|"溢出自愈·强制压缩重试≤3"| CTX
    LLM -->|"tool_calls"| TOOLS
    TOOLS -->|"校验通过"| SBX
    SBX -->|"hardline→fail-closed→权限 放行"| HOOK
    HOOK -->|"before_tool 放行"| TOOLS
    TOOLS -->|"结果>50K 落盘·只回 2K preview"| LOOP
    LOOP -->|"save_lesson 追加"| MEM
    MEM -->|"会话开始冻结快照注入 system"| LOOP
    SKILL -->|"索引一行常驻·正文按需"| LOOP
    TOOLS -->|"delegate_task 延迟导入"| SUB
    SUB -->|"全新 Agent 实例"| LOOP
    SUB -->|"蒸馏报告≤10K 回主线"| LOOP
    LOOP -->|"逐行追加消息/压缩事件"| SESS
    SESS -->|"resume 顺序重放"| LOOP

    classDef surface fill:#E1F5FE,stroke:#0277BD,color:#01579B
    classDef core fill:#FFF3E0,stroke:#EF6C00,color:#BF360C
    classDef gov fill:#E8F5E9,stroke:#2E7D32,color:#1B5E20
    classDef store fill:#FCE4EC,stroke:#AD1457,color:#880E4F
    classDef model fill:#F3E5F5,stroke:#7B1FA2,color:#4A148C
    class CLI,WEB,ACP surface
    class LOOP core
    class CTX,DRIFT,TOOLS,SBX,HOOK,SUB gov
    class MEM,SESS store
    class LLM,QWEN model
```

**如何读这张图**：从「用户任务」出发，任何入口都汇入 `loop.py` 这个窄腰核心；每次循环先经 `context.py` preflight（窗口没超就原样放行，前缀不动即缓存命中），再把消息列表发给模型；模型要么回文本（不调工具→循环结束），要么回 `tool_calls` 进入"校验→裁决→hook→执行"链；任何一环说"不"都把错误文本回填给模型自行换路 —— **这是 CarAgent 最核心的自愈语义**。记忆与技能注入只发生在 system prompt（前缀冻结），会话与压缩快照逐行落账本，`--resume` 重放。

## 三层架构

```mermaid
graph TB
    subgraph L1["表面层 · Surface"]
        direction LR
        CLI["cli.py<br/>交互 / 一次性任务 / --resume"]
        WEB["web.py<br/>查询表单 + SSE 日志流<br/>每请求独立 workdir + 并发闸"]
        ACP["acp.py<br/>stdio JSON-RPC 宿主<br/>stdout 只走协议帧"]
    end

    subgraph L2["Harness 层 · 窄腰核心 + 8 个边挂模块"]
        direction LR
        LOOP(("loop.py<br/>while 预算内<br/>ask→act→append"))
        CTX["context.py<br/>preflight 压缩"]
        TOOLS["tools.py<br/>11 工具 + 校验 + 结果治理"]
        SBX["sandbox.py<br/>hardline → 三分级 → 路径围栏"]
        HOOK["hooks.py<br/>5 事件 + 进程外 hook 30s 强杀"]
        MEM["memory.py<br/>冻结快照 + 追加 + 注入安检"]
        SKILL["skills.py<br/>索引常驻 + 正文按需"]
        SUB["subagent.py<br/>delegate_task 隔离派生"]
        SESS["session.py<br/>JSONL transcript + 快照重放"]
    end

    subgraph L3["模型层 · Model"]
        LLM["llm.py<br/>429/5xx 退避重试 ≤5<br/>arguments 解析失败降级 error 标记"]
        QWEN["qwen3.7-max<br/>OpenAI 兼容 · 30 万上下文"]
    end

    CLI --> LOOP
    WEB --> LOOP
    ACP --> LOOP
    LOOP --> CTX
    LOOP --> TOOLS
    LOOP --> HOOK
    LOOP --> MEM
    LOOP --> SKILL
    LOOP --> SUB
    LOOP --> SESS
    TOOLS --> SBX
    LOOP --> LLM
    LLM --> QWEN

    classDef l1 fill:#E1F5FE,stroke:#0277BD,color:#01579B
    classDef l2 fill:#FFF3E0,stroke:#EF6C00,color:#BF360C
    classDef l3 fill:#F3E5F5,stroke:#7B1FA2,color:#4A148C
    class CLI,WEB,ACP l1
    class LOOP,CTX,TOOLS,SBX,HOOK,MEM,SKILL,SUB,SESS l2
    class LLM,QWEN l3
```

文字版对照：

```
表面层   cli.py(终端交互/一次性任务) · web.py(HTTP 查询表单 + SSE) · acp.py(stdio JSON-RPC 宿主)
─────────────────────────────────────────────────────────────────
Harness  loop.py(窄腰核心 Agent:while ask→act→append)
          ├─ context.py   每步 preflight 压缩(85% 阈值/头尾保留/免疫包裹)
          ├─ tools.py     Agent 实例级 ToolRuntime + 11 工具 + 校验 + 50K 落盘治理
          ├─ sandbox.py   注册表同源工具集→hardline→三分级→路径工具围栏
          ├─ hooks.py     Agent 实例级 HookManager + 进程外 hook(30s 强杀)+ stop 闩锁
          ├─ memory.py    MEMORY.md 冻结快照 + provenance 追加 + 注入安检
          ├─ skills.py    SKILL.md 索引常驻一行 + 正文按需注入
          ├─ subagent.py  delegate_task 隔离派生(独立上下文/预算/transcript)
          └─ session.py   JSONL transcript + 压缩快照重放(坏行容错)
─────────────────────────────────────────────────────────────────
模型层   llm.py → qwen3.7-max(OpenAI 兼容,429/5xx 指数退避重试)
```

## 模块依赖图

按源码真实 `import` 关系绘制（含四处函数内**延迟导入**以打破加载环，以虚线标注）：

```mermaid
graph TD
    MAIN["__main__.py"] --> CLI["cli.py"]
    CLI --> LOOP["loop.py"]
    CLI --> CTX2["context.py"]
    WEB["web.py"] --> LOOP
    ACP["acp.py"] -.->|"函数内延迟创建 Agent"| LOOP

    LOOP --> CTX["context.py"]
    LOOP --> HOOK["hooks.py"]
    LOOP --> SESS["session.py"]
    LOOP --> TOOLS["tools.py"]
    LOOP --> LLM["llm.py"]
    LOOP --> MEM["memory.py"]
    LOOP --> SBX["sandbox.py"]
    LOOP --> SKILL["skills.py"]

    TOOLS -->|"guard_path 围栏 + sanitized_env"| SBX
    TOOLS -.->|"delegate_task 处理器内"| SUB
    SBX -.->|"未注入名单时兜底读 REGISTRY"| TOOLS["subagent.py"]
    SUB -.->|"AGENT_FACTORY 延迟导入"| LOOP

    classDef entry fill:#E1F5FE,stroke:#0277BD,color:#01579B
    classDef core fill:#FFF3E0,stroke:#EF6C00,color:#BF360C
    classDef leaf fill:#E8F5E9,stroke:#2E7D32,color:#1B5E20
    class MAIN,CLI,WEB,ACP entry
    class LOOP,TOOLS,SUB core
    class CTX,CTX2,HOOK,SESS,LLM,MEM,SBX,SKILL leaf
```

- 入口模块（`__main__` / `cli` / `web` / `acp`）都只依赖 `loop.Agent` 一个构造点；
- `loop.py` 依赖全部 8 个边挂模块，但顶层 import 没有任何模块反向依赖它——**顶层依赖图无环**，窄腰可独立替换；
- 四处函数内延迟导入刻意打破加载环/初始化顺序：`tools→subagent`（delegate 处理器）、`subagent→loop`（AGENT_FACTORY）、`acp→loop`（session/new）、`sandbox→tools`（未注入名单时兜底读 REGISTRY）；
- `context` / `hooks` / `session` / `llm` / `memory` / `skills` 是零内部依赖的叶子模块，可单独测试（`sandbox` 仅一处兜底延迟导入）。

## 核心工作流

```mermaid
flowchart TD
    TASK["用户任务 task"] --> GUARD["入口护栏:超 20 万字符直接拒<br/>零 LLM 消耗"]
    GUARD --> LOOP

    subgraph LOOP["loop.py 窄腰核心 · while 预算内"]
        PRE["context.py preflight<br/>估 token>85% → 头尾保留压缩<br/>中段 LLM 摘要+免疫包裹"] --> LLM["llm.py → qwen3.7-max<br/>429/5xx 退避重试≤5<br/>溢出错误→loop 强制压缩自愈≤3"]
        LLM --> DEC{有 tool_calls?}
        DEC -- 否 --> DONE["终止:最终回答"]
        DEC -- 是 --> VALIDATE{"tools.py 注册表/参数合法?"}
        VALIDATE -- 否 --> FILL
        VALIDATE -- 是 --> JUDGE{"sandbox.py approve 放行?<br/>hardline→fail-closed→只读→模式"}
        JUDGE -- 否 --> FILL
        JUDGE -- 是 --> HOOK["hooks.py before_tool<br/>进程外 30s 强杀 · veto 即阻断"]
        HOOK -- 放行 --> EXEC["tools.py 执行 11 工具<br/>路径工具过 guard_path 围栏<br/>>50K 落盘只回 2K preview"]
        HOOK -- 拒绝 --> FILL["错误文本回填,模型换路"]
        EXEC --> APPEND["result append 只追加,缓存安全"]
        FILL --> APPEND
        APPEND --> SESS["session.py JSONL<br/>逐行追加 · 坏行容错"]
        SESS --> PRE
    end

    LLM -.->|"派生"| SUB["subagent.py delegate_task<br/>独立 messages/transcript/预算 30 步<br/>只回蒸馏报告 ≤10K"]
    SUB -.->|"distill 回主线"| APPEND
    SESS -.->|"save_lesson→下个会话生效"| MEM["memory.py MEMORY.md<br/>Agent 创建时冻结快照<br/>provenance 追加 · 注入安检"]
```

**一个真实 turn 的走读**（历史压测任务，30 万窗口被真实逼近）：模型先 `read_file` 一个 240KB 日志 → 结果治理触发，全量 255,935 字符落盘，模型只见 2,130 字符 preview + 文件路径 → 模型按 preview 判断再 grep 定位 → 若干步后 preflight 估算超 85%，中段被摘要压缩（免疫包裹注入，system 与首条 user 原样保留）→ 任务继续直到最终总结。消息与压缩后的消息快照都写入 transcript；`--resume` 按事件顺序恢复压缩后的真实上下文，而不是回到压缩前。

## 一个 Turn 的时序图

```mermaid
sequenceDiagram
    actor U as 用户
    participant S as 表面层 cli/web/acp
    participant A as Agent · loop.py
    participant C as context.py
    participant L as llm.py
    participant T as tools.py
    participant X as sandbox.py
    participant H as hooks.py
    participant J as session.py

    U->>S: 任务文本
    S->>A: Agent.run(task)
    A->>A: 入口护栏·超 20 万字符直接拒
    A->>H: session_start 事件
    A->>J: 追加 user 消息

    loop 每一步 · 预算 max_steps=60
        A->>C: maybe_compact(messages)
        C-->>A: 未触发→原样返回·前缀不动
        C-->>A: 触发→头尾保留+中段摘要+免疫包裹
        A->>L: chat(messages, 工具 schema)
        L-->>A: content / tool_calls + usage 账本
        A->>J: 追加 assistant 消息

        alt 无 tool_calls
            Note over A: 模型决定终止
        else 有 tool_calls
            loop 每个 tool_call
                A->>T: 注册表查询 + 参数校验
                A->>X: approve · hardline→fail-closed→只读→模式
                A->>H: before_tool
                A->>T: handler 执行·路径工具过围栏 + 结果治理
                A->>H: after_tool · 无论成败统一收到结果
                A->>J: 追加 tool 结果
            end
        end
    end

    A->>H: stop 事件·一次性闩锁防永续
    A->>H: session_end 事件
    A->>J: usage 账本落盘
    A-->>U: 最终回答
```

## 工具调用裁决链

一次 `tool_call` 从模型返回到结果回填，要过 5 道闸门；**任何一道说"不"都不执行 handler，错误文本回填让模型换路**（自愈语义）：

```mermaid
flowchart TD
    TC["模型返回 tool_call"] --> P{"arguments JSON 解析成功?"}
    P -- "否" --> E1["error 标记回填<br/>不触发 hook/handler"]
    P -- "是" --> V{"注册表存在且<br/>required/类型/额外参数校验通过?"}
    V -- "否" --> E1
    V -- "是" --> HL{"hardline 14 类模式命中?<br/>先去混淆:NFKC+$IFS 折叠+去引号拼接<br/>rm -rf / · mkfs · dd 裸设备 · fork 炸弹 · shutdown…"}
    HL -- "是" --> E2["拒绝 · yolo 也不放行"]
    HL -- "否" --> K{"已知工具?<br/>名单来自 ToolRuntime 同一快照"}
    K -- "否" --> E3["fail-closed 拒绝"]
    K -- "是" --> R{"readonly?"}
    R -- "只读" --> H{"before_tool hook<br/>进程外·30s 强杀"}
    R -- "写操作" --> M{"权限模式 ask/auto/yolo<br/>ask 需用户确认"}
    M -- "未确认" --> E4["permission denied"]
    M -- "放行" --> H
    H -- "veto" --> E5["blocked by hook 回填"]
    H -- "放行" --> EX["handler 执行"]
    EX --> PEN{"路径型工具?<br/>guard_path realpath 围栏"}
    PEN -- "越出 workdir" --> F
    PEN -- "否/围栏内" --> G{"结果 >50K 字符?"}
    G -- "是" --> D["全量落盘 .miniagent/tool_results/<br/>只回 2K preview + 路径"]
    G -- "否" --> AT["after_tool 统一收到结果"]
    D --> AT
    E1 --> F["错误文本 append 回填<br/>模型自行换路"]
    E2 --> F
    E3 --> F
    E4 --> F
    E5 --> F
    AT --> APP["append 到 messages<br/>只追加·缓存安全"]
    F --> APP
```

## 上下文压缩机制

```mermaid
flowchart TD
    IN["messages 序列<br/>system · user₁ · assistant · tool · … · userₙ"] --> EST{"chars/4 × 漂移系数估算<br/>> 85% × MAX_CONTEXT?"}
    EST -- "否" --> PASS["原样返回<br/>前缀未动 → Prompt Cache 命中"]
    EST -- "是" --> CUT["定界<br/>head = system + 首条 user<br/>tail 从尾部倒走 ≤20% 预算<br/>不切 tool_call/result 对"]
    CUT --> SUM["中段发给 LLM 摘要<br/>以 CONTEXT COMPACTION — REFERENCE ONLY<br/>免疫包裹注入"]
    SUM --> FAIL{"摘要失败?"}
    FAIL -- "是" --> FO["fail-open<br/>保留原消息·不阻塞主循环"]
    FAIL -- "否" --> OUT["新 messages = head + 摘要 + tail<br/>compact 事件快照写入 transcript"]
    OUT --> RESUME["--resume 重放的是<br/>压缩后的真实上下文"]
```

三个关键不变量：**head 冻结**（前缀缓存神圣）；**协议对不切**（tool_call 与其 result 永不分离，避免 OpenAI 协议报错）；**最新用户消息必须在 tail**（一次性任务首条 user 已在 head 时除外；摘要不作为指令执行，免疫包裹防提示注入）。

## 子代理派生与记忆生命周期

```mermaid
flowchart TD
    P["父 Agent · loop.py"] -->|"delegate_task(task)"| R["subagent.run_subagent"]
    R --> N["全新 Agent 实例<br/>独立 messages · ToolRuntime · HookManager<br/>独立 transcript · 预算 30 步 · stop 闩锁"]
    N -->|"同前缀 system"| CACHE["Prompt Cache 暖启动"]
    N --> W["有意共享<br/>workdir · 项目文件 · MEMORY.md"]
    N -->|"run(task) 自主探索"| D["最终文本 distill 截断 ≤10K"]
    D -->|"只回蒸馏报告·过程不进主线"| P
    P -.->|"父压缩只作用父 messages<br/>物理上碰不到子代理"| N
```

```mermaid
flowchart LR
    subgraph SN["会话 N"]
        S0["session_start"] --> BAKE["读取 MEMORY.md<br/>逐行注入安检·promptware 过滤"]
        BAKE --> FRZ["烘焙进 system 尾部后冻结<br/>前缀缓存神圣"]
        FRZ --> RUN["运行中 save_lesson<br/>教训规范为单条记录"]
    end
    RUN --> FILE[("MEMORY.md<br/>UTC provenance 追加写<br/>超限 tmp+rename 截断")]
    FILE -->|"下个会话生效"| SN1["会话 N+1 的快照注入"]
```

## 模块设计（13 模块）

每模块：职责 → 分级 → 防什么事故。分级含义：**[L0]** 骨架（能跑）· **[L1]** 健壮（失败路径处理）· **[L2]** 生产化（生产事故反推的机制）· **[L3]** 演化（对照 kimi/Hermes 的下一级，按需取不强上）。

| # | 模块 | 行数 | 职责一句话 | 分级 | 防什么事故 | 参照物 |
|---|---|---|---|---|---|---|
| 1 | `loop.py` | 238 | 主循环 ask→act→append·溢出自愈·用量账本，唯一窄腰核心 | [L2] | 死循环烧钱、崩溃丢进度、不可回放 | kimi 主循环 |
| 2 | `context.py` | 156 | 每步 preflight 压缩（85% 阈值） | [L2] | token 溢出即死；粗暴截断打碎缓存 | kimi 阈值+头尾保留 |
| 3 | `tools.py` | 372 | 实例级 runtime+11 工具注册/校验/治理 | [L2] | 会话串绑、schema 漂移、超长结果灌窗 | kimi 截断+落盘 |
| 4 | `sandbox.py` | 120 | 注册表同源名单+hardline+权限+路径围栏 | [L3] | 未知工具、危险命令、路径越界 | Hermes hardline 先于 yolo |
| 5 | `memory.py` | 103 | 冻结快照+追加+快照/搜索注入安检 | [L2] | 跨项目串记忆、毒记忆劫持新会话 | kimi AppendLogStore |
| 6 | `skills.py` | 86 | 索引一行常驻，正文按需取 | [L1] | 提示词膨胀撑爆前缀缓存 | kimi 三层披露 |
| 7 | `hooks.py` | 166 | 实例级 5 事件+进程外 hook+闩锁 | [L2] | 会话串 hook、hook 崩溃、stop 死锁 | kimi stopHook 闩锁 |
| 8 | `acp.py` | 104 | stdio JSON-RPC 多 session 分发 | [L1] | 一条 print 毁掉协议流、session 串线 | ACP 协议 |
| 9 | `session.py` | 130 | JSONL 消息/压缩快照重放+TTL | [L2] | 压缩后 resume 回退；并发文件名碰撞 | kimi append-only |
| 10 | `subagent.py` | 38 | delegate_task 上下文隔离派生 | [L1] | 探索污染主线；父子压缩分叉 | kimi 扁平子代理 |
| 11 | `llm.py` | 114 | OpenAI 兼容+退避重试+解析降级 | [L2] | 429/5xx、arguments 解析失败 | kimi 重试语义 |
| 12 | `cli.py` | 107 | 交互/一次性 + resume/cleanup/acp | [L1] | GBK 乱码、无恢复入口 | — |
| 13 | `web.py` | 888 | HTTP 表面+SSE 日志流+独立 workdir+并发闸 | [L1] | 请求串目录、超时后并发闸失效 | — |

### 逐模块详述

**1. 主循环 `loop.py`[L2]** — ask→act→append。消息列表是会话状态；终止由模型决定（不调工具即结束）；工具错误作为文本回填让模型自愈；正常步骤只追加，压缩则以显式快照事件替换中段。`MAX_STEPS`（默认 60）预算硬墙兜底，耗尽后给一次 grace 收尾调用；`_chat` 认领 provider 溢出错误——强制压缩后重试、连续 3 次放弃；`DriftCalibrator` 用 provider 真实 usage 锚点持续校准 chars/4 估算（指数滑动平均 α=0.3，锚点夹在 [0.25,4] 防单点畸形）；usage 账本逐 turn 落 transcript。

**2. 上下文 `context.py`[L2]** — chars/4 粗估；超 85% `MAX_CONTEXT`（默认 30 万）触发，未触发原样返回（缓存安全）。head = system + 首条 user；tail 从尾部倒走 ≤20% 预算；**不切 tool_call/result 对**；最后一条 user 必须在 tail。中段 LLM 摘要以 `[CONTEXT COMPACTION — REFERENCE ONLY]` 免疫包裹；摘要失败 fail-open 不阻塞主循环。

**3. 工具 `tools.py`[L2]** — schema+handler 字典注册表。11 个内置工具：`read_file` / `list_dir` / `grep` / `glob` / `write_file` / `edit_file` / `bash` / `skill_view` / `save_lesson` / `delegate_task` / `memory_search`。每个 Agent 创建时冻结一个 `ToolRuntime` 注册表快照并绑定自己的 sandbox/skills/memory；required、类型、额外参数和重复/非法注册都 fail-fast。结果超 50K 字符全量落盘 `.miniagent/tool_results/`，模型只见 2K preview + 路径；bash 120s 超时被杀、输出 30K 截断、子进程环境剥离 KEY/TOKEN 类变量；grep 限 200 行命中；edit_file 要求 old 文本唯一匹配；delegate_task 继承父代理权限模式。

**4. 沙盒权限 `sandbox.py`[L3 最小版]** — 已知工具/只读属性由当前 ToolRuntime 生成，不再维护第二份易漂移名单。裁决顺序：hardline 14 类危险模式（`rm -rf /`、rm 系统目录/`--no-preserve-root`、mkfs、dd 裸设备、fork 炸弹、shutdown/reboot、kill -1、chmod -R 777 /、写 authorized_keys、覆写 /dev/sd* 等，**yolo 也不放行**；匹配前先做 NFKC 归一化 + `$IFS` 折叠 + 引号拼接去混淆）→ 未知工具 fail-closed → 只读放行 → ask/auto/yolo。所有内置路径型文件工具在 handler 内经 realpath workdir 围栏（`guard_path`）；bash 仅固定 cwd、120s 超时、剥离敏感环境变量并做规则裁决，**不是容器/进程级文件系统隔离**。

**5. 记忆 `memory.py`[L2]** — 每个 workdir 独立一份 `MEMORY.md`；会话开始烘焙快照后冻结，会话中 `save_lesson` 追加且下个会话生效。lesson 被规范为单条记录，快照与 `memory_search` 都逐行做 promptware 过滤（命中"忽略以上指令/角色冒充/围栏回显"等威胁模式的行替换为占位符）；超限（8,000 字符）按行保留最近条目（≤6,000 字符），tmp+rename 原子替换。相同 workdir 的会话有意共享项目记忆，不同 workdir 不共享。

**6. 技能 `skills.py`[L1]** — 扫描项目 `skills/` 与 workdir `.miniagent/skills/`；frontmatter（name/description）常驻 system prompt 一行索引。正文按需：`skill_view(name)` 工具取全文（三层披露的最小两层）。

**7. Hooks `hooks.py`[L2]** — 每个 Agent 从全局配置复制独立 `HookManager`，`on_event` 不会污染其他会话。5 事件：`session_start` / `session_end` / `before_tool` / `after_tool` / `stop`；只有 before_tool 和 stop 可阻断。未知/畸形/权限拒绝的调用不会触发 before_tool。

**8. ACP `acp.py`[L1]** — 方法：initialize / session/new / session/prompt；未知带 id 方法显式 `-32601`；notification 静默。stdout 只走协议帧，日志全重定向 stderr。

**9. 会话持久化 `session.py`[L2]** — 每条消息/事件一行 JSON；压缩与溢出自愈事件携带替换后的消息快照，resume 按事件顺序恢复。会话文件名用独占创建避免同秒并发碰撞；坏行跳过，TTL 默认 30 天。resume 前修复孤儿协议对：孤儿 tool 消息丢弃、缺 result 的 assistant 补占位结果——防 transcript 崩溃截断后下一条 chat 直接 400。

**10. 子代理 `subagent.py`[L1]** — `delegate_task` 派生全新 Agent 实例：独立 messages / ToolRuntime / HookManager / transcript / 预算 / stop 闩锁。父压缩碰不到子上下文，只回传最终文本（≤10K）。为了能操作同一项目，子代理**有意共享 workdir 与该目录的项目记忆/文件**；这不是文件写入隔离。

**11. LLM 客户端 `llm.py`[L2]** — OpenAI 兼容 chat；`enable_thinking:false`（qwen3 系必须）；429/5xx/超时指数退避 ×2 上限 30s + 20% 抖动 + 尊重 Retry-After，最多 5 次；请求超时 300s；arguments JSON 解析失败降级为 error 标记、作为工具错误回填，而不会调用 hook/handler。上下文溢出的自愈（强制压缩重试 ≤3）由 `loop._chat` 认领实现（见 1）。

**12. CLI `cli.py`[L1]** — 交互/一次性两种形态 + `--resume` 重放 / `--cleanup-days` 清理 / `--acp` 进程模式；`/exit` `/memory` `/compact`（显示压缩前后估算 token 与漂移系数）；ask 模式经 stdin `[y/N]` 确认；启动即 stdout/stderr reconfigure utf-8（Windows GBK 修复）。

**13. Web `web.py`[L1]** — `GET /` 查询表单页 + 实时日志面板；`POST /api/query` 在线运行；`POST /api/run` + `GET /api/stream/<id>` SSE 实时事件流（llm/tool/usage/耗时）；`GET /api/run/<id>` 最终状态。每个请求生成独立 workdir；默认并发闸为 1。HTTP 超时只能放弃等待，不能安全杀死 Python 工作线程，因此闸门会保持占用到后台任务真实结束，避免超时任务与新任务重叠。支持多轮会话：同一 session_id 复用 Agent 实例，消息列表与 workdir 跨轮连续；LoggedLLM 包装器把每步 llm/tool/usage 事件实时广播给 SSE 订阅者。

### 每模块工作流（分层表）

| 模块 | 层 | 输入 | 输出 | 处理（关键步骤） |
|---|---|---|---|---|
| loop | 主管 | messages（上轮） | 最终文本/新 messages | ① preflight 压缩检查→② llm.chat（溢出→强制压缩重试≤3）→③ 有 tool_calls?→裁决链→执行→append→回①；无→终止 |
| context | 治理 | messages + MAX_CONTEXT | 压缩后 messages | ① chars/4 估算→② >85%? 否=原样返回（缓存安全）→③ head=system+首 user 定界→④ tail 倒走 ≤20% 预算、不切协议对→⑤ 中段 LLM 摘要+免疫包裹→⑥ 失败 fail-open |
| tools | 执行 | tool_calls（name+args） | result 消息（或落盘路径） | ① 实例注册表查名→② required/类型/额外参数校验→③ sandbox→before_tool→handler→after_tool→④ >50K 落盘 |
| sandbox | 裁决 | 已注册 tool+args+模式 | 允许/询问/拒绝 | ① 注册表同源名单→② hardline（去混淆后匹配 14 类模式）→③ 只读/ask/auto/yolo→④ 路径围栏由工具 handler 内 guard_path 强制；bash 仅规则裁决+环境剥离+120s 超时 |
| hooks | 事件 | 5 事件 payload | 放行/veto | ① 查回调表→② 进程外 hook：子进程+stdin JSON→③ 30s 强杀→④ stdout 裁决；stop 事件：一次性闩锁防永续 |
| memory | 会话边界 | MEMORY.md（磁盘） | system 尾部快照/追加结果 | session_start：① 读文件→② 逐行注入安检→③ 烘焙 system 后冻结；会话中：save_lesson→UTC provenance 追加；超限→tmp+rename 截断 |
| skills | 按需 | skills/ 目录 | 索引行/skill 正文 | ① 扫描 frontmatter→② name+description 一行进 system（常驻）→③ skill_view(name) 按需取正文 |
| subagent | 派生 | task 描述 | distill 报告（≤10K） | ① 全新 Agent 实例（独立 messages/transcript/预算 30）→② 同前缀 system（暖缓存）→③ 子代理独立 mini-loop→④ 最终文本截断回传，过程不进主线 |
| session | 持久 | 消息/压缩事件 | JSONL 一行 | ① append→② compact/overflow 快照替换旧上下文→③ resume 顺序重放，坏行跳过→④ 孤儿协议对修复（孤儿 tool 丢弃/缺 result 补占位）→⑤ TTL 清理 |
| llm | 通信 | messages+tools schema | resp（content+tool_calls+usage） | ① enable_thinking:false→② 429/5xx/超时指数退避≤5（Retry-After 优先）→③ arguments 解析失败降级 error 标记→④ usage 透传（账本累加在 loop） |
| acp | 表面 | stdin JSON-RPC 帧 | stdout 协议帧 | ① 每行一帧解析→② initialize/session_new/session_prompt 分发→③ 未知带 id→-32601→④ notification 静默；日志全走 stderr |
| cli | 表面 | argv/交互输入 | Agent 调用 | ① utf-8 reconfigure→② 形态分派（交互/一次性/--resume/--cleanup-days/--acp）→③ 交互命令 /memory /compact /exit |
| web | 表面 | HTTP 请求/SSE 订阅 | HTML/JSON/SSE 流 | ① 查询表单页→② 独立 workdir+并发闸→③ 后台线程跑 Agent→④ SSE 实时推 llm/tool/usage 事件→⑤ 超时不杀线程，闸保持到任务真实结束 |

## 验证证据（本次回归 + 原仓库历史记录）

| 验证 | 结果 |
|---|---|
| 历史离线模块回归（FakeLLM/Mock，覆盖 13 个模块） | **57/57 OK**（本机 + dev-server Docker） |
| 当前离线回归（2026-12-02） | 65 项中 64 项通过；Web 表单测试仍断言旧入口 `/api/query`，当前表单提交到 `/api/run` |
| 本次在线模型回归 | 未运行：dev-server 未配置 `MINIAGENT_API_KEY`；未借用其他项目密钥 |
| 现场写项目 taskcli（待办 CLI） | 18 tests OK，agent 自愈空 JSON bug 并沉淀教训 |
| Docker 内现场写项目 expense-cli | 15 tests OK，干净容器复跑一致 |
| 5 个复杂压力任务（T1–T5） | 39/19/54/26 tests OK，73 次工具调用 0 错误 |
| hook 阻断适配探针 | pip install 被进程外 hook 阻断→模型不重试、改标准库完成 |
| 大文件结果治理 | 241KB 日志→模型只见 2,130 字符 preview，全量落盘 |
| --resume 会话恢复 | 重放后模型准确回忆上轮文件名与统计结果 |
| 上下文压缩实战（小窗口强制） | 压缩真实触发 2 次，免疫包裹注入，任务完成 |
| delegate_task 子代理 | 父子 transcript 分离；子代理 11 次探索仅回传蒸馏报告 |
| 密钥卫生 | 子进程环境剥离 KEY/TOKEN 类变量；工作区零密钥痕迹 |

### 历史压力测试（原仓库 2026-08-16 记录，本次未重跑在线模型）

A 组 3 个编译类任务 + B 组 5 个复杂编程任务 + C 组 5 用户×20 轮并发多轮对话（强制小窗口压 context/memory 压缩），全部现场真跑：

| # | 任务 | 结果 | 说明 |
|---|---|---|---|
| C1 | C 词频统计程序（检测 gcc/tcc/cl 并编译） | 降级完成 | 本机无 C 编译器→诚实报告，Python 等价实现验证 the=3 |
| C2 | LaTeX 中文短文 report.tex，xelatex 编译 | 通过 | 两轮编译（第二轮解决交叉引用），PDF 1 页 41KB，0 error |
| C3 | Python 包 mylib（setup.py）+pip editable 安装+断言 | 通过 | fib(10)==55 / is_prime(97) / sort 全过 |
| P1 | JSON 解析器（纯 Python，25 测试） | 通过 | 独立复跑 29 tests OK（含 \uXXXX 代理对/前导零拒绝） |
| P2 | Markdown→HTML 渲染器（20 测试） | 通过 | 标题/嵌套列表/围栏代码块/行内格式全覆盖 |
| P3 | 线程安全 LRU+TTL 缓存装饰器（15 测试） | 通过 | 10 线程×100 次并发读写正确 |
| P4 | 表达式求值器（递归下降，18 测试） | 通过 | 变量赋值/一元负号/比较/除零与未知变量错误 |
| P5 | 优先级队列+SQLite 持久化（15 测试） | 通过 | 崩溃恢复顺序不变；重试 3 次入死信；backoff 生效 |
| X1 | 5 用户×20 轮并发，MAX_CONTEXT=12000 强制压缩 | **100/100 轮 exit 0** | 总墙钟 99s；暴露 4 项真实问题（详见报告 §7） |

历史压测记录了跨进程 resume 丢失压缩摘要、长会话成本爬升、压缩摘要粒度、小窗口抖动等问题；其中 resume 丢失压缩摘要已修复，其余分析保留在[完整报告 §7](docs/miniagent_report_full.pdf)。

## 四 way 对照：CarAgent vs kimi-code vs dsh（DeepSeek） vs Hermes

| 模块 | CarAgent | kimi-code | dsh (DeepSeek) | Hermes |
|---|---|---|---|---|
| 主循环 | while 三行语义+预算硬墙 | turn/step 队列+错误处理器插件链 | 全仓唯一具体循环（loop-agent）；取消与静止是一等公民 | 预算驱动 while+refund 记账 |
| 上下文 | 单层估算 85%+头尾保留 | 双层计量（锚点实测+估算）+阻塞式 job | 三层装配线；上下文预算守门人独立成模块 | 四阶段压缩+三重反抖动+压缩锁 |
| 工具 | 字典注册表+结果治理 | 三层折叠+双 policy 正交 | 插件即工具；268 子包按 50 功能域组装 | AST 自动发现+足迹 6 级阶梯 |
| 沙盒 | hardline+去混淆+三分级（进程内） | 12 节静态权限链（进程内，微秒级） | 进程级文件效果沙盒+E2B 远程执行世界 | 8 层纵深+Smart Approval+网络出口隔离 |
| 记忆 | MEMORY.md 冻结快照+安检 | 无跨会话记忆（有意） | 无 memory 模块（有意）：日志即记忆 | 双路注入+fork 巩固+漂移检测 |
| 技能 | frontmatter 两层披露 | 双路激活+wire 记账 | 三件套+Provider 契约+双层注册表 | 纯文档契约+紧/松双闭环 curator |
| 子代理 | delegate_task 单点派生 | 扁平子代理+swarm 限速 | 编排层独立成章：6 provider+Workflow 引擎+Ralph | fork 5 重隔离 |
| 持久化 | JSONL 追加重放 | wire.jsonl 事件溯源 | SessionEvent 日志，"logged" 不变量 | SQLite 双 FTS5+软删归档 |
| **设计理念** | **最小完备，痛了再加** | 确定性优先，用户在场 | 归约主义：拒绝新状态容器 | 纵深防御，无人值守 |

**三点结构性观察**：① 记忆的四种答案是四方分歧最大的地方 — CarAgent 平文件快照 / kimi 干脆不要 / dsh 用"没有 memory 模块"这个否定本身作答案（日志即记忆）/ Hermes 上双路注入+巩固流水线；② 沙盒的进程边界是第二个分水岭：CarAgent/kimi 在进程内做规则裁决（快但同进程），dsh/Hermes 把执行推到进程级沙盒（慢一档但爆炸半径小一档）；③ 插件化的代价在 dsh 上可见：268 子包换来可整包替换的 loop，CarAgent 的单包是刻意的反面选择。

**什么时候选谁**：CarAgent 教学与二次开发基座，每个模块一眼看完；能力缺口（流式、swarm 调度、反抖动、MCP）是有意留白。kimi-code 型有人盯着的编程 CLI，延迟与确定性优先。Hermes 型无人值守多表面平台，安全边界与状态可恢复优先，代价是数倍代码量。

## 安装

```bash
pip install -r requirements.txt   # 唯一依赖 requests
```

Windows 可用一键启动脚本（装依赖 + 启动 Web 界面，支持 `-Mode cli` / `-ApiKey` / `.env.local`）：

```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1            # Web 模式，默认 http://127.0.0.1:19120/
powershell -ExecutionPolicy Bypass -File .\start.ps1 -Mode cli  # 终端交互模式
```

## 配置（环境变量）

API key 只走环境变量，绝不进代码与镜像。

| 变量 | 说明 | 默认 |
|---|---|---|
| `MINIAGENT_API_KEY` | LLM API key（必填，运行时注入） | — |
| `MINIAGENT_BASE_URL` | OpenAI 兼容接口 | DashScope compatible-mode |
| `MINIAGENT_MODEL` | 模型名 | `qwen3.7-max` |
| `MINIAGENT_WORKDIR` | 沙盒围栏根目录 | 当前目录 |
| `MINIAGENT_PERMISSION` | `ask` / `auto` / `yolo` | `auto` |
| `MINIAGENT_MAX_CONTEXT` | 上下文窗口 tokens（阈值 85%） | 300000 |
| `MINIAGENT_MAX_STEPS` | 每 turn 步数预算 | 60 |
| `MINIAGENT_SUBAGENT_MAX_STEPS` | 子代理独立步数预算 | 30 |
| `MINIAGENT_MAX_INPUT_CHARS` | 入口最大输入字符（超限拒） | 200000 |
| `MINIAGENT_WEB_PORT` / `_TIMEOUT` / `_CONCURRENCY` / `_ROOT` | Web 表面层参数 | 19120 / 600 / 1 / 临时目录 |

## 用法

```bash
# 交互模式（/exit 退出，/memory 看记忆，/compact 手动压缩）
python -m miniagent --workdir /path/to/project

# 一次性任务
python -m miniagent --workdir ./case --permission ask --task "读取接待记录，按已知现象、已做检查、待追问事项整理，并注明来源文件。"

# 恢复会话（重放 transcript 继续）
python -m miniagent --workdir ./proj --resume .miniagent/sessions/<ts>.jsonl

# Docker（API key 运行时 -e 注入，绝不写进镜像）
docker run --rm -v /tmp/ws:/workspace -e MINIAGENT_API_KEY=$KEY miniagent:latest \
  --task "阅读工作目录中的工单，总结已记录的检测结果并标注资料缺口。"

# ACP 宿主（stdout 只走协议帧，日志全在 stderr）
python -m miniagent --acp

# Web 表面层（查询表单 + SSE 实时日志 + 并发闸 + 每请求独立 workdir）
python -m miniagent.web

# 测试（65 个离线测试，FakeLLM/Mock 不触网）
python tests/test_all.py
```

## 扩展点

| 扩展 | 位置 | 说明 |
|---|---|---|
| 自定义技能 | `skills/<name>/SKILL.md` | frontmatter 写 name/description，正文即操作手册 |
| 进程外 hook | 项目 `hooks.d/` 或 workdir `.miniagent/hooks.d/` 下的 `<event>_*.py`（也支持 `.sh` 与 `*_<event>.*` 命名） | stdin 收 JSON；stdout 打印 `{"decision":"block","reason":...}` 即阻断 |
| 新工具 | `tools.py` | `@tool` 装饰器在 Agent 创建前注册；schema/只读属性自动进入 ToolRuntime 与 sandbox |

### 工具注册与调用顺序

```python
from miniagent.tools import tool

@tool("add_numbers", "计算两个整数之和。", {
    "type": "object",
    "properties": {
        "left": {"type": "integer"},
        "right": {"type": "integer"},
    },
    "required": ["left", "right"],
}, readonly=True)
def add_numbers(left: int, right: int) -> str:
    return str(left + right)
```

注册必须在创建 `Agent` 前完成；Agent 随后冻结 schema/handler/readonly 快照。调用按"解析错误/注册表/参数校验 → sandbox → before_tool → handler → after_tool → 结果治理"执行。重复名、非法名和非 object schema 在注册时直接报错；运行中新增工具只对之后创建的 Agent 生效。

## 已知边界（有意不修，对应演化阶梯）

- 极小窗口压缩 thrash（第 6 级反抖动三件套，真实长会话逼近 30 万窗口时加）
- LLM 非流式（第 1 级流式解析，交互体验成瓶颈时加）
- 无并发子代理调度 swarm（第 5 级，并行探索需求出现时加）
- 无 MCP 外部工具桥接（第 8 级）
- 无 LLM 兜底裁决 Smart Approval（第 10 级，无人值守部署时加）
- bash 不是 OS 级沙盒；无人值守运行应放进容器/E2B 等进程隔离环境
- 同一 workdir 的父/子代理有意共享项目文件和 `MEMORY.md`；隔离的是上下文与运行时绑定

## 项目结构

```
miniagent/          # 13 个模块，每个 = 一个文件 = 一章的最小设计
├── loop.py         # 窄腰核心：while ask→act→append（238 行）
├── context.py      # preflight 压缩（156 行）
├── tools.py        # 实例级 ToolRuntime + 11 工具注册表（372 行）
├── sandbox.py      # 注册表同源裁决链（120 行）
├── hooks.py        # 实例级 HookManager + 5 事件（166 行）
├── memory.py       # MEMORY.md 冻结快照（103 行）
├── skills.py       # 技能索引（86 行）
├── subagent.py     # delegate_task（38 行）
├── session.py      # JSONL transcript + 压缩快照重放（130 行）
├── llm.py          # OpenAI 兼容客户端（114 行）
├── acp.py          # JSON-RPC 宿主（104 行）
├── cli.py          # 终端表面（107 行）
└── web.py          # HTTP 表面 + SSE（888 行）
docs/               # 完整报告 PDF + 工程问答 PDF
skills/             # 内置技能（commit / py-test）
hooks.d/            # 示例进程外 hook
tests/              # 65 个离线模块/隔离回归测试
report/             # 报告源文件（XeLaTeX + HTML）
```

设计与决策详情见 `DESIGN.md`；完整论证见[技术报告 PDF](docs/miniagent_report_full.pdf)。素材来源：《Agent 模块化设计教程 v2》· kimi-code v0.34 · hermes-agent 0.18.0。
