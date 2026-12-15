# TradeDesk Agent v2 · 项目状态（2026-12-15）

**最高放行级别：G0 本地集成**（仅本地模拟渠道 / 协议替身 / 隔离数据库）。完整放行评估见根目录 `release-report.md`；基线见 `docs/BASELINE.md`。

| 阶段 | 状态 | 交付与证据 |
|---|---|---|
| M0 基线 | 完成 | `docs/BASELINE.md`（45 路由 / 35 表 / 枚举 / 权限缺口 / 演示库快照哈希）；修复宿主代理导致 live 协议桩失败的 `trust_env=False` 缺陷；原 v1 回归保持通过 |
| M1 数据与身份 | 本地完成 | `0002_v2_prod`（15 新表、outbox/jobs 扩展、pgvector、38 表 FORCE RLS、`trade_app` 角色）+ `0003_v2_worker`；OIDC 授权码+PKCE/JWKS/nonce/回渠道登出；服务端会话轮换/CSRF/撤销；生产启动守卫；SQLite→PG 迁移工具（只读快照、幂等、坏行隔离、中断恢复）。P01–P05 通过 |
| M2 纵向链路 | 本地完成 | Graph 协议桩 + 参考适配器（sync_page / prepare_draft / submit / reconcile / classify_event）；加密游标、410 受控重同步、历史归档不触发旧询盘；`QUEUED→SUBMITTING→ACCEPTED→SENT` 状态机（202≠送达、Sent Items 唯一副本核验、UNKNOWN 只对账、退信取消提醒）；白名单与租户停发/恢复。P06–P10、P24 通过 |
| M3 可靠执行 | 本地完成 | DB 任务表权威 + Redis/Celery 通知（`app/worker/celery_app.py`、`tasks.py`）；dispatcher SKIP LOCKED 认领、READY 重发布、租约回收；worker generation 守卫写回；Redis 丢失扫描恢复。P11–P13 通过 |
| M4 智能体增强 | 本地完成（部分） | LangGraph 审批图 + 检查点 + `STALE_APPROVAL`（P14）；伪造证据/越权建议拒绝（P15）；只读 MCP stdio 真实往返 + 白名单/超时/租户令牌（P16）；FTS+pgvector+RRF 混合检索/撤回即时失效/关键词降级（P17）；ERP 只读四态（P18）；按租户预算账本（P19）；评测 76 条 rules/replay 100%。模型路由/影子评估与真实 Langfuse 上报未完成 |
| M5 工作台与可观测 | 本地完成 | Next.js 工作台（OIDC/演示登录、会话/需求/报价/草稿/投递/渠道/预算/证据、SSE+轮询降级、移动 390×844 三标签、409 保留本地文本）；`/metrics`、OTel（内存缓冲/可选 OTLP）、Prometheus 告警、Grafana 4 页；Edge 走查 8 张截图、0 溢出、0 异常；P20/P23 本地级通过 |
| M6 发布预演 | 部分完成 | Helm chart + schema + staging/production values：`helm lint` 与 `helm template` 通过（12 资源）；Compose 仅 `config` 校验；CI 工作流、Make/`scripts/v2_ops.py`、密钥扫描、恢复演练（RTO 1.82s / 单次备份 RPO 17.4s）、压测 smoke、`release-report.md`、租户登记模板。**未执行**：镜像构建/推送、Compose 全栈实跑、K8s 部署、P21/P22 预发布演练、15min@5/s 容量；本地 30s@5/s：入站 P95 225ms 达标，来信→可见下一步 P95 29.2s 未达 15s |

## 下一条命令

```bash
cd E:\Study\12_15\trade-agent
.\.venv\Scripts\python.exe scripts\v2_ops.py test-integration    # 需本地 PG 55432 / Redis 56379
.\.venv\Scripts\python.exe scripts\v2_ops.py test-browser         # 需 apps/web 已构建（docs/DEPLOYMENT.md）
.\.venv\Scripts\python.exe scripts\v2_ops.py release-report
```

## 本地基础设施与运行时开关

- 本地 PG：`docker run -d --name ta2-postgres -e POSTGRES_PASSWORD=postgres -p 127.0.0.1:55432:5432 pgvector/pgvector:pg16`；Redis：`docker run -d --name ta2-redis -p 127.0.0.1:56379:6379 redis:7-alpine`；运行角色登录：`docker exec -i ta2-postgres psql -U postgres -d trade_agent -f - < ops/postgres/roles.sql`。
- 默认安全开关：`DEMO_ROUTES_ENABLED=false`（非 demo/test）、`AUTH_MODE=oidc`、`OUTBOUND_ENABLED=false`、`OUTBOUND_MODE=graph`、`REQUIRE_HUMAN_APPROVAL=true`、`FOLLOWUP_ANCHOR=sent`、`MODEL_MODE=rules|replay`、`MAX_EXTERNAL_COST_USD_PER_DAY=0`、`ALLOW_EXTERNAL_MODEL=false`、`ENABLE_MCP_READONLY=false`、`ENABLE_VECTOR_SEARCH=true`、`LOG_BODY=false`、`TRACE_CONTENT=false`。
- 本地桩客户端统一 `trust_env=False`；页面不接触渠道/模型/ERP 密钥。
