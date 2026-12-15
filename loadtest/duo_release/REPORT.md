# DuoAgent 生产栈故障注入实测（2026-12-15T20:35:03Z）

FastAPI + PostgreSQL + Redis + Celery prefork · 隔离部署
脚本模型延迟参数 400 ms

**31 项检查全过**：

- PASS A1 Worker 丢失后任务转 interrupted（保留协作状态）
- PASS A2 提案已入库、复核未确认（1 提案 0 裁决）
- PASS A3 恢复续办完成
- PASS A4 恢复只跑复核——诊断未重跑
- PASS A5 同一提案不会被签两次（幂等：仍 1 提案 1 裁决）
- PASS A6 工单结单交付（复检通过 → 结单回流）
- PASS A7 SSE 事件可见（duo_verdict 供续办回放）
- PASS B1 双 Agent 协作在安全关键单正常收尾（待人工）
- PASS B2 复核裁决 human（Agent 不能代签）
- PASS B3 工单置 requires_human_review + pending_review
- PASS B4 无人签审前工单保持开放（签名栏空）
- PASS B5 viewer 签审被拒（403）
- PASS B6 协作状态查看需鉴权（401）
- PASS B7 非所有者签审被拒（归属门 403）
- PASS B8 所有人工签审成功并写入签名栏
- PASS B9 签审幂等（同人同轮仍 1 条）
- PASS B10 协作状态视图：阶段/历史/签审齐全
- PASS B11 签审后障碍解除——续办结单成功
- PASS B12 工单 closed 且签审人入档
- PASS B13 同一提案裁决仍只有一次
- PASS C1 同会话并发提交被拒（409 per_session）
- PASS C2 首单照常完成（协作继承会话隔离）
- PASS D1 拒绝只读提交、跨会话运行、跨用户补证及提前签审
- PASS D2 同请求幂等
- PASS D3 运行中取消，不执行复核
- PASS D4 取消后续办，失败复测退回
- PASS D5 补测后重新交接，复核通过
- PASS D6 重放不重复裁决，生成两版报告
- PASS D7 交付物仅所属用户可读，协作会话禁止绕过工单入口
- PASS E1 双进程占满时第三单排队
- PASS E2 取消排队任务，空出进程后仍无提案

## PG 协作表（终态快照）

- duo_handoffs: 7 行
- duo_verdicts: 7 行
- duo_signoffs: 1 行

破坏性操作：仅终止目标任务所属的 prefork 子进程（提案已提交、复核未确认窗口内）→ 任务 interrupted → 新请求号续办只跑复核 → 幂等约束保证同一提案只被签一次。


## 218 单 HTTP 复验

同一组测试 ID，按原车型、年款、故障描述和复测状态建单。测试夹具提供通用动力配置、读数与原因。首轮 64 单未复测、124 单复测未通过，188 单均退回并阻止读取最终报告。模拟补证后，60 张安全单与另 30 张原本通过复测的安全对照单均停在人工签审。测试账号模拟签审后，218 单均完成双版本交付。逐单检查阶段顺序、归属、交接与裁决数、签审数及报告工单号。

独立回放采用 3 个并发客户端、2 个 prefork 进程和脚本模型（10 ms 延迟参数），共 496 次运行，失败 0 次。下表采用 PostgreSQL 服务端时间戳，单位为毫秒，分位数取最近秩。模型决策准确率需另看 GPU 试验。

| 指标 | P50 / P95 / P99 |
|---|---|
| 创建至开始 | 38.8 / 73.6 / 103.2 |
| 创建至完成 | 124.6 / 174.7 / 207.0 |

复验脚本为 `loadtest/duo_cohort.py`。先执行 `python loadtest/duo_cohort.py export input.json`，再在隔离实例内执行 `python loadtest/duo_cohort.py input.json cohort.json`。端口 19122 仅监听本机，使用独立 PostgreSQL 数据库、Redis 库、测试工作目录与测试账号。设置 DUO_ISOLATED=1、MINIAGENT_LOADTEST=1、CARAGENT_RPM=2000 和 CARAGENT_DUO_BASE=http://127.0.0.1:19122。测试会创建合成工单并模拟签审。
