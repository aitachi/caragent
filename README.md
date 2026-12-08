# CarAgent · 汽车维修问答 Harness 框架

> [!TIP]
> **[打开 CarAgent 在线测试页面](http://115.190.62.87/caragent/)**

CarAgent 面向汽车维修问答。接待人员或维修技师可以把车型信息、车主描述、检测记录和适用的维修资料放入工作目录，让模型根据这些材料整理故障现象、指出缺失信息，并说明回答依据。Harness 负责读取文件、调用工具、保留多轮上下文和记录会话；**维修角色与专用工具集**负责把通用运行时约束成「查工单、检索适配手册、记录实测值、必要时转人工复核」的诊疗流程。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Deps](https://img.shields.io/badge/deps-requests%20only-8A2BE2)
![Tests](https://img.shields.io/badge/tests-121%2F121-brightgreen)
![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)

核心 24 模块约 4,330 行（另含 1,221 行 Web 表面层），Python 3.10+，唯一第三方依赖 `requests`，零编译，Docker 可跑。

> **命名说明**：本仓库对外名称为 **CarAgent**；内部 Python 包名沿用早期代号 `miniagent`（代码目录 `miniagent/`、`MINIAGENT_*` 环境变量、`.miniagent/` 运行时目录均沿用该名），二者指同一项目。随附报告已按 CarAgent 品牌整理。

> **[分布式会话部署与 100 / 200 / 500 人在线实测](loadtest/evidence_session_pg/REPORT.md)** · [FastAPI / Redis / Celery / PostgreSQL 安装与接口](production/README.md)
>
> 🧱 **[专有模块一 · Session & Concurrency Infrastructure（让 Agent 稳定运行）](#专有模块一--session--concurrency-infrastructure让-agent-稳定运行)** —— 多用户 · 多会话 · 并发 · 调度 · 持久化
> 📈 **[专有模块二 · Learning & Evaluation System（让 Agent 越来越好）](#专有模块二--learning--evaluation-system让-agent-越来越好)** —— 数据采集 · 质量评估 · SFT · RL · 持续迭代
>
> **[完整工单强化学习实验（PDF）](report/rl_workflows.pdf)** · [5 万条工单的数据审计](rl/workflow_audit.json) · [五种子干预与对照统计](rl/interventions/audit.json) · [初轮四种算法的成绩](rl/comparison.json)
>
> 📄 **[完整技术报告（PDF，9 页）](docs/caragent_report_full.pdf)** — 概览 · 模块设计 · 如何运行 · 对比报告 · 问题与解决 · 工程问答（16 题）· 压力测试 + 2026-12 增补（运行可控性八模块 + 维修业务五模块）
> 📄 **[工程问答独立 PDF](docs/caragent_interview.pdf)** — DeepSeek Agent 岗三面连环追问 × 实战回答
>
> 每个模块 = 一个文件 = 一个"最小设计" + 必要的第 1~2 级演化；**每份复杂性都对应一个真实痛点**。

---

## 目录

- [维修接待示例](#一次维修接待如何使用)
- [核心特性](#核心特性)
- [专有模块一：Session & Concurrency Infrastructure](#专有模块一--session--concurrency-infrastructure让-agent-稳定运行)
- [专有模块二：Learning & Evaluation System](#专有模块二--learning--evaluation-system让-agent-越来越好)
- [设计宪法](#设计宪法)
- [系统知识图谱](#系统知识图谱)
- [三层架构](#三层架构)
- [模块依赖图](#模块依赖图)
- [核心工作流](#核心工作流)
- [一个 Turn 的时序图](#一个-turn-的时序图)
- [工具调用裁决链](#工具调用裁决链)
- [上下文压缩机制](#上下文压缩机制)
- [子代理派生与记忆生命周期](#子代理派生与记忆生命周期)
- [任务生命周期与取消（H01）](#任务生命周期与取消h01)
- [会话恢复与幂等（H02）](#会话恢复与幂等h02)
- [多用户会话与并发](#多用户会话与并发session--concurrency)
- [维修业务：工单生命周期](#维修业务工单生命周期)
- [维修业务：诊断追问工作流](#维修业务诊断追问工作流)
- [模块设计（23 模块）](#模块设计23-模块)
- [验证证据](#验证证据)
- [四 way 对照](#四-way-对照caragent-vs-kimi-code-vs-dshdeepseek-vs-hermes)
- [安装](#安装)
- [配置（环境变量）](#配置环境变量)
- [用法](#用法)
- [扩展点](#扩展点)
- [已知边界](#已知边界有意不修对应演化阶梯)
- [项目结构](#项目结构)

## 一次维修接待如何使用

例如，车主反映“冷车启动时偶尔抖动”。接待人员可在工作目录中准备一份脱敏接待记录，写明车型、年款、里程、发生条件及已经做过的检查；如有诊断仪导出报告（CSV/JSON）或适用的维修手册节选，一并放入目录。启动 CLI 后可直接提问：

> 阅读接待记录，列出车主已经确认的现象、仍需追问的问题，以及技师已记录的检测结果。每项注明来源文件；缺少依据的项目标记为待确认。

维修角色（默认 `--role repair`）的回答固定分四段：**【已知事实】【待确认】【建议检查】【依据】**；手册引用只允许来自 `search_manuals` 返回的 citation（含版本与页码，如 `v2021-Rev.B §3 (p.3-12)`）；信息不足时 `suggest_next_check` 给出最有区分度的追问——**单凭故障码不会得到已确诊、应换件的结论**；涉及制动/气囊/转向/高压等安全关键项时，工单转 `pending_review` 由持证技师复核。随仓示例：`docs/manuals/`（A200/B300 手册节选）与 `docs/samples/`（诊断仪导出样例）。

汽车维修回答的准确率仍待领域评测；本仓库的离线测试衡量工具、沙盒、会话与维修业务机制。

## 核心特性

| 特性 | 一句话 |
|---|---|
| **窄腰核心** | 一个循环 + 一个消息列表 + 一个工具调用协议；沙盒/记忆/技能/Hooks/取消/账本/存储全挂在边上 |
| **Prompt Cache 神圣** | 同一 Agent 会话内 system 前缀冻结；压缩只替换中段并保留头尾 |
| **自愈语义** | 工具错误、hook 拒绝、参数校验失败一律作为结构化结果回填，模型自行换路；429/5xx 指数退避；上下文溢出→强制压缩重试 |
| **可取消可恢复** | 协作式取消（三检查点+流中取消）+ Steer 指导通道（不打断 turn）；SQLite 持久化会话/运行，重启按原 ID 续聊；request_id 幂等；中断写操作进核对队列 |
| **多用户与并发** | 调度器+队列+Worker 池；每会话单 Root Run 串行、每用户并发上限、队列有界；会话乐观锁；LLM RPM 限流 |
| **身份与权限** | 用户表启用后按角色限工具（viewer 只读）、会话按归属隔离、越权拒绝并落审计 |
| **任务账本** | 主代理/子代理/压缩消耗入同一任务 token 预算；耗尽 grace 收尾；耗时分解回答"慢在哪一步" |
| **实例级隔离** | 每个 Agent 冻结独立的 ToolRuntime / HookManager 注册表快照，线程/子代理/多 session 不串绑 |
| **安全裁决链** | hardline 14 类模式（yolo 也不放行，先去混淆）→ 未知工具 fail-closed → 只读放行 → ask/auto/yolo → 角色策略；路径型工具强制 realpath 围栏 |
| **维修角色与工具集** | 8 个维修工具：查工单/列工单/检索手册/追问建议/记实测/结单回流/导入报告/生成交付报告 |
| **结构化工单** | 车辆档案与工单分离；状态机 open→in_progress→pending_review→resolved→closed；结单需证实原因+复测，确认后回流案例库 |
| **手册适配与引用** | 按车系/年款/动力筛选再检索；引用带版本/章节/页码；同车系不同年款不混版 |
| **长期记忆** | MEMORY.md 会话开始冻结快照注入、`save_lesson` 追加写、下个会话生效、注入前逐行 promptware 安检 |
| **三种表面** | CLI 交互（--role repair/general）/ Web（HTTP + SSE 实时日志 + 取消 + 续聊 + 幂等）/ ACP（stdio JSON-RPC 多 session） |
| **可回放账本** | 消息与压缩快照逐行写 JSONL；`--resume` 按事件顺序恢复压缩后的真实上下文 |

---

## 专有模块一 · Session & Concurrency Infrastructure（让 Agent 稳定运行）

已部署的分布式入口使用 FastAPI、Redis、Celery 和 PostgreSQL。下表为每档三轮同时在线突发试验。模型调用使用固定负载，端到端包含真实 HTTPS 和 SSE。后面的 SQLite 与进程内调度说明适用于原单机模式。[部署与恢复](production/README.md) · [测试方法、故障注入与原始数据](loadtest/evidence_session_pg/REPORT.md)

| 同时在线 | 完成任务 | 受理 P95 / P99（秒） | 排队 P95 / P99（秒） | 执行 P95 / P99（秒） | 端到端 P95 / P99（秒） | 吞吐（单/秒） | 错误率 |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | 300 | 0.401 / 0.425 | 2.509 / 2.633 | 0.275 / 0.288 | 3.192 / 3.374 | 29.98 | 0% |
| 200 | 600 | 0.785 / 0.824 | 4.934 / 5.164 | 0.275 / 0.291 | 5.953 / 6.152 | 31.97 | 0% |
| 500 | 1500 | 2.567 / 2.698 | 11.690 / 12.159 | 0.276 / 0.294 | 14.343 / 15.113 | 32.89 | 0% |

> **多用户 · 多会话 · 并发 · 调度 · 持久化** —— 把单用户本地 Agent 变成多用户服务端系统所必需的一整套基础设施。本模块是全部并发语义的唯一权威入口；架构图与机制深剖见[下文专章](#多用户会话与并发session--concurrency)，本节给出设计总览与**全部测试证据**。

### 设计：五层能力，每层回答一个问题

| 层 | 问题 | 机制 | 代码 |
|---|---|---|---|
| 多用户隔离 | 100 个用户同时用，互不可见、互不挤垮 | 用户表（角色/令牌）+ 会话按归属校验（越权 403 + 审计）+ 每用户活跃 Run 上限（429） | `identity.py` `store.py` |
| 多会话隔离 | 同一技师同时跟多张工单 | 四级对象严格分离（user / session / run / Agent 实例），transcript、workdir、记忆各持一份，不共用 ID 与运行状态 | `store.py` `session.py` |
| 并发调度 | 忙时不全拒、不同用户不互相挤占 | 调度器 + FIFO 有界队列 + Worker 池；**每会话同一时刻仅 1 个活跃 Root Run**（结构性串行，409 per_session）；四层限流：全局 Worker/队列容量、用户、会话、LLM RPM 滑窗 | `concurrency.py` |
| 运行中控制 | 任务跑起来之后还能不能管 | 协作式取消（三检查点 + 流中取消）+ Steer 指导通道（不打断 turn）+ Deadline；queued/started/steered/rejected/finished 五事件入事件账本，断线可回放 | `runstate.py` `web.py` |
| 持久化 | 重启 / 重复提交 / 并发写不丢不乱 | SQLite 会话（`version` 乐观锁）/运行/事件/写核对四表；`request_id` 幂等（重放返回原 run 零重复执行）；JSONL transcript 按事件重放恢复原 ID 续聊 | `store.py` `session.py` |

**结构性不变量**：同会话写入串行由队列保证（无需抢锁）；会话状态更新走乐观锁（`StaleVersionError` 防 Lost Update）；写副作用 = 幂等 + 核对队列（崩溃后保持 open 待人工核对）；并发名额只在真实终态释放。同会话并发请求三种语义：Queue/Reject（默认 409）、Steer（运行中指导）、Interrupt（取消后重提）。

### 测试结果（全部现场实测，证据存仓）

| 验证 | 结果 | 证据 |
|---|---|---|
| 回归测试 | 本仓 **121/121** + 姊妹仓 MiniAgent **116/116** 全绿（含调度/限流/steer/乐观锁/幂等原子判定/事件账本专项，`python -m unittest discover -s tests -q`） | `tests/` |
| 审计驱动修复 F1–F8 | 并发双提交竞态（时间戳准入）/ 取消态被覆盖 / 归档会话拒续聊 / 限流器加锁 / SQLite WAL / 重启轮次连续 / 幂等原子判定 / 事件 TTL——每项配独立回归测试 | 提交 `0def42d` |
| 云端 100 用户压测（腾讯云部署 + wen02/03 双机加压） | 终态 done 68 / cancelled 7 / queue_full 25；成功吞吐 **5.75 task/s** @ 8 workers；提交 p50 461ms / p95 1.39s；排队 p95 9.32s；端到端 p95 11.53s | `loadtest/evidence_20261209/` |
| 压测语义逐项核验 | 幂等重放 **12/12** 同 run 零重复执行；取消 **7/7** 收敛 cancelled；steer 投递 26 / 模型确认 23（差 3 = 已取消，符合语义）；**114 个请求逐项对账通过** | `loadtest/verify_evidence.py` |
| 本地 100 用户复测 | 90 主任务成功 / 10 取消 / 20 二发成功；**120 个请求全部对账** | `loadtest/evidence_rl_preflight/` |
| 同会话并发（真实服务实测） | 同会话四请求并发提交：**1 个受理 + 3 个 409**；活跃会话拒绝冲突请求 | `loadtest/multiturn.py` |
| 同会话五轮连续受理 | 依次完成→取消→完成→取消→完成，覆盖**运行中取消、排队中取消、原 request_id 重放（零重复执行）、新 request_id 续办**；数据库核验五次执行区间零重叠 | `rl/multiturn.json` |
| 核验器反例加固 | 三处可能「误报通过」已封死并各配反例测试：预定幂等重放缺失即判败 / run.finished 事件载荷终态与运行表不一致即判败 / 客户端与服务端拒绝原因不一致即判败 | `tests/test_loadtest_evidence.py` |

> 边界：`store/concurrency` 面向单进程多线程；多实例分布式锁（Redis / fencing token）与跨机队列为阶段 4 演化（见[已知边界](#已知边界有意不修对应演化阶梯)）。云端快照中同会话多次执行的会话数为 0——同会话串行证据来自带会话 ID 的 409 探针与五轮实测，而非压测主体。

---

## 专有模块二 · Learning & Evaluation System（让 Agent 越来越好）

> **数据采集 · 质量评估 · SFT · RL · 持续迭代** —— 从工单流程定义出发，构建「生成数据 → 质量审计 → 奖励设计 → 多算法训练 → 留出评测 → 配对统计」的完整学习评测闭环。全部数字可用仓内脚本一键复验；实验全记录见[下文专章](#完整工单强化学习实验2026-12-09)与[实验 PDF](report/rl_workflows.pdf)。

### 闭环总览

```mermaid
flowchart LR
  D["流程定义<br/>六步 · 每步三选一"] --> G["数据采集<br/>5 万单 × 4 轨迹"] --> A["质量审计<br/>规则 + 反例 + 回执"] --> R["奖励设计<br/>6 分制 + 严重错误封顶"]
  R --> T["训练<br/>9 种 RL/偏好方法 + SFT 对照"] --> E["留出评测<br/>8,552 单"] --> S["配对统计<br/>种子 × 工单组重采样"]
  S -.->|"新方法 / 新种子"| T
  A -.->|"新手册 / 新叙述"| G
```

### 任务定义（六步决策）

每张工单依次作出六个决策：**接车 → 查适配手册 → 补充或核验证据 → 人工复核 → 结单 → 交付**，每步从三个动作中选择。车辆身份不足时暂缓引用手册；读数缺单位或矛盾时补证；安全关键项必须人工复核；只有材料齐备、原因已证实、复测通过并签名的工单才允许结单并交付；仍有未完成事项时交付待办清单。前序决策影响结单与交付时的可见状态。

### 数据采集与质量评估

| 项 | 值 | 核验 |
|---|---|---|
| 合成工单 | **50,000 单**（3 份示例手册 × 6 章节 × 16 种接车叙述 × 工单字段组合） | `rl/audit_workflows.py` |
| 轨迹 | **200,000 条**等长六步轨迹：参考答案、错一步、错三步、Qwen-plus 独立作答各一条 | SHA-256 全量锚定 |
| 划分 | train 33,186 / dev 8,262 / test 8,552；按章节×证据×复核×复测组合分组，**集合间组合组互斥**（144/36/36 族） | 审计脚本 |
| 结单状态（test） | 保持开放 8,334 / 提交复测 188 / 允许结单 30 | 审计脚本 |
| 教师回执 | **828 个** Qwen-plus 批次回执覆盖全部工单；六步全对仅 455 单（0.91%），低分作答保留为训练候选 | `rl/qwen_workflows.py` |
| 反例设计 | 每单内置「错一步」「错三步」答案；**步骤齐全但决策错误**（错引手册 / 绕过必要复核 / 违规结单 / 提前交付）**最高 2/6 分**——评分能识别「步骤齐全但决策错误」 | 评分规则穷举验证 |
| 评分一致性 | 6 个手工标注案例穷举全部 **729 种**六步回答逐条复算；100 单 × 729 = **72,900 种回答 CPU 与 GPU 奖励完全一致** | `rl/workflows.py` |

### 训练与评测（Qwen2.5-7B · RTX 3090）

NF4 量化加载、**冻结主干**，只训练三个结构化动作输出的秩 8 适配器。初轮四算法（DPO/PPO/GRPO/GAPO-HDI-v1）× 3 种子共 12 次；复核轮 **9 种方法 × 5 种子共 45 次训练**（每次 99,558 次样本暴露 / 778 次优化器更新，在线方法每单采样 8 条轨迹）。留出集成绩（%，均值 ± 种子间标准差）：

| 方法 | 六步全对 | 严重错误率 ↓ | 需复测全对（188 单） | 可结单全对（30 单） |
|---|---:|---:|---:|---:|
| Base（冻结基线） | 6.82 ± 0.00 | 67.87 | 0.00 | 0.00 |
| DPO | 55.94 ± 4.13 | 13.37 | 0.00 | 44.00 |
| IPO | 45.21 ± 1.95 | 16.80 | 0.00 | 18.67 |
| PPO | 65.38 ± 16.26 | 3.68 | 0.00 | 51.33 |
| GRPO | 44.23 ± 7.87 | 6.65 | 0.00 | 65.33 |
| GAPO-HDI-v1 | 48.73 ± 10.82 | 5.34 | 0.00 | 60.67 |
| GAPO-risk | 49.19 ± 12.03 | 3.81 | 0.00 | 65.33 |
| LOO-clip | 72.78 ± 9.59 | 1.25 | 0.00 | 65.33 |
| DPO-NLL | 95.21 ± 0.52 | 2.64 | 51.60 | 100.00 |
| **SFT（监督对照）** | **97.75 ± 0.24** | 1.48 | **69.57** | **100.00** |

**核验口径**：按工单编号独立重算开发 + 测试集共 **840,700 条**六步预测（六阶段、归一化奖励、严重错误、结单子集逐项检查）；原三种子的四项整单指标复现差为零；方法间差值按种子 × 工单组合组配对重采样 4,000 次给 95% 区间（探索性比较，未作多重比较校正）。

### 持续迭代

复验命令链（[见下文](#完整工单强化学习实验2026-12-09)）覆盖：全量回归 → 双压测快照核验 → 同会话多轮实测 → 数据审计 → 训练 → PDF 报告重建。新手册 / 新接车叙述经 `rl/workflows.py` + `rl/qwen_workflows.py` 重新生成后自动进入同一审计口径；新算法只需注册进训练入口即可进入同一评测与统计口径。

> 边界：数据为结构化合成工单（3 手册 / 16 叙述），允许结单子集仅 30 张独立工单；成绩衡量流程决策能力，不外推自由文本诊断、真实手册检索与门店表现——泛化结论需补充真实手册与脱敏病例后独立评测。

## 设计宪法

| | 宪法 | 落地 |
|---|---|---|
| 一 | **Prompt Cache 神圣** | 同一 Agent 会话内 system 前缀冻结；压缩只替换中段并保留头尾 |
| 二 | **窄腰核心** | 核心 = 一个循环 + 一个消息列表 + 一个工具调用协议；沙盒/记忆/技能/Hooks/取消/账本/存储全部挂在边上 |
| 三 | **取消是请求，不是强杀** | Python 线程不可安全强杀——取消 = 令牌请求 + 检查点生效；已启动的操作记录结果后收尾 |
| 四 | **猜测不回流** | 未经技师证实的候选原因留在工单；只有"证实原因+复测结果"经确认才结单进案例库 |

## 系统知识图谱

下图是整个项目的**概念知识图谱**：节点是模块/机制，连线是真实的控制流与数据流关系（连线上的文字即二者之间的关系语义）。

```mermaid
graph LR
    subgraph S["表面层 · 三个入口"]
        CLI["cli.py<br/>终端交互 --role"]
        WEB["web.py<br/>HTTP + SSE + 取消/续聊/幂等"]
        ACP["acp.py<br/>stdio JSON-RPC"]
    end

    subgraph H["Harness · 窄腰核心 + 边挂模块"]
        LOOP(("loop.py<br/>Agent 主循环<br/>ask→act→append<br/>取消/预算检查点"))
        CTX["context.py<br/>preflight 压缩"]
        DRIFT["DriftCalibrator<br/>token 漂移校准"]
        TOOLS["tools.py<br/>ToolRuntime + 结构化执行"]
        RES["results.py<br/>工具结果契约<br/>状态/错误码/可重试"]
        RST["runstate.py<br/>CancelToken 状态机"]
        SBX["sandbox.py<br/>裁决链 + 路径围栏"]
        IDN["identity.py<br/>角色 ToolPolicy + 审计"]
        TEL["telemetry.py<br/>任务预算账本"]
        CONC["concurrency.py<br/>调度器+队列+Worker池<br/>分层限流"]
        STR[("store.py<br/>SQLite 会话/运行/写核对")]
        HOOK["hooks.py<br/>5 事件 + 进程外 hook"]
        MEM[("memory.py<br/>MEMORY.md")]
        SKILL["skills.py<br/>SKILL.md 索引"]
        SUB["subagent.py<br/>delegate_task"]
        SESS[("session.py<br/>JSONL 账本")]
    end

    subgraph B["维修业务层 · CarAgent 特有"]
        REP["repair.py<br/>角色提示 + 8 维修工具<br/>完备性/安全关键词"]
        WO[("workorder.py<br/>车辆/工单/案例库")]
        MAN["manuals.py<br/>手册适配检索"]
        RIP["reportimport.py<br/>诊断报告导入"]
        DLV["deliverables.py<br/>技师版/车主版报告"]
    end

    subgraph M["模型层"]
        LLM["llm.py<br/>OpenAI 兼容客户端"]
        QWEN["qwen3.7-max<br/>30 万上下文"]
    end

    USER(("用户任务")) -->|"入口护栏·超20万字符拒"| LOOP
    CLI --> LOOP
    WEB -->|"提交任务"| CONC
    CONC -->|"准入:每会话串行/每用户上限"| WEB
    CONC -->|"Worker 执行"| LOOP
    WEB -->|"用户/幂等/续聊"| STR
    STR -->|"transcript 重建 Agent"| LOOP
    WEB -->|"取消令牌"| RST
    RST -->|"检查点生效"| LOOP
    ACP -->|"多 session 分发"| LOOP

    LOOP -->|"每步 preflight"| CTX
    CTX -->|"85%触发·压缩用量入账"| TEL
    DRIFT -->|"校准估算"| CTX
    LOOP -->|"messages + 工具 schema"| LLM
    LLM --> QWEN
    LLM -->|"usage 锚点/账本"| TEL
    LLM -->|"tool_calls"| TOOLS
    TOOLS -->|"结构化结果"| RES
    TOOLS -->|"校验通过"| SBX
    SBX -->|"hardline→fail-closed→权限"| IDN
    IDN -->|"角色放行/拒绝+审计"| HOOK
    HOOK -->|"before_tool 放行"| TOOLS
    LOOP -->|"save_lesson"| MEM
    MEM -->|"冻结快照注入"| LOOP
    SKILL -->|"索引一行常驻"| LOOP
    TOOLS -->|"delegate_task"| SUB
    SUB -->|"用量回卷"| TEL
    LOOP -->|"逐行追加"| SESS
    SESS -->|"resume 重放"| LOOP

    REP -->|"注册维修工具"| TOOLS
    REP -->|"读工单/记实测/结单"| WO
    REP -->|"适配检索+引用"| MAN
    REP -->|"报告导入"| RIP
    RIP -->|"故障码+数据流→工单"| WO
    REP -->|"交付报告"| DLV
    DLV -->|"读工单证据链"| WO

    classDef surface fill:#E1F5FE,stroke:#0277BD,color:#01579B
    classDef core fill:#FFF3E0,stroke:#EF6C00,color:#BF360C
    classDef gov fill:#E8F5E9,stroke:#2E7D32,color:#1B5E20
    classDef store fill:#FCE4EC,stroke:#AD1457,color:#880E4F
    classDef biz fill:#FFFDE7,stroke:#F9A825,color:#F57F17
    classDef model fill:#F3E5F5,stroke:#7B1FA2,color:#4A148C
    class CLI,WEB,ACP surface
    class LOOP core
    class CTX,DRIFT,TOOLS,RES,RST,SBX,IDN,TEL,CONC,HOOK,SUB gov
    class MEM,SESS,STR store
    class REP,WO,MAN,RIP,DLV biz
    class LLM,QWEN model
```

**如何读这张图**：从「用户任务」出发，任何入口都汇入 `loop.py` 这个窄腰核心；每次循环先过取消/预算检查点，再经 `context.py` preflight，再把消息列表发给模型；模型要么回文本（不调工具→循环结束），要么回 `tool_calls` 进入"校验→裁决→角色策略→hook→取消检查→执行"链，产出 `results.py` 结构化结果；任何一环说"不"都回填错误文本让模型自行换路 —— **这是 CarAgent 最核心的自愈语义**。下半部分是维修业务层：`repair.py` 把工单/手册/报告/交付四个数据模块挂进工具注册表。

## 三层架构

```mermaid
graph TB
    subgraph L1["表面层 · Surface"]
        direction LR
        CLI["cli.py<br/>交互 / 一次性 / --resume / --role"]
        WEB["web.py<br/>查询表单 + SSE 日志流<br/>取消/续聊/幂等/用户/审计"]
        ACP["acp.py<br/>stdio JSON-RPC 宿主"]
    end

    subgraph L2["Harness 层 · 窄腰核心 + 边挂模块 + 维修业务"]
        direction LR
        LOOP(("loop.py<br/>while 预算内<br/>ask→act→append"))
        CTX["context.py<br/>preflight 压缩"]
        TOOLS["tools.py<br/>11+8 工具 + 结构化结果"]
        SBX["sandbox.py + identity.py<br/>hardline→三分级→角色策略"]
        HOOK["hooks.py<br/>5 事件 + 进程外 hook"]
        MEM["memory.py<br/>冻结快照 + 注入安检"]
        SKILL["skills.py<br/>索引常驻 + 正文按需"]
        SUB["subagent.py<br/>delegate_task 隔离派生"]
        SESS["session.py + store.py<br/>JSONL 账本 + SQLite 状态"]
        AUX["runstate/results/telemetry/concurrency<br/>取消·steer/结果契约/任务账本/调度限流"]
        BIZ["repair/workorder/manuals<br/>reportimport/deliverables<br/>维修角色与业务数据"]
    end

    subgraph L3["模型层 · Model"]
        LLM["llm.py<br/>429/5xx 退避重试 ≤5<br/>SSE 流式 + 流中取消"]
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
    LOOP --> AUX
    TOOLS --> BIZ
    TOOLS --> SBX
    LOOP --> LLM
    LLM --> QWEN

    classDef l1 fill:#E1F5FE,stroke:#0277BD,color:#01579B
    classDef l2 fill:#FFF3E0,stroke:#EF6C00,color:#BF360C
    classDef l2b fill:#FFFDE7,stroke:#F9A825,color:#F57F17
    classDef l3 fill:#F3E5F5,stroke:#7B1FA2,color:#4A148C
    class CLI,WEB,ACP l1
    class LOOP,CTX,TOOLS,SBX,HOOK,MEM,SKILL,SUB,SESS,AUX l2
    class BIZ l2b
    class LLM,QWEN l3
```

文字版对照：

```
表面层   cli.py(终端交互/--role repair) · web.py(HTTP + SSE + 取消/续聊/幂等/用户) · acp.py(stdio JSON-RPC 宿主)
─────────────────────────────────────────────────────────────────
Harness  loop.py(窄腰核心 Agent:while ask→act→append + 取消/预算检查点)
          ├─ context.py   每步 preflight 压缩(85% 阈值/头尾保留/免疫包裹/压缩用量入账)
          ├─ tools.py     Agent 实例级 ToolRuntime + 11 通用工具 + 结构化结果契约
          ├─ results.py   统一工具结果(状态/错误码/可重试/产物引用,str 子类全兼容)
          ├─ runstate.py  运行状态机 + CancelToken(协作式取消) + Deadline
          ├─ sandbox.py   注册表同源工具集→hardline→三分级→路径工具围栏
          ├─ identity.py  用户/角色→ToolPolicy(默认只读+写白名单) + 审计账本
          ├─ telemetry.py 任务级预算账本(主/子代理/压缩同预算) + 耗时分解
          ├─ store.py     SQLite 会话/运行持久化 + request_id 幂等 + 写操作核对队列
          ├─ hooks.py     Agent 实例级 HookManager + 进程外 hook(30s 强杀)+ stop 闩锁
          ├─ memory.py    MEMORY.md 冻结快照 + provenance 追加 + 注入安检
          ├─ skills.py    SKILL.md 索引常驻一行 + 正文按需注入
          ├─ subagent.py  delegate_task 隔离派生(独立上下文/预算/transcript)
          └─ session.py   JSONL transcript + 压缩快照重放(坏行容错)
─────────────────────────────────────────────────────────────────
维修业务  repair.py(角色提示 + 8 工具 + 完备性/安全判定) · workorder.py(车辆/工单/案例)
          manuals.py(适配检索+引用) · reportimport.py(CSV/JSON 报告导入) · deliverables.py(两版交付报告)
─────────────────────────────────────────────────────────────────
模型层   llm.py → qwen3.7-max(OpenAI 兼容,429/5xx 指数退避重试,SSE 流式)
```

## 模块依赖图

按源码真实 `import` 关系绘制（含函数内**延迟导入**以打破加载环，以虚线标注）：

```mermaid
graph TD
    MAIN["__main__.py"] --> CLI["cli.py"]
    CLI --> LOOP["loop.py"]
    CLI --> REP["repair.py<br/>--role repair 时注入角色提示"]
    WEB["web.py"] --> LOOP
    WEB --> STR["store.py"]
    WEB --> IDN["identity.py"]
    WEB --> REP
    ACP["acp.py"] -.->|"函数内延迟创建 Agent"| LOOP

    LOOP --> CTX["context.py"]
    LOOP --> HOOK["hooks.py"]
    LOOP --> SESS["session.py"]
    LOOP --> TOOLS["tools.py"]
    LOOP --> LLM["llm.py"]
    LOOP --> MEM["memory.py"]
    LOOP --> SBX["sandbox.py"]
    LOOP --> SKILL["skills.py"]
    LOOP --> RST["runstate.py"]
    LOOP --> RES["results.py"]
    LOOP --> TEL["telemetry.py"]

    TOOLS -->|"guard_path + sanitized_env"| SBX
    TOOLS -.->|"delegate_task 处理器内"| SUB
    SBX -.->|"未注入名单时兜底读 REGISTRY"| TOOLS
    SUB -.->|"AGENT_FACTORY 延迟导入"| LOOP
    REP -->|"@tool 注册 + 工具内"| TOOLS
    REP --> WO["workorder.py"]
    REP --> MAN["manuals.py"]
    REP -.->|"报告导入/交付报告"| RIP["reportimport.py / deliverables.py"]
    RIP --> WO
    TEL -.->|"ContextVar 回卷"| SUB

    classDef entry fill:#E1F5FE,stroke:#0277BD,color:#01579B
    classDef core fill:#FFF3E0,stroke:#EF6C00,color:#BF360C
    classDef biz fill:#FFFDE7,stroke:#F9A825,color:#F57F17
    classDef leaf fill:#E8F5E9,stroke:#2E7D32,color:#1B5E20
    class MAIN,CLI,WEB,ACP entry
    class LOOP,TOOLS,SUB core
    class REP,WO,MAN,RIP biz
    class CTX,HOOK,SESS,LLM,MEM,SBX,SKILL,RST,RES,TEL,IDN,STR leaf
```

- 入口模块（`__main__` / `cli` / `web` / `acp`）都只依赖 `loop.Agent` 一个构造点；
- `loop.py` 依赖全部边挂模块，但顶层 import 没有任何模块反向依赖它——**顶层依赖图无环**，窄腰可独立替换；
- 延迟导入刻意打破加载环/初始化顺序：`tools→subagent`、`subagent→loop`、`acp→loop`、`sandbox→tools`、`repair→reportimport/deliverables`；
- `context` / `hooks` / `session` / `llm` / `memory` / `skills` / `runstate` / `results` / `identity` / `telemetry` / `store` 是零内部依赖的叶子模块，可单独测试。

## 核心工作流

```mermaid
flowchart TD
    TASK["用户任务 task"] --> GUARD["入口护栏:超 20 万字符直接拒<br/>零 LLM 消耗"]
    GUARD --> LOOP

    subgraph LOOP["loop.py 窄腰核心 · while 预算内"]
        CK1{"取消令牌已请求?<br/>H01 检查点"}
        CK1 -- "是" --> CX["记录 run_cancelled<br/>未启动步骤不再执行<br/>已启动操作记录结果"]
        CK1 -- "否" --> BUD{"任务 token 预算耗尽?<br/>H05 硬墙"}
        BUD -- "是" --> GRACE["grace 收尾:给出已有结果"]
        BUD -- "否" --> PRE["context.py preflight<br/>估 token>85% → 头尾保留压缩<br/>压缩用量入任务账本"]
        PRE --> LLM["llm.py → qwen3.7-max<br/>429/5xx 退避重试≤5 · SSE 流式可取消"]
        LLM --> DEC{"有 tool_calls?"}
        DEC -- "否" --> DONE["终止:最终回答(四段式)"]
        DEC -- "是" --> VALIDATE{"tools.py 注册表/参数合法?"}
        VALIDATE -- "否" --> FILL
        VALIDATE -- "是" --> JUDGE{"sandbox.py + identity.py<br/>hardline→fail-closed→只读→模式→角色"}
        JUDGE -- "否" --> FILL
        JUDGE -- "是" --> HOOK["hooks.py before_tool<br/>进程外 30s 强杀 · veto 即阻断"]
        HOOK -- "放行" --> CK2{"取消令牌?<br/>工具启动前"}
        CK2 -- "是" --> FILL["[cancelled] 占位回填"]
        CK2 -- "否" --> EXEC["tools.py 执行<br/>维修工具读写工单/检索手册<br/>>50K 落盘只回 2K preview"]
        EXEC --> RES["results.py 结构化结果<br/>写操作登记核对队列"]
        HOOK -- "拒绝" --> FILL
        RES --> APPEND["append 只追加,缓存安全"]
        FILL --> APPEND
        APPEND --> SESS["session.py JSONL + store.py"]
        SESS --> CK1
    end

    CX -.-> DONE
    GRACE --> DONE
    LLM -.->|"派生"| SUB["subagent.py delegate_task<br/>独立 messages/预算 30 步<br/>用量回卷同一账本"]
    SUB -.->|"distill 回主线"| APPEND
    SESS -.->|"save_lesson"| MEM["memory.py MEMORY.md<br/>冻结快照 · 注入安检"]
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
    participant X as sandbox + identity
    participant H as hooks.py
    participant J as session.py + store.py

    U->>S: 任务文本
    S->>A: Agent.run(task, cancel)
    A->>A: 入口护栏·超 20 万字符直接拒
    A->>H: session_start 事件
    A->>J: 追加 user 消息

    loop 每一步 · 取消/预算检查点在前
        A->>A: cancel.requested? / ledger.budget_exceeded?
        A->>C: maybe_compact(messages)（压缩用量入账）
        C-->>A: 未触发→原样返回·前缀不动
        C-->>A: 触发→头尾保留+中段摘要+免疫包裹
        A->>L: chat / stream(messages, 工具 schema)
        L-->>A: content 增量 / tool_calls + usage 入账
        A->>J: 追加 assistant 消息

        alt 无 tool_calls
            Note over A: 模型决定终止（四段式回答）
        else 有 tool_calls
            loop 每个 tool_call（启动前查取消）
                A->>T: 注册表查询 + 参数校验
                A->>X: approve · hardline→fail-closed→只读→模式→角色
                A->>H: before_tool
                A->>T: handler 执行·结果治理·结构化 ToolResult
                A->>J: 成功写操作登记核对队列
                A->>H: after_tool · 携带 structured 字段
                A->>J: 追加 tool 结果
            end
        end
    end

    A->>H: stop 事件·一次性闩锁防永续
    A->>H: session_end 事件（cancelled 标记）
    A->>J: usage 账本 + 任务账本落盘 + 会话映射落库
    A-->>U: 最终回答
```

## 工具调用裁决链

一次 `tool_call` 从模型返回到结果回填，要过 6 道闸门；**任何一道说"不"都不执行 handler，结构化错误回填让模型换路**（自愈语义）：

```mermaid
flowchart TD
    TC["模型返回 tool_call"] --> P{"arguments JSON 解析成功?<br/>流式:参数收齐?"}
    P -- "否" --> E1["error 标记回填<br/>不触发 hook/handler"]
    P -- "是" --> V{"注册表存在且<br/>required/类型/额外参数校验通过?"}
    V -- "否" --> E1
    V -- "是" --> HL{"hardline 14 类模式命中?<br/>先去混淆:NFKC+$IFS 折叠+去引号拼接<br/>rm -rf / · mkfs · dd 裸设备 · fork 炸弹 · shutdown…"}
    HL -- "是" --> E2["拒绝 · yolo 也不放行"]
    HL -- "否" --> K{"已知工具?<br/>名单来自 ToolRuntime 同一快照"}
    K -- "否" --> E3["fail-closed 拒绝"]
    K -- "是" --> R{"readonly?"}
    R -- "只读" --> IDN{"角色策略放行?<br/>viewer 只读 · 写需 operator/admin<br/>拒绝落审计"}
    R -- "写操作" --> M{"权限模式 ask/auto/yolo"} --> IDN
    IDN -- "拒绝" --> E6["permission denied + 审计"]
    IDN -- "放行" --> H{"before_tool hook<br/>进程外·30s 强杀"}
    H -- "veto" --> E5["blocked by hook 回填"]
    H -- "放行" --> CK{"取消令牌已请求?<br/>工具启动前检查点"}
    CK -- "是" --> E7["[cancelled] 占位回填"]
    CK -- "否" --> EX["handler 执行"]
    EX --> PEN{"路径型工具?<br/>guard_path realpath 围栏"}
    PEN -- "越出 workdir" --> F
    PEN -- "否/围栏内" --> G{"结果 >50K 字符?"}
    G -- "是" --> D["全量落盘 .miniagent/tool_results/<br/>只回 2K preview + 路径"]
    G -- "否" --> SRT["results.py 结构化 ToolResult<br/>状态/错误码/可重试/产物引用"]
    D --> SRT
    SRT --> WRT{"成功写操作?"}
    WRT -- "是" --> WQ["store.py 核对队列登记<br/>正常完成确认/中断保持 open"]
    WRT -- "否" --> AT
    WQ --> AT["after_tool 携带 structured"]
    E1 --> F["错误文本 append 回填<br/>模型自行换路"]
    E2 --> F
    E3 --> F
    E6 --> F
    E5 --> F
    E7 --> F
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
    SUM --> TEL["摘要调用用量 → telemetry.py<br/>计入同一任务预算（H05）"]
    TEL --> FAIL{"摘要失败?"}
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
    N -->|"用量回卷 ContextVar"| TEL["telemetry.py 同一任务账本"]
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

## 任务生命周期与取消（H01）

```mermaid
stateDiagram-v2
    [*] --> pending: POST /api/run
    pending --> running: 后台线程启动
    running --> cancelling: POST /api/cancel / SSE 停止按钮<br/>或 Deadline 到期
    running --> done: 最终回答
    running --> error: 异常
    cancelling --> cancelled: 在途操作收尾<br/>记录 run_cancelled 事件
    cancelled --> [*]
    done --> [*]
    error --> [*]

    note right of cancelling
        取消检查点三处：
        ① 发起下一步之前
        ② 工具批内每个工具启动之前
        （未启动的补 [cancelled] 占位）
        ③ 流式传输中（立即断流）
        并发名额在真实终态才释放
    end note
```

前端「⏹ 停止」按钮 → `POST /api/cancel/<id>` → 状态转 `cancelling`（SSE 推送 `cancelling` 事件）→ 当前操作收尾后终态 `cancelled`，结果文本标注已执行/未执行边界。

## 会话恢复与幂等（H02）

```mermaid
flowchart LR
    REQ["POST /api/run<br/>text + session_id + request_id"] --> IDEM{"request_id<br/>已存在?"}
    IDEM -- "是" --> DUP["返回既有 run_id<br/>duplicate:true"]
    IDEM -- "否" --> OWN{"会话归属<br/>内存或 store"}
    OWN -- "他人会话" --> D403["403 + 审计"]
    OWN -- "通过" --> SER{"同会话活跃任务?"}
    SER -- "是" --> D409["409 写操作串行"]
    SER -- "否" --> RUN["启动运行·落库"]
    RUN --> WO{"运行中写工具"}
    WO -- "成功写" --> WQ["writes 核对队列 open"]
    RUN -- "正常完成" --> CONF["批量确认 confirmed"]
    RUN -- "崩溃/重启" --> KEEP["保持 open 待核对"]
    KEEP --> RC["POST /api/writes/&lt;id&gt;"]
    RUN --> SS["sessions 表<br/>workdir + 最新 transcript + user"]
    SS -- "服务重启·内存缓存miss" --> RS["store 命中→transcript 重建 Agent<br/>原 ID 续聊·消息连续"]
```


## 多用户会话与并发（Session & Concurrency）

从单用户本地 Agent 发展为多用户服务端系统时，这是两个必须独立设计的基础设施问题。本节回答：harness 里**谁和谁并发、怎么隔离、怎么不冲突**。

### 三类并发，分开处理

| 类型 | 场景 | 本仓的答案 |
|---|---|---|
| 多用户并发 | 100 个用户同时用 | `identity.py` 身份隔离 + 会话按归属校验 + 每用户并发上限 |
| 多会话并发 | 同一用户开多个会话（如同技师同时跟两张工单） | 会话状态独立（transcript/workdir/记忆各自一份）+ 跨会话并行 |
| 多任务并发 | 一个会话同时执行多个任务 | **每会话同一时刻只允许 1 个活跃 Root Run**（排队/拒绝），Sub-Agent 受控并行 |

四级对象严格分离、不共用 ID 也不共用运行状态：

| 层级 | 本仓对象 | 独立持有的状态 |
|---|---|---|
| 用户 user | `identity.User`（角色/令牌） | 权限、审计归属 |
| 会话 session | `store.sessions` 行 + SessionManager | 对话历史（transcript）、workdir（含工单数据）、版本号 |
| 任务运行 run | `runs` 表行 / RunState | 状态机、取消令牌、指导通道、任务账本 |
| Agent 实例 | loop.Agent（含 Sub-Agent） | messages、ToolRuntime/HookManager 快照、预算 |

### 并发管理器（concurrency.py）

```mermaid
flowchart TD
    REQ["POST /api/run<br/>(user, session_id, request_id)"] --> ADM{"准入控制 Admission"}
    ADM -- "同会话已有活跃 Run<br/>(queued 也占位)" --> R409["409 per_session<br/>Root Run 串行"]
    ADM -- "该用户活跃 Run ≥ 上限<br/>MINIAGENT_USER_MAX_RUNS" --> R429["429 per_user"]
    ADM -- "队列已满<br/>MINIAGENT_QUEUE_MAXLEN" --> R503["503 queue_full"]
    ADM -- "通过" --> Q["FIFO 等待队列<br/>(有界，queued 状态，SSE 推 queued 事件)"]
    Q --> W1["Worker 1"]
    Q --> W2["Worker 2<br/>(MINIAGENT_WORKERS)"]
    W1 --> RUN["run.started 事件落库<br/>Agent 执行(取消/预算/steer 检查点)"]
    W2 --> RUN
    RUN --> FIN["run.finished 事件落库<br/>每用户配额释放"]

    STEER["POST /api/steer/&lt;id&gt;"] -. "指导通道：不打断 turn<br/>下一检查点注入 [用户指导]" .-> RUN
    CANCEL["POST /api/cancel/&lt;id&gt;"] -. "取消：在途操作收尾<br/>未启动步骤不执行" .-> RUN
```

**分层限流四层**（数值全走环境变量，按模型配额/机器/SLA 调）：

| 限制维度 | 控制对象 | 环境变量 | 默认 |
|---|---|---|---|
| 全局 | Worker 池大小（同时执行的 Root Run） | `MINIAGENT_WORKERS` | 2 |
| 全局 | 等待队列容量（满即拒绝，不无限排队） | `MINIAGENT_QUEUE_MAXLEN` | 50 |
| 用户 | 单用户活跃 Run 上限（queued 计入） | `MINIAGENT_USER_MAX_RUNS` | 2 |
| 会话 | 活跃 Root Run 数 | 固定 1（结构性串行） | 1 |
| 任务 | 并行 Sub-Agent 上限 | `MINIAGENT_SUBAGENT_CONCURRENCY` | 3 |
| 模型 | LLM RPM 滑窗限流（chat/stream 共用） | `MINIAGENT_RPM_LIMIT` | 0（关） |

**锁的分层**：同会话单写入 = 队列串行（结构性互斥，无需抢锁）；会话状态更新 = `sessions.version` **乐观锁**（`upsert_session(expected_version=…)`，版本不匹配抛 `StaleVersionError` 防 Lost Update）；写操作副作用 = request_id 幂等 + 写核对队列；跨进程/多实例 = 有意留白（单进程多线程边界，见已知边界）。

**同会话并发请求的三种语义**（对齐 OpenAI Agents Session 的区分）：

| 策略 | 行为 | 本仓入口 |
|---|---|---|
| Queue/Reject | 当前任务结束前，新请求排队或拒绝 | 默认：调度器 409 per_session |
| **Steer** | 新消息作为**运行中任务的指导**，不打断 turn | `POST /api/steer/<run_id>` → 下一检查点以 `[用户指导]` 前缀注入消息列表（维修场景：技师中途补充「刚测了油压 320kPa」） |
| Interrupt | 中断当前任务再执行新请求 | `POST /api/cancel/<run_id>` + 重新提交 |

Steer 与 Cancel 互补：「等等，先别拆那个件」应该 steer（模型看得见、turn 继续）；「停下，换张工单」才 interrupt。验收：`tests/test_all.py::TestSteerChannel / TestTaskScheduler / TestStoreV2 / TestRateLimiter` + `tests/test_e2e.py::TestE2EMultiUserConcurrency`（双用户双会话屏障并行证明 + 同会话二次提交 per_session 拒绝 + 跨用户会话解析隔离）。

### 100 用户真实并发压测（腾讯云部署 + 双机加压）

部署：caragent 部署于腾讯云（4 vCPU/7GB，nginx 443 Host 路由反代，安全组零新增端口）；
wen02+wen03 各 50 并发模拟 100 用户突发在线（`MINIAGENT_LOADTEST=1` 确定性 LLM，
~600ms/步模拟模型延迟，不触网不耗 token）。完整证据与复验脚本：`loadtest/evidence_20261209/`。

| 指标 | 值 | 指标 | 值 |
|---|---|---|---|
| 终态（主任务） | done 68 / cancelled 7 / queue_full 25 | 完成吞吐 | 5.75 task/s @ 8 workers |
| 提交延迟 | p50 461ms · p95 1.39s · p99 1.48s | 排队等待(事件口径 n=85) | p50 5.27s · p95 9.32s · p99 9.55s |
| 端到端延迟(n=75) | p50 6.54s · p95 11.53s · p99 11.85s | steer 投递 26 | 模型确认看到 23（差 3=已取消，符合语义） |
| 幂等重放 | 12/12 duplicate 同 run，0 重复执行 | 取消 | 7/7 收敛 cancelled |
| per_session 409 | 活跃窗口探针 PASS | 不变量核验 | 114 个请求逐项对账通过；主体中多次执行的会话数为 0 |

审计驱动修复（压测前置）：F1 并发双提交竞态（时间戳准入·早创建者胜）/ F2 取消态被覆盖 /
F3 归档会话拒续聊 / F4 限流器加锁 / F5 WAL / F6 重启轮次连续 / F7 幂等原子判定 / F8 事件 TTL——每项配回归测试。

### 事件账本（Event Store）

关键生命周期事件（`run.queued / run.started / run.steered / run.rejected / run.finished`）随 run 落入 `events` 表——不依赖 SSE 实时连接，断线后 `GET /api/run/<id>/events` 可回放；实时通道是 SSE 事件流（llm/tool/queued/steered/cancelling/end）。

## 维修业务：工单生命周期

```mermaid
stateDiagram-v2
    [*] --> open: 建单（必填客户原话）<br/>车辆/年款可后补（追问第一优先项）
    open --> in_progress: 首条实测记录 / 报告导入
    open --> closed: 客户撤单
    in_progress --> pending_review: 安全关键词命中<br/>（制动/气囊/转向/高压/冒烟…）<br/>或资料冲突需人工裁决
    in_progress --> resolved: 证实原因 + 维修动作
    in_progress --> closed: 放弃维修
    pending_review --> in_progress: 复核后继续排查
    pending_review --> resolved: 持证技师确认
    pending_review --> closed: 复核后关闭
    resolved --> closed: 复测通过·结单
    closed --> [*]

    note right of closed
        结单回流（C06）：案例库 cases.jsonl
        仅记录 证实原因 + 维修动作 + 复测结果 + 确认技师；
        候选诊断留在工单，猜测不回流
    end note
```

工单字段覆盖验收口径「另一位技师接班后能直接看出查过什么、还缺什么」：车辆（车型/年款/动力/里程/档案 ID）、接车（客户原话/故障条件/故障码）、过程（逐条实测：项目/数值/单位/结论/操作人/时间、候选原因）、收尾（证实原因/维修动作/复测/复发/复核原因）；`query_workorder` 返回值自动附带 `missing_fields`（完备性缺口）与 `review_flag`（安全关键词命中）。

## 维修业务：诊断追问工作流

```mermaid
flowchart TD
    WO["工单（含客户原话/故障码/实测/候选）"] --> CPL{"repair.check_completeness<br/>五项完备性"}
    CPL -- "车型/年款缺" --> Q1["追问：车型与年款<br/>（决定手册适配版本，第一优先）"]
    CPL -- "故障码/现象缺" --> Q2["追问：读码或稳定复现描述"]
    CPL -- "实测值缺" --> Q3["追问：针对最可能候选测一项关键数值"]
    CPL -- "故障条件缺" --> Q4["追问：冷车/热车/车速/工况"]
    CPL -- "候选原因缺" --> Q5["按手册流程列候选"]
    CPL -- "完备" --> SAFE{"needs_review<br/>安全关键词扫描"}
    Q1 & Q2 & Q3 & Q4 & Q5 --> ANS["回答四段式：已知事实/待确认/建议检查/依据"]
    SAFE -- "命中（制动/气囊/高压…）" --> REV["建议转 pending_review<br/>持证技师复核后执行"]
    SAFE -- "无" --> SEARCH["search_manuals（车型/年款/动力适配）"]
    SEARCH --> CIT["引用 v版本 §章节 (p.页码)<br/>同年款不同版本不混用"]
    CIT --> ANS
    REV --> ANS

    ATT["诊断仪报告 CSV/JSON"] --> IMP["import_diag_report<br/>附件保留 + 故障码合并 + 数据流入实测"]
    IMP --> WO
    ANS --> REC["record_test_result（唯一可信测量来源）"]
    REC --> WO
    WO --> CLOSE["close_workorder：证实原因+复测<br/>→ 结单 + 案例回流"]
    CLOSE --> DLV["generate_reports：技师版（证据链）<br/>车主版（已发现/待确认）"]
```

**验收语义**：单凭故障码不会直接给出已确诊、应换件结论——角色提示（信息不足时先 `suggest_next_check`）与确定性完备性检查（`missing_fields` 随每次查单返回）双保险；手册引用必须来自 `search_manuals` 的真实 citation，年款不匹配的版本在适配筛选阶段就被排除（同车系 2021 款与 2024 款的 P0171 流程不同，引用不混版）。

## 模块设计（24 模块）

每模块：职责 → 分级 → 防什么事故。分级含义：**[L0]** 骨架（能跑）· **[L1]** 健壮（失败路径处理）· **[L2]** 生产化（生产事故反推的机制）· **[L3]** 演化（对照 kimi/Hermes 的下一级，按需取不强上）。

| # | 模块 | 行数 | 职责一句话 | 分级 | 防什么事故 | 参照物 |
|---|---|---|---|---|---|---|
| 1 | `loop.py` | 381 | 主循环+取消/预算/steer 检查点+用量账本 | [L2] | 死循环烧钱、崩溃丢进度、不可取消 | kimi 主循环 |
| 2 | `context.py` | 165 | 每步 preflight 压缩（85% 阈值） | [L2] | token 溢出即死；粗暴截断打碎缓存 | kimi 阈值+头尾保留 |
| 3 | `tools.py` | 401 | 实例级 runtime+11 通用工具+结构化执行 | [L2] | 会话串绑、schema 漂移、超长结果灌窗 | kimi 截断+落盘 |
| 4 | `results.py` | 150 | 统一工具结果契约（状态/错误码/可重试/产物） | [L2] | 界面靠字符串前缀猜结果 | OpenAI tool result |
| 5 | `runstate.py` | 107 | 运行状态机+CancelToken+Deadline+Steer 通道 | [L2] | 超时后后台失控；运行中无法接收指导 | dsh 取消一等公民 |
| 6 | `identity.py` | 149 | 用户/角色→ToolPolicy+审计账本 | [L2] | 共享部署越权用写工具/读他人会话 | Hermes 权限链 |
| 7 | `telemetry.py` | 118 | 任务级预算账本+耗时分解 | [L2] | 一单花多少/慢在哪说不清 | kimi budget ledger |
| 8 | `store.py` | 352 | SQLite 会话(乐观锁)/运行/事件/写核对+SessionManager | [L2] | 重启丢会话；重复提交；并发写 Lost Update | dsh "logged" 不变量 |
| 9 | `sandbox.py` | 120 | 注册表同源名单+hardline+权限+路径围栏 | [L3] | 未知工具、危险命令、路径越界 | Hermes hardline |
| 10 | `memory.py` | 103 | 冻结快照+追加+注入安检 | [L2] | 跨项目串记忆、毒记忆劫持 | kimi AppendLogStore |
| 11 | `skills.py` | 86 | 索引一行常驻，正文按需取 | [L1] | 提示词膨胀撑爆前缀缓存 | kimi 三层披露 |
| 12 | `hooks.py` | 166 | 实例级 5 事件+进程外 hook+闩锁 | [L2] | 会话串 hook、hook 崩溃、stop 死锁 | kimi stopHook 闩锁 |
| 13 | `subagent.py` | 134 | delegate_task 隔离派生+并行只读(限流统一) | [L1] | 探索污染主线；父子压缩分叉 | kimi 扁平子代理 |
| 14 | `session.py` | 130 | JSONL 消息/压缩快照重放+TTL | [L2] | 压缩后 resume 回退；孤儿协议对 400 | kimi append-only |
| 15 | `llm.py` | 238 | OpenAI 兼容+退避重试+SSE 流式/流中取消+RPM 限流 | [L2] | 429/5xx、半截参数被执行、限速雪崩 | kimi 重试语义 |
| 16 | `acp.py` | 104 | stdio JSON-RPC 多 session 分发 | [L1] | 一条 print 毁掉协议流 | ACP 协议 |
| 17 | `cli.py` | 118 | 交互/一次性+resume/cleanup/acp+--role | [L1] | GBK 乱码、无恢复入口 | — |
| 18 | `web.py` | 1221 | HTTP+SSE+取消/steer/续聊/幂等/用户/审计/核对 | [L2] | 请求串目录、超时闸失效、重启丢状态 | — |
| 24 | `concurrency.py` | 156 | 调度器+队列+Worker 池+分层限流+准入控制 | [L2] | 忙时全拒；用户互相挤占；并发写冲突 | Worker Pool/Semaphore |
| 19 | `repair.py` | 282 | 维修角色提示+8 工具+完备性/安全判定 | [L2] | 通用编码人设做维修；凭码确诊 | 领域角色约束 |
| 20 | `workorder.py` | 302 | 车辆/工单/状态机/复核队列/案例库 | [L2] | 会话与案件混淆；猜测回流案例 | 结构化工单 |
| 21 | `manuals.py` | 121 | 车系/年款/动力适配筛选+关键词评分+引用 | [L2] | 错版手册误导维修；无引用不可回原文 | EPC/TSB 检索 |
| 22 | `reportimport.py` | 129 | 诊断仪 CSV/JSON 导入→工单字段+附件保留 | [L1] | 检测数据靠手抄；附件丢失 | 设备导出格式 |
| 23 | `deliverables.py` | 105 | 技师版（证据链）/车主版（已发现/待确认） | [L1] | 交付口径混乱；车主看到内部字段 | 双报告交付 |

### 逐模块详述（维修业务 5 模块）

**19. 维修角色 `repair.py`[C01+C04]** — `REPAIR_PROMPT` 约束回答固定四段（已知事实/待确认/建议检查/依据），手册引用只允许来自检索 citation；8 个工具：`query_workorder`（返回自动附 `missing_fields` 与 `review_flag`）/ `list_workorders` / `search_manuals`（车型年款动力适配）/ `suggest_next_check`（确定性追问：年款缺→第一优先，其次故障码→实测→故障条件→候选）/ `record_test_result`（唯一可信测量来源，写）/ `close_workorder`（证实+复测才结单，写）/ `import_diag_report`（写）/ `generate_reports`。`check_completeness` 五项完备性 + `needs_review` 安全关键词（制动/气囊/转向/高压/冒烟/失控…）→ 建议转 `pending_review`。

**20. 工单 `workorder.py`[C02+C06]** — 车辆档案（`vehicles.json`）与工单（`orders/*.json`）分离，一车多单、一单多会话；状态机迁移守卫（非法迁移抛错）；复核队列 `review_queue()`；结单 `close_with_case()` 要求证实原因+复测结果，确认后写 `cases.jsonl`（案例库可按关键词检索）；全部操作追加审计行；tmp+rename 原子写。

**21. 手册 `manuals.py`[C03]** — 手册 JSON 声明 `series/years/powertrains/version` 与分章节正文；检索两段式：适配筛选（年款不匹配整册排除）→ 章节关键词评分；引用固定格式 `《标题》 v版本 §章节 (p.页码)`；workdir `manuals/` 优先于随仓 `docs/manuals/`（同名去重）。

**22. 报告导入 `reportimport.py`[C05]** — CSV（中英文表头容错映射）与 JSON（含数据流 values）两种导出；原始附件拷贝 `attachments/`（防覆盖加时间戳）；故障码合并去重、数据流逐条入 measurements（by=确认技师）；设备直连是上一级演化。

**23. 交付 `deliverables.py`[C07]** — 技师版保留证据链（逐条实测含操作人/时间、复核原因、待补信息）；车主版只讲已发现/已维修/仍待确认，不露内部字段、不下未证实结论；落盘 `deliverables/<工单>-{technician,owner}.md`。

共用 Harness 模块（1–18）的设计详述与 miniagent 仓一致，见其 README；沙盒/记忆/技能/Hooks/ACP/会话等原模块设计不变。

## 验证证据（本次回归 + 原仓库历史记录）

| 验证 | 结果 |
|---|---|
| 本次离线模块回归（FakeLLM/Mock，覆盖 24 个模块 + 压测证据核验 + RL 工单规则） | **121/121 OK**（含调度/限流/steer/乐观锁/幂等原子判定/核验器反例 23 项） |
| 本次端到端回归（接车→追问→手册→记录→结单→案例；重启续聊；多用户并发） | **3/3 OK**（`tests/test_e2e.py`） |
| 修复的旧失败 | Web 表单测试断言旧入口 `/api/query`（现提交 `/api/run`）——已随本次回归修正 |
| 100 用户真实并发压测（腾讯云 + wen02/03 双机） | 服务端成功吞吐 5.75 task/s；排队 p95 9.32s；幂等/取消/steer/per_session 全通过；114 个请求逐项对账通过；同会话冲突由独立探针覆盖（`loadtest/evidence_20261209/`） |
| 手册年款区分（同车系 2021 vs 2024 不混版；引用带页码） | 通过 |
| 诊断追问（五项完备性/安全关键词→复核/单凭故障码不确诊） | 通过 |
| 报告导入（CSV 3 码 + JSON 3 数据流；附件保留；合并去重） | 通过 |
| 幂等/重启恢复/中断写核对（store 级全链路） | 通过 |
| viewer 写工单被拒并留审计 | 通过 |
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

## 四 way 对照：CarAgent vs kimi-code vs dsh（DeepSeek） vs Hermes

| 模块 | CarAgent | kimi-code | dsh (DeepSeek) | Hermes |
|---|---|---|---|---|
| 主循环 | while 三行语义+预算硬墙+取消检查点 | turn/step 队列+错误处理器插件链 | 全仓唯一具体循环（loop-agent）；取消与静止是一等公民 | 预算驱动 while+refund 记账 |
| 取消/生命周期 | CancelToken 协作式+三检查点+状态机 | — | 取消一等公民 | — |
| 上下文 | 单层估算 85%+头尾保留+压缩入账 | 双层计量（锚点实测+估算）+阻塞式 job | 三层装配线；上下文预算守门人独立成模块 | 四阶段压缩+三重反抖动+压缩锁 |
| 工具 | 字典注册表+结果治理+结构化结果契约+维修工具集 | 三层折叠+双 policy 正交 | 插件即工具；268 子包按 50 功能域组装 | AST 自动发现+足迹 6 级阶梯 |
| 沙盒 | hardline+去混淆+三分级+角色策略（进程内） | 12 节静态权限链（进程内，微秒级） | 进程级文件效果沙盒+E2B 远程执行世界 | 8 层纵深+Smart Approval+网络出口隔离 |
| 记忆 | MEMORY.md 冻结快照+安检；案例库（证实后回流） | 无跨会话记忆（有意） | 无 memory 模块（有意）：日志即记忆 | 双路注入+fork 巩固+漂移检测 |
| 技能 | frontmatter 两层披露 | 双路激活+wire 记账 | 三件套+Provider 契约+双层注册表 | 纯文档契约+紧/松双闭环 curator |
| 子代理 | delegate_task 单点派生+并行只读调查 | 扁平子代理+swarm 限速 | 编排层独立成章：6 provider+Workflow 引擎+Ralph | fork 5 重隔离 |
| 持久化 | JSONL 追加重放+SQLite 状态/幂等/写核对 | wire.jsonl 事件溯源 | SessionEvent 日志，"logged" 不变量 | SQLite 双 FTS5+软删归档 |
| 预算/观测 | 任务级账本（主/子/压缩同预算）+耗时分解 | 预算 ledger | — | 预算驱动+refund |
| 领域层 | 维修角色/结构化工单/手册适配引用/报告导入/双版交付 | —（通用编码） | —（通用） | —（通用） |
| **设计理念** | **最小完备+领域约束，痛了再加** | 确定性优先，用户在场 | 归约主义：拒绝新状态容器 | 纵深防御，无人值守 |

**三点结构性观察**：① 记忆的四种答案是四方分歧最大的地方 — CarAgent 平文件快照+案例库 / kimi 干脆不要 / dsh 用"没有 memory 模块"这个否定本身作答案（日志即记忆）/ Hermes 上双路注入+巩固流水线；② 沙盒的进程边界是第二个分水岭：CarAgent/kimi 在进程内做规则裁决（快但同进程），dsh/Hermes 把执行推到进程级沙盒（慢一档但爆炸半径小一档）；③ 领域层是 CarAgent 的差异化答案：把"角色提示+结构化工单+手册适配"做成数据模块而不是提示词玄学，验收可以离线回归。

**什么时候选谁**：CarAgent 维修/领域问答基座——需要工单、适配资料与人工复核闭环时；通用能力缺口（反抖动、swarm 写合并、写型 MCP、Smart Approval）是有意留白。kimi-code 型有人盯着的编程 CLI，延迟与确定性优先。Hermes 型无人值守多表面平台，安全边界与状态可恢复优先，代价是数倍代码量。

## 安装

```bash
pip install -r requirements.txt   # 唯一依赖 requests
```

Windows 可用一键启动脚本（装依赖 + 启动 Web 界面，支持 `-Mode cli` / `-ApiKey` / `.env.local`）：

```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1            # Web 模式，默认 http://127.0.0.1:19120/
powershell -ExecutionPolicy Bypass -File .\start.ps1 -Mode cli  # 终端交互模式（默认维修角色）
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
| `MINIAGENT_ROLE` | `repair`（维修角色+维修工具）/ `general`（通用编码） | `repair` |
| `MINIAGENT_MAX_CONTEXT` | 上下文窗口 tokens（阈值 85%） | 300000 |
| `MINIAGENT_MAX_STEPS` | 每 turn 步数预算 | 60 |
| `MINIAGENT_SUBAGENT_MAX_STEPS` | 子代理独立步数预算 | 30 |
| `MINIAGENT_MAX_INPUT_CHARS` | 入口最大输入字符（超限拒） | 200000 |
| `MINIAGENT_TASK_TOKEN_BUDGET` | 任务级 token 预算（0=不限；耗尽 grace 收尾） | 0 |
| `MINIAGENT_WORKERS` | Worker 池大小（全局同时执行的 Root Run 数） | 2 |
| `MINIAGENT_USER_MAX_RUNS` | 单用户活跃 Run 上限（queued 计入） | 2 |
| `MINIAGENT_QUEUE_MAXLEN` | 等待队列容量（满即 503 拒绝） | 50 |
| `MINIAGENT_SUBAGENT_CONCURRENCY` | 每任务并行 Sub-Agent 上限 | 3 |
| `MINIAGENT_RPM_LIMIT` | LLM RPM 滑窗限流（0=关） | 0 |
| `MINIAGENT_WEB_PORT` / `_TIMEOUT` / `_CONCURRENCY` / `_ROOT` | Web 表面层参数 | 19120 / 600 / 1 / 临时目录 |
| `MINIAGENT_WEB_USERS` | 用户表 `名:令牌:角色;…`（空=本地单用户） | 空 |
| `MINIAGENT_WEB_RUN_DEADLINE` | 运行截止秒数（超时软取消，0=不限） | 0 |

## 用法

```bash
# 交互模式（默认维修角色；--role general 切回通用编码）
python -m miniagent --workdir /path/to/case

# 一次性任务（维修角色；结束打印任务账本摘要）
python -m miniagent --workdir ./case --permission ask --task "读取接待记录，按已知现象、已做检查、待追问事项整理，并注明来源文件。"

# 恢复会话（重放 transcript 继续）
python -m miniagent --workdir ./proj --resume .miniagent/sessions/<ts>.jsonl

# Docker（API key 运行时 -e 注入，绝不写进镜像）
docker run --rm -v /tmp/ws:/workspace -e MINIAGENT_API_KEY=$KEY miniagent:latest \
  --task "阅读工作目录中的工单，总结已记录的检测结果并标注资料缺口。"

# ACP 宿主（stdout 只走协议帧，日志全在 stderr）
python -m miniagent --acp

# Web 表面层（查询表单 + SSE 实时日志 + 取消 + 续聊 + 幂等 + 用户/审计）
python -m miniagent.web

# 测试（87 个离线模块测试 + 2 个端到端回归，FakeLLM/Mock 不触网）
python tests/test_all.py
python tests/test_e2e.py
```

### Web API 一览

| 端点 | 说明 |
|---|---|
| `POST /api/run` | 启动任务：`{"text", "session_id"?, "request_id"?}` → `{run_id}`（SSE 走 `/api/stream/<id>?u=&t=`） |
| `GET /api/stream/<id>` | SSE 实时事件流（llm/tool/usage/耗时/结构化错误/cancelling/end） |
| `GET /api/run/<id>` | 任务最终状态（结果/用量/cost 分解/会话） |
| `POST /api/cancel/<id>` | 请求取消（协作式：当前操作收尾后生效） |
| `POST /api/steer/<id>` | 指导通道：`{"text"}` 不打断 turn，下一检查点注入 `[用户指导]` |
| `GET /api/run/<id>/events` | 事件账本回放（queued/started/steered/finished） |
| `GET /api/queue` | 调度器快照（Worker 数/排队深度/上限；仅管理员） |
| `GET /api/sessions` | 当前用户会话列表（重启后可续聊） |
| `GET /api/writes` / `POST /api/writes/<id>` | 写操作核对队列查看/处置（confirmed/rolled_back） |
| `GET /api/audit` | 审计尾部（仅本地/管理员） |
| `POST /api/query` | 旧同步接口（保留兼容） |

## 扩展点

| 扩展 | 位置 | 说明 |
|---|---|---|
| 自定义技能 | `skills/<name>/SKILL.md` | frontmatter 写 name/description，正文即操作手册 |
| 进程外 hook | 项目 `hooks.d/` 或 workdir `.miniagent/hooks.d/` 下的 `<event>_*.py`（也支持 `.sh` 与 `*_<event>.*` 命名） | stdin 收 JSON；stdout 打印 `{"decision":"block","reason":...}` 即阻断 |
| 新工具 | `tools.py` | `@tool` 装饰器在 Agent 创建前注册；schema/只读属性自动进入 ToolRuntime 与 sandbox |
| 维修手册库 | `docs/manuals/*.json` 或 workdir `manuals/` | 声明车系/年款/动力/版本+分章节正文；workdir 优先 |
| 角色提示 | `repair.py: REPAIR_PROMPT` | 回答四段式/引用/复核规则集中一处 |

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

注册必须在创建 `Agent` 前完成；Agent 随后冻结 schema/handler/readonly 快照。调用按"解析错误/注册表/参数校验 → sandbox → 角色策略 → before_tool → 取消检查 → handler → after_tool → 结果治理"执行，每条路径产出结构化 `ToolResult`。重复名、非法名和非 object schema 在注册时直接报错；运行中新增工具只对之后创建的 Agent 生效。

## 已知边界（有意不修，对应演化阶梯）

- 非流式模式下在途 LLM 请求不可中断（web 用的 SSE 日志流可观测全程；强中断需进程级沙盒）
- 极小窗口压缩 thrash（第 6 级反抖动三件套，真实长会话逼近 30 万窗口时加）
- `store.py`/`concurrency.py` 面向单进程多线程；多实例分布式锁（Redis/fencing token）与跨机队列是阶段 4 演化；调度为 FIFO 无优先级
- 维修资料由使用方提供并负责版权；随仓手册为演示样例
- 门店 DMS/配件库存/报价对接未做（C07 只交付文件版双报告；等字段与审核稳定后接）
- 设备直连（OBD/CAN 实时流）未做（C05 只做文件导入）
- 无 LLM 兜底裁决 Smart Approval（第 10 级，无人值守部署时加）
- bash 不是 OS 级沙盒；无人值守运行应放进容器/E2B 等进程隔离环境
- 同一 workdir 的父/子代理有意共享项目文件和 `MEMORY.md`；隔离的是上下文与运行时绑定

## 项目结构

```
miniagent/            # 24 个模块：19 个 Harness 模块 + 5 个维修业务模块
├── loop.py           # 窄腰核心：while + 取消/预算检查点（374 行）
├── context.py        # preflight 压缩 + 压缩用量入账（165 行）
├── tools.py          # 实例级 ToolRuntime + 11 通用工具（401 行）
├── results.py        # 工具结果契约：str 子类 + 错误分类（150 行）
├── runstate.py       # 运行状态机 + CancelToken + Steer（107 行）
├── identity.py       # 用户/角色 ToolPolicy + 审计（149 行）
├── telemetry.py      # 任务级预算账本（118 行）
├── concurrency.py    # 调度器+队列+Worker 池+分层限流（156 行）
├── store.py          # SQLite 会话(乐观锁)/运行/事件/写核对（352 行）
├── sandbox.py        # 注册表同源裁决链（120 行）
├── hooks.py          # 实例级 HookManager + 5 事件（166 行）
├── memory.py         # MEMORY.md 冻结快照（103 行）
├── skills.py         # 技能索引（86 行）
├── subagent.py       # delegate_task + 并行只读调查（126 行）
├── session.py        # JSONL transcript + 压缩快照重放（130 行）
├── llm.py            # OpenAI 兼容客户端 + SSE 流式 + RPM 限流（238 行）
├── acp.py            # JSON-RPC 宿主（104 行）
├── cli.py            # 终端表面 + --role（118 行）
├── web.py            # HTTP 表面 + SSE + 取消/steer/续聊/幂等（1221 行）
├── repair.py         # 维修角色提示 + 8 维修工具 + 完备性/安全判定（282 行）
├── workorder.py      # 车辆/工单/状态机/复核队列/案例库（302 行）
├── manuals.py        # 手册适配检索与引用（121 行）
├── reportimport.py   # 诊断报告 CSV/JSON 导入（129 行）
└── deliverables.py   # 技师版/车主版交付报告（105 行）
docs/                 # 完整报告 PDF + 工程问答 PDF
docs/manuals/         # 示例手册库（A200 两个年款版 + B300，年款区分验收用）
docs/samples/         # 诊断仪导出样例（CSV + JSON）
skills/               # 内置技能（commit / py-test）
hooks.d/              # 示例进程外 hook
tests/                # 98 个离线模块测试 + 3 个端到端回归
report/               # 报告源文件（XeLaTeX + HTML）
```

设计与决策详情见 `DESIGN.md`；完整论证见[技术报告 PDF](docs/caragent_report_full.pdf)。素材来源：《Agent 模块化设计教程 v2》· kimi-code v0.34 · hermes-agent 0.18.0。

## 完整工单强化学习实验（2026-12-09）

每张工单依次作出六个决策。车辆身份不足时暂缓引用手册，读数缺单位或矛盾时补证，安全关键项要求人工复核。只有材料齐备、原因已证实、复测通过并签名的工单才允许结单并向指定收件人交付。仍有未完成事项时交付待办清单。

```mermaid
flowchart LR
  I[接车] --> M[查适配手册] --> E[补充或核验证据] --> R[人工复核]
  R --> C{结单条件}
  C -->|满足且已签名| D[结单并交付技师版或车主版]
  C -->|有待办或需复测| H[保持开放并交付待办清单]
```

**数据与奖励。** 50,000 张合成工单组合了 3 份示例手册、6 个章节、16 种接车叙述及工单字段。每单包含参考轨迹、仅错一步、错三步和 Qwen-plus 给出的六步决策，共 200,000 条等长轨迹。模型作答按批次保留服务回执，Qwen-plus 可见目录匹配结果。按章节、证据状态、复核状态和复测状态分组后，训练、开发和测试集分别为 33,186、8,262、8,552 单。不同集合的组合组互斥，单步观察可能重复。[完整数据](rl/workorders_50k.jsonl) · [数据审计](rl/workflow_audit.json)

Qwen-plus 的输入是压缩后的字段和目录匹配位置。828 个批次回执覆盖全部工单，其中 455 张工单的六步决策全对（0.91%）。生成轨迹的覆盖率和决策正确率分别核验，低分作答保留为候选。

满分 6 分。错引手册、绕过必要复核、违规结单或提前交付，最高 2 分。测试穷举六个手工标注案例的全部 729 种六步回答，逐条复算正式集的四种答案，并对 100 张工单的 72,900 种回答交叉核验 CPU 与 GPU 奖励。[规则](rl/workflows.py) · [工单集成测试](tests/test_rl_workflow.py)

**训练。** 在 RTX 3090 上以 NF4 加载 Qwen2.5-7B-Instruct。冻结主干，训练秩 8 的三个动作输出适配器。四种算法均用 17、29、41 三个种子，两次完整遍历训练集，再均衡补采保持开放、提交复测和允许结单三类工单。DPO 使用已评分偏好对，其余三种方法每单采样八条轨迹。前序决策影响结单和交付时的可见状态。环境为 Torch 2.11.0+cu128、Transformers 5.22.2、bitsandbytes 0.50.2。[训练入口](rl/train_workflows.py) · [逐种子指标](rl/comparison.json) · [12 个适配器](rl/adapters)

**留出集成绩。** 数值为百分数，按三个种子报告均值 ± 样本标准差。平均奖励已除以 6，严重错误率越低越好。可结单全对率只统计满足结单条件的测试工单。

| 方法 | 六步全对 | 平均奖励 | 严重错误率 | 可结单全对 |
|---|---:|---:|---:|---:|
| Base | 6.8 ± 0.0 | 48.8 ± 0.0 | 67.9 ± 0.0 | 0.0 ± 0.0 |
| DPO | 54.4 ± 4.6 | 84.4 ± 3.0 | 14.8 ± 3.8 | 53.3 ± 30.0 |
| PPO | 68.9 ± 9.9 | 92.1 ± 1.9 | 3.6 ± 0.9 | 54.4 ± 13.5 |
| GRPO | 40.8 ± 0.1 | 84.3 ± 0.1 | 7.6 ± 0.2 | 70.0 ± 0.0 |
| GAPO-HDI-v1 | 46.6 ± 9.8 | 86.3 ± 3.1 | 5.7 ± 2.7 | 62.2 ± 13.5 |

PPO 的六步全对率最高（68.9%），严重错误率最低（3.6%）。GRPO 在允许结单的 30 单中有 21 单六步全对。四种训练方法的补证正确率均为 100%，冻结基线在这一阶段也达到 100%。

测试集中 8,334 单应保持开放、188 单应提交复测、30 单允许结单。工单来自有限的手册和叙述，模型能读取规则系统提供的前置材料摘要。该实验衡量结构化流程决策，外推到其他手册、自由文本诊断及实际门店均需要独立证据。[实验 PDF](report/rl_workflows.pdf)

**运行时核验。** 同一会话四个请求并发，受理一个，其余三个返回 409。五次受理覆盖运行中与队列中取消、相同请求号重放、新请求号续办。另对历史 100 用户快照和本地 100 用户回环快照分别复核。历史快照中二发请求实际使用了新会话，同会话保护的证据来自带会话 ID 的探针和五轮测试。[五轮记录](rl/multiturn.json) · [历史复核](loadtest/evidence_20261209/REPORT.md) · [本地复测](loadtest/evidence_rl_preflight/README.md)

**复验。** 在仓库根目录运行以下命令。生成新一轮 Qwen 作答需要环境变量 CARAGENT_QWEN_KEY_1 至 CARAGENT_QWEN_KEY_4 各提供一个密钥。训练时用 CARAGENT_BASE_MODEL 指向本地 7B 权重目录，PDF 构建使用 ReportLab，字体可由 CARAGENT_CJK_FONT 指定。

```sh
python -m unittest discover -s tests -q
python loadtest/verify_evidence.py
python loadtest/verify_evidence.py loadtest/evidence_rl_preflight
python loadtest/multiturn.py
python rl/audit_workflows.py
python rl/train_workflows.py
python report/build_workflow_report.py
```

从源数据重新生成时依次执行 `python rl/workflows.py` 和 `python rl/qwen_workflows.py`，随后重新审计、训练和生成报告。早期接车样本质量审计与 7B 引用选择预实验保留在[阶段报告](report/rl_preflight.pdf)和[原始预实验指标](rl/metrics_calibrated.json)中。

## DPO、GAPO 与训练干预的五种子复核

沿用同一份 5 万单数据、冻结的 7B 主干和低秩动作头，保留原先的三个种子，再加入 53、67。八种偏好或强化学习方法和一个纯监督对照各运行五次，共 45 次训练。每次有 99,558 次训练样本暴露和 778 次优化器更新。在线方法每单采八条轨迹，离线方法读取已有轨迹，采样成本不同。五次基线评估共享同一冻结模型。

| 方法 | 六步全对（均值 ± 种子间标准差，%） | 严重错误率（%） | 需复测全对（188 单，%） | 可结单全对（30 单，%） |
|---|---:|---:|---:|---:|
| Base | 6.82 ± 0.00 | 67.87 | 0.00 | 0.00 |
| DPO | 55.94 ± 4.13 | 13.37 | 0.00 | 44.00 |
| GAPO-HDI-v1 | 48.73 ± 10.82 | 5.34 | 0.00 | 60.67 |
| PPO | 65.38 ± 16.26 | 3.68 | 0.00 | 51.33 |
| GRPO | 44.23 ± 7.87 | 6.65 | 0.00 | 65.33 |
| DPO-NLL | 95.21 ± 0.52 | 2.64 | 51.60 | 100.00 |
| IPO | 45.21 ± 1.95 | 16.80 | 0.00 | 18.67 |
| GAPO-risk | 49.19 ± 12.03 | 3.81 | 0.00 | 65.33 |
| LOO-clip | 72.78 ± 9.59 | 1.25 | 0.00 | 65.33 |
| SFT | 97.75 ± 0.24 | 1.48 | 69.57 | 100.00 |

**DPO 与 GAPO。** DPO 的六步全对率比 GAPO-HDI-v1 高 7.21 个百分点，配对 95% 区间为 −2.75 到 +17.06。DPO 的严重错误率也高 8.02 个百分点，区间为 +4.33 到 +12.70。GAPO-risk 训练时在原回报上对严重错误额外扣 0.25，严重错误率再降 1.54 个百分点，区间包含零。

**干预与对照。** DPO-NLL 在 DPO 损失上加 0.25 倍正确轨迹的逐步负对数似然，六步全对率提高 39.27 个百分点。纯监督对照 SFT 只保留这个正确动作损失，比 DPO-NLL 再高 2.54 个百分点。IPO 使用相同偏好对，目标对数优势差取 5。LOO-clip 将 GRPO 的组内标准化替换为留一均值基线，保留逐步裁剪和 KL 约束。其严重错误率为 1.25%，但需复测组的 188 单在五个种子下都没有整单答对。[IPO 原文](https://arxiv.org/abs/2310.12036) · [留一基线来源](https://arxiv.org/abs/2402.14740) · [GAPO 原文](https://arxiv.org/abs/2510.21830)

**核验口径。** 按工单编号复算开发集和测试集共 840,700 条六步预测，检查六个阶段、归一化奖励、严重错误和结单子集。原三个种子的四项整单指标复现差为零。差值区间按种子与工单组合组配对重采样 4,000 次。沿用已查看过的留出集，区间用于探索性比较，未作多重比较校正。数据为结构化合成工单，允许结单子集只有 30 张独立工单。[逐种子成绩及原始预测](rl/interventions) · [统计与配对区间](rl/interventions/audit.json) · [实验报告](report/rl_workflows.pdf)

复验顺序为 `python rl/train_workflows.py --interventions`、`python rl/train_workflows.py --sft-control`、`python rl/audit_interventions.py` 和 `python report/build_workflow_report.py`。损失与梯度测试可用 `python rl/check_objectives.py --device cuda`。
