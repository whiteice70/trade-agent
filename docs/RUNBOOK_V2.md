# v2 运维手册（值班/停发/对账/恢复；基础排障另见 docs/RUNBOOK.md）

## 停发与恢复
- 租户停发：`POST /api/v2/tenants/current/pause-outbound {"reason":"≥4字符"}`（仅 tenant_admin）。释放租户开关、取消 QUEUED 出站与待审草稿；SUBMITTING/ACCEPTED/UNKNOWN 留在途待对账；写审计+事件。
- 恢复：`POST /api/v2/tenants/current/resume-outbound {"reason":"...","confirm":true}`；返回未决数量；**不重发历史积压**。全局停发：`OUTBOUND_ENABLED=false` 并重启/滚动。
- 事故顺序：停发→导出受影响租户在途清单（outbox/delivery_attempts）→核对渠道→修复→白名单重测→有权人恢复。

## 对账/未知投递
- `GET /api/v2/deliveries/{id}`（受理/发出/送达/退信/尝试/时间线）；`POST /api/v2/deliveries/{id}/reconcile {"reason":"..."}` 只查 Sent Items 唯一副本，绝不发送。
- UNKNOWN 15 分钟未查清升级人工；自动对账最多 3 轮后保持 UNKNOWN + `unknown_delivery` 通知；无“未发出”证据不得重发。

## 邮箱重连/游标
- `GET /api/v2/channels/{id}/health`（最后同步、游标代次/auth_state、积压、最近失败；不含游标正文与令牌）。授权失效→密钥管理更新 `GRAPH_MAIL_TOKEN`→`POST /api/v2/channels/{id}/sync`。
- 410 SyncStateNotFound→自动 generation++ 全量重同步并去重；首次历史只归档；同主题他人/转发/自动回复/退信 TRIAGED 人工分流。

## 任务与队列
- Redis 丢失：PG 任务仍在；dispatcher `republish_ready` 重发通知；兜底 `python -m app.v2.cli worker-loop --once`。DELIVER 遇未决尝试只重建 RECONCILE。
- 租约过期：`v2_reclaim_expired` 置回 PENDING，新认领 generation+1；旧 worker 写回被回滚（`STALE_WRITE_BACK_REJECTED`）。>3 次失败转 FAILED，人工重试保持原 job_id/业务幂等键。
- 队列 inbound/agent/knowledge/dispatch/reconcile 独立并发上限；知识索引拥堵不拖慢收信/拒联。

## 数据库/备份/迁移
- 迁移仅独立任务执行（Helm pre-install/pre-upgrade Job）；运行角色 `trade_app` 非超级用户/非 BYPASSRLS；迁移用 `DATABASE_ADMIN_URL`。
- `python -m app doctor` 检查 PG、revision、pgvector、38 表 RLS、运行角色、broker、桩端点（不打印凭证）。
- 恢复演练：`python scripts/v2_restore_drill.py`（逻辑备份→独立库恢复→行数/拒联核对→实测 RTO/RPO，写 `docs/reports/restore_drill.json`）。生产需要托管 PG 连续归档/PITR+备份加密；未证明拒联与发件历史完整前保持停发。
- SQLite 历史迁移只用隔离演练：只读快照+哈希、幂等 id 映射、坏行隔离、任务 QUARANTINED、模拟 SENT 不算真实；维护窗口按任务书 §3.2。

## 监控与告警
- `/metrics`（http/入站/任务/投递/阻断/告警低基数指标）；`ops/observability/alerts.yml`：最老未处理来信>120s 持续5m、预算80%、未决投递>15m、入站落库 P95>500ms；Grafana 4 页（业务漏斗/队列/渠道/模型与成本）。告警路由/确认人未接（未验证）。
- 按 trace 排障：`python -m app trace --trace-id <id>` 或 `GET /api/v2/conversations/{id}/evidence/trace/{trace_id}`；日志无正文/密钥。

## 上线与回滚
- 顺序：G0 本地 → G1 隔离预发布（同镜像/测试邮箱/恢复/滚动）→ G2 只读影子 → G3 受控白名单投递 → G4 单租户人审试点 → G5 分批扩围。
- 回滚：停发→保存版本/日志/在途清单→核对渠道→回滚开关或兼容镜像→校验拒联/数据→白名单重测→分批恢复；回滚容器无法撤回已发邮件。
