# DuoAgent 生产栈故障注入实测（2026-12-10T14:52:48Z）

WSL Ubuntu-22.04 · PostgreSQL 14 + Redis 6 + FastAPI×2 + 派发器 + Celery Worker(duo-w1, concurrency 4) · MINIAGENT_LOADTEST=1（模拟模型延迟 3s）· MINIAGENT_DUO_RULES=1

**22 项检查全过**：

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

## PG 协作表（终态快照）

- duo_handoffs: 9 行
- duo_verdicts: 9 行
- duo_signoffs: 1 行

破坏性操作：kill -9 全部 prefork 子进程（提案已提交、复核未确认窗口内）→ 任务 interrupted → 新请求号续办只跑复核 → 幂等约束保证同一提案只被签一次。