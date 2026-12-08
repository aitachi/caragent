# CarAgent 100 用户真实并发压测报告（2026-12-09）

## 1. 部署拓扑

| 组件 | 位置 | 配置 |
|---|---|---|
| 服务端 | 腾讯云 tence01（43.138.254.6，4 vCPU / 7 GB / Ubuntu 22.04） | caragent@71cfbd5（部署时 SHA，当前历史的同一文件树为 0def42d）（含 F1-F8 修复），`python3 -m miniagent.web` @ 127.0.0.1:19120 |
| 入口 | nginx 443（Host: lt.caragent.local 反代 19120，proxy_buffering off） | 安全组仅放行 22/80/443，19120 不对外 |
| 压测机 | wen02（192.168.54.62）50 用户 u001-u050；wen03（192.168.54.77）50 用户 u051-u100 | 纯标准库客户端 `loadtest_client.py`，屏障同步双机同时开跑 |
| 压测模式 | `MINIAGENT_LOADTEST=1`（LoadTestLLM：确定性 2 步任务、~600ms 模拟模型延迟/步、可取消、可断言指导计数；不触网不耗 token） | workers=8，per_user=2，queue_maxlen=64，用户表 u001-u100+admin |

## 2. 场景矩阵（每用户线程混合执行）

| 场景 | 机制 | 触发比例 |
|---|---|---|
| S1 基本任务 | 提交→排队→执行→轮询终态（排队/执行/端到端延迟） | 100% |
| S2 同会话二连击 | per_session 409（Root Run 串行） | 20% |
| S3 指导通道 | 运行中 steer（不打断 turn，模型可见） | 33% |
| S4 取消 | cancel → cancelled 终态 | 10% |
| S5 幂等重放 | 同 request_id → duplicate:true 同 run | 14% |
| P 事后探针 | 带会话 ID 的恢复会话 + 活跃窗口内三连击 → 409 per_session 实证 | 单独执行 PASS |

## 3. 核心指标（100 用户突发，wall 12.6s）

| 指标 | 值 |
|---|---|
| 终态分布（客户端主任务） | done 68 / cancelled 7 / queue_full 503 25 |
| 服务端 runs_by_status | done 78（=68 主任务 + 10 被受理二发）/ cancelled 7 / rejected 29（4 个二发 queue_full + 25 个主任务 queue_full） |
| 提交延迟 | p50 461ms / p95 1389ms / p99 1480ms |
| 排队等待（服务端事件口径，n=85） | p50 5.27s / p95 9.32s / p99 9.55s / max 9.60s |
| 端到端延迟（客户端，n=75） | p50 6.54s / p95 11.53s / p99 11.85s / max 12.45s |
| 完成吞吐 | 78 个成功任务（含 10 个二发） / 13.561 秒 = 5.75 task/s。窗口取服务器首个请求创建到最后一个任务结束 |
| steer 投递 26 / 模型确认看到 23 | 差 3 = 已取消任务（turn 终止，符合语义） |
| 幂等重放 12/12 duplicate:true 且同 run_id | 0 次重复执行 |
| 取消 7/7 全部收敛到 cancelled | 0 例取消后仍执行 |
| per_session 409 | 探针 PASS（B 运行窗口内 C 收 409 reason=per_session；A/B 均 done） |

> 说明：S2「二连击」在压测主体中未触发 409——新会话的首次提交响应 `session_id` 为空（CarAgent 的会话绑定在任务侧完成后回填），客户端二发以「新会话」身份被受理（10 例 200、4 例 503）。带会话 ID 的真实 409 路径由探针 P 单独实证 PASS。这是客户端脚本假设问题，非服务端缺陷；后续版本可让新会话提交响应即时返回 sid。

## 4. 不变量复核与覆盖范围

| # | 不变量 | 结果 |
|---|---|---|
| INV1 | request_id 全局唯一（幂等无重复执行） | PASS |
| INV2 | 执行区间按审计终态绑定会话 | 85 个区间属于 85 个会话。同一会话多次执行的覆盖数为 0；冲突拒绝单见探针 |
| INV3 | 事件时间单调 queued ≤ started ≤ finished | PASS |
| INV4 | run、审计终态和会话所有者一致 | 85/85 |
| INV5 | 逐 request_id 核对用户与终态 | 114/114；done 为 68 个主任务与 10 个二发 |

## 5. 审计修复（本次压测前置的 F1-F8）

| # | 缺陷 | 修复 |
|---|---|---|
| F1 | 并发双提交同会话互相拒绝（竞态） | 时间戳准入规则：早创建者胜 |
| F2 | 排队期取消的任务被 Worker 启动覆盖回 running | mark_running_if_active 条件迁移 |
| F3 | 归档会话仍可续聊 | 409 拒绝 |
| F4 | RPM 限流器无锁（并发超发） | 加锁 + window_s 可配置 |
| F5 | SQLite 未开 WAL | WAL + 部署侧一致快照走 backup |
| F6 | 重启后轮次计数丢失 | turn 从 store 连续 |
| F7 | request_id 幂等预检 TOCTOU | 判定收敛到 create_run 库锁内 |
| F8 | 事件账本无保留期 | 7 天 TTL |

## 6. 运维注记（本次实战沉淀）

1. 安全组只放行 22/80/443 → 服务通过 nginx Host 路由反代（`lt.caragent.local`），未新增对外端口。
2. 部署侧 SQLite 处于 WAL 模式：一致性快照必须走 `sqlite3 backup` 或进程存活时 `/proc/<pid>/fd` 抢救（本次两者都验证过）。
3. 重启服务务必先 `kill` 再 `rm -rf WEB_ROOT`：活进程握着被删文件句柄会写入幽灵库（本次已从 /proc 抢救回 114 runs/310 events/85 sessions 全量数据）。
4. `/api/audit` 对非 local 管理员只回本人记录——admin 账号取全量需读 `WEB_ROOT/audit.jsonl` 原文件。

## 7. 证据清单（本目录）

| 文件 | 内容 |
|---|---|
| wen02/wen03_metrics.json | 双机各自 50 用户的完整逐用户指标 |
| wen02/wen03_ops.log | 逐操作过程日志（159 条关键操作） |
| wen02/wen03_run.log | 客户端运行输出 |
| server_state.db | 服务端库快照（114 runs / 310 events / 85 sessions） |
| server_audit.jsonl | 审计账本原文件（203 行） |
| server_stats.json / server.log | 调度器快照 / 服务端日志 |
| probe_per_session.log | per_session 409 实时探针 PASS 记录 |
| verify_output.txt | 逐项复核及覆盖范围 |

复验：`python loadtest/verify_evidence.py loadtest/evidence_20261209`
