# CarAgent 分布式会话服务

FastAPI 接受带 X-User、X-Token 的请求。PostgreSQL 保存会话归属、任务状态、消息、最近成功轮次的检查点和可重放事件。Redis 提供每用户限流、短期终态缓存、派发器互斥和 Celery broker。两个 Celery Worker 实例各有四个 prefork 子进程。原来的 SQLite 服务可用于单机开发。

一次提交在同一个数据库事务中创建会话、任务和入队事件。相同用户与请求号返回已有任务，换内容返回 409。活跃任务的部分唯一索引保护同会话并发。派发器只发送任务 ID；派发失败后从数据库重新扫描。领取任务前使用独立 PostgreSQL 连接上的 advisory lock。重复投递遇到运行中的锁或已完成任务会退出。Worker 丢失后，已经开始运行的任务进入 interrupted，保留上一个成功检查点。检查外部副作用后，使用新请求号继续。这里没有对外部工具的 exactly-once 保证。

## 部署

实测系统为 Ubuntu 22.04，数据库使用 PostgreSQL 14，Redis 服务端为 6.0。以仓库根目录为工作目录，安装 postgresql、redis-server、python3-venv，启动数据库与 Redis。默认通过 Unix socket 使用 caragentsvc 的 peer 认证。部署到多台主机时，共用 CARAGENT_DSN、CARAGENT_REDIS、身份配置和持久化工单工作目录；本轮实测为单机多进程。

1. 创建系统用户 caragentsvc，或先执行安装脚本中的 useradd。将用户表写入 /etc/caragent-session.users，格式为 name:token:role，多项用分号连接。文件属主 root，组 caragentsvc，权限 0640。账号使用独立随机令牌。
2. 创建 root 专读的 /etc/caragent-session.env。真实模型模式配置 MINIAGENT_API_KEY、MINIAGENT_MODEL 和 MINIAGENT_BASE_URL。容量试验设置 MINIAGENT_LOADTEST=1 和 MINIAGENT_LOADTEST_LATENCY_MS=100。模拟模式作用于整套 Worker，同一生产队列只运行一种模式。
3. 执行 `sudo bash production/install.sh`。安装器创建独立数据库、虚拟环境和四个 systemd 服务。API 监听 127.0.0.1:19121。默认专用 Redis DB 为 13。通过现有 TLS 反向代理转发到此端口，开启 HTTP/1.1、禁用响应缓冲、允许长连接。测试站点使用每个 Nginx Worker 4096 个连接槽；同时持有客户端与上游 SSE 连接。
4. 检查 `/health` 和 `systemctl status caragent-api caragent-dispatch caragent-worker@1 caragent-worker@2`。用具备权限的账号提交一单，并从 SSE 收到 end；这一步同时检查 API、派发、执行及落库。发布时不要把鉴权查询参数写入代理访问日志。

## 迁移和恢复

先冻结旧入口的写流量并取得 SQLite 一致快照，保留原数据库、WAL、工作目录和备份。可用导出进程读取历史 transcript，再由拥有专用数据库权限的导入进程接收 JSON。两个命令都从仓库根目录执行。

```sh
set -o pipefail
python -m production.migrate /path/to/snapshot.db | sudo -u caragentsvc /opt/caragent-session/venv/bin/python -m production.migrate
```

导入在单一事务中完成并记录迁移标记；重复导入会读取该标记。旧任务缺少 session_id 时按用户与工单目录匹配，无法匹配的历史记录分配独立 ID。历史原始行同时保存于 legacy_snapshot。把各历史会话原工作目录复制到 CARAGENT_WORKDIR/<session_id>，保留工具产物并校验文件。新会话的模型上下文从 PostgreSQL 检查点恢复。

正常关闭入口时先停止接收新单，待队列及运行任务排空，再重启 Worker。若切回旧服务，应保留新数据库；旧 SQLite 进程不会自动获得切换后新增的会话和消息。

## 主要接口

| 请求 | 用途 |
|---|---|
| POST /api/new_session、GET /api/sessions | 创建与列出本人的会话 |
| POST /api/run | 异步提交，立即取得 run_id 和 session_id；带 `workorder_id` 时在根任务下跑 DuoAgent 双角色协作 |
| GET /api/run/{rid}、GET /api/run/{rid}/events?after=序号 | 状态与事件回放 |
| GET /api/stream/{rid} | 任务 SSE，支持 Last-Event-ID |
| GET /api/sessions/{sid}/stream | 从会话事件开头订阅；遇到首个终态结束；容量测试在空会话上预建连接 |
| GET /api/sessions/{sid}/checkpoint | 本人会话的最近已提交消息及轮次 |
| POST /api/cancel/{rid}、POST /api/steer/{rid} | 取消或追加指导 |
| POST /api/query | 同步等待，同样经过持久化队列 |
| GET /api/stats、/api/queue、/api/audit、/api/writes | 管理员统计、事件与写操作核对 |
| POST /api/workorders/{wo}/signoff | 人工签审（operator/admin 且会话所有者或管理员；幂等落 PG；agent 主体数据层拒绝） |
| GET /api/workorders/{wo}/duo | 协作状态查看：当前阶段/谁在等谁/历史裁决与理由/签审（owner 域内） |

## DuoAgent 双 Agent 协作（根任务内的角色子任务）

带 `workorder_id` 的提交在同一个根任务下执行双角色协作（不与单代理模式争抢队列语义之外的新约束——仍是每会话一个活跃任务）：诊断 Agent 提案（`duo_handoffs`，UNIQUE 工单+轮次）→ 复核 Agent 开原证据核验并裁决（`duo_verdicts`，UNIQUE 提案——同一提案不会被签两次）→ 退回则补证复检 → 需签审停在 pending_human，人工经 `/api/workorders/{wo}/signoff` 签审（`duo_signoffs`）后以新请求号续办结单。Worker 崩溃（interrupted）后从 PG 日志推导阶段：**「提案已提交、复核未确认」→ 只补跑复核**；检查点不写（协作权威状态在 duo 表与工单文件）。SSE 事件：`duo_start/duo_phase/duo_role_start/duo_role_end/duo_handoff/duo_verdict/duo_pending_human/duo_signed`——「谁正在处理、为什么被退回」实时可见。WSL 验证栈（`loadtest/duo_stack.sh` + `loadtest/duo_checks.py`）22 项故障注入与恢复实测全过，证据在 `loadtest/evidence_duo/`。
