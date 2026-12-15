# TradeDesk Agent — v1 基线审计（M0）

- 生成时间：baseline-20261215-130820；基线代码：`a05caf78a0c32bde73e42b3e85c6bee0610e019b`（分支 `main`，工作区有未提交改动）
- v1 测试基线：`48 passed in 63.29s (0:01:03)`（原始输出 `var/reports/test_report_v1_baseline.txt`）
- 运行时：Python 3.13.14；v1 数据库 SQLite（WAL）；演示库 `var/demo.sqlite3`
- 演示库快照：630784 bytes，sha256 `bcf66cdc7a9d453a…`，共 33 行；**属于虚构演示数据，按任务书 3.1 不迁入生产**
  - 非空表：alembic_version=1, channel_accounts=2, demo_clock=1, knowledge_docs=4, memberships=6, playbooks=1, price_books=2, price_tiers=6, products=2, tenants=2, users=6
  - 空表：jobs, sink_receipts, audit_events, usage, idempotency_keys, kv, worker_heartbeats, notices, model_budgets, budget_reservations, auth_sessions, contacts, runs, conversations, messages, requirements, field_evidence, quotes, confirmations, decisions, drafts, handoffs, approvals, outbox, feedback

## 1. 现有路由（v1 `/api/v1`）

共 45 条（含演示路由与健康检查）：

- `GET /api/docs`
- `GET /api/openapi.json`
- `GET /api/v1/audit`
- `POST /api/v1/confirmations/{conf_id}/decide`
- `GET /api/v1/conversations`
- `GET /api/v1/conversations/{conv_id}`
- `POST /api/v1/conversations/{conv_id}/confirmations`
- `POST /api/v1/conversations/{conv_id}/quote-preview`
- `POST /api/v1/conversations/{conv_id}/quotes`
- `POST /api/v1/conversations/{conv_id}/release`
- `PATCH /api/v1/conversations/{conv_id}/requirements`
- `POST /api/v1/conversations/{conv_id}/takeover`
- `POST /api/v1/decisions/{decision_id}/feedback`
- `POST /api/v1/demo/adapters/stock-mode`
- `GET /api/v1/demo/clock`
- `POST /api/v1/demo/clock/advance`
- `GET /api/v1/demo/identities`
- `POST /api/v1/demo/session`
- `PATCH /api/v1/drafts/{draft_id}`
- `POST /api/v1/drafts/{draft_id}/approve`
- `POST /api/v1/drafts/{draft_id}/dispatch`
- `GET /api/v1/export/conversations.csv`
- `GET /api/v1/handoffs`
- `POST /api/v1/handoffs/{handoff_id}/assign`
- `POST /api/v1/handoffs/{handoff_id}/close`
- `GET /api/v1/health/live`
- `GET /api/v1/health/ready`
- `POST /api/v1/inbound`
- `GET /api/v1/jobs/{job_id}`
- `GET /api/v1/knowledge`
- `POST /api/v1/knowledge`
- `POST /api/v1/knowledge/{doc_id}/publish`
- `POST /api/v1/knowledge/{doc_id}/retire`
- `GET /api/v1/me`
- `GET /api/v1/metrics/summary`
- `GET /api/v1/outbox`
- `POST /api/v1/outbox/{outbox_id}/reconcile`
- `GET /api/v1/playbooks`
- `POST /api/v1/playbooks`
- `POST /api/v1/playbooks/{pb_id}/publish`
- `POST /api/v1/playbooks/{pb_id}/withdraw`
- `GET /api/v1/quotes/{quote_id}`
- `POST /api/v1/quotes/{quote_id}/approve`
- `POST /api/v1/quotes/{quote_id}/issue`
- `GET /api/v1/traces/{trace_id}`

## 2. 现有数据模型

共 35 张表；其中带 `tenant_id` 的表 30 张。

| 表 | 列数 | tenant_id | 唯一约束 | 主要外键 |
|---|---|---|---|---|
| approvals | 8 | 是 | - | tenant_id->tenants; draft_id->drafts |
| audit_events | 11 | 是 | - | - |
| auth_sessions | 6 | 是 | - | user_id->users; tenant_id->tenants |
| budget_reservations | 9 | 是 | - | - |
| channel_accounts | 6 | 是 | (account_key) | tenant_id->tenants |
| confirmations | 17 | 是 | - | conversation_id->conversations; tenant_id->tenants |
| contacts | 14 | 是 | (channel,external_contact_id,tenant_id) | tenant_id->tenants |
| conversations | 20 | 是 | (channel_account,external_thread_id,tenant_id) | tenant_id->tenants; contact_id->contacts; owner_id->users |
| decisions | 15 | 是 | - | tenant_id->tenants; conversation_id->conversations |
| demo_clock | 2 | 否 | - | - |
| drafts | 18 | 是 | - | tenant_id->tenants; conversation_id->conversations |
| feedback | 8 | 是 | - | decision_id->decisions; tenant_id->tenants |
| field_evidence | 17 | 是 | - | conversation_id->conversations; tenant_id->tenants |
| handoffs | 17 | 是 | - | tenant_id->tenants; conversation_id->conversations |
| idempotency_keys | 8 | 是 | (key,tenant_id) | - |
| jobs | 16 | 是 | (dedupe_key) | - |
| knowledge_docs | 19 | 是 | - | tenant_id->tenants |
| kv | 3 | 否 | - | - |
| memberships | 9 | 是 | (tenant_id,user_id) | user_id->users; tenant_id->tenants |
| messages | 17 | 是 | (channel_account,provider_message_id,tenant_id) | conversation_id->conversations; tenant_id->tenants |
| model_budgets | 6 | 是 | - | - |
| notices | 10 | 是 | (dedupe_key) | - |
| outbox | 20 | 是 | (idempotency_key) | conversation_id->conversations; draft_id->drafts; tenant_id->tenants |
| playbooks | 16 | 是 | - | tenant_id->tenants |
| price_books | 12 | 是 | (sku,tenant_id,version) | tenant_id->tenants |
| price_tiers | 7 | 是 | - | tenant_id->tenants; price_book_id->price_books |
| products | 13 | 是 | (sku,tenant_id) | tenant_id->tenants |
| quotes | 39 | 是 | (conversation_id,short_no) | conversation_id->conversations; tenant_id->tenants |
| requirements | 11 | 是 | (conversation_id,revision) | tenant_id->tenants; conversation_id->conversations |
| runs | 18 | 是 | - | tenant_id->tenants |
| sink_receipts | 8 | 是 | - | - |
| tenants | 4 | 否 | (slug) | - |
| usage | 9 | 是 | - | - |
| users | 6 | 否 | (alias) | - |
| worker_heartbeats | 4 | 否 | - | - |

无 `tenant_id` 的表（身份/目录/基础设施）：`demo_clock`, `kv`, `tenants`, `users`, `worker_heartbeats`

## 3. 枚举与状态（v1 现状）

- `conversation.stage`：NEW | DISCOVERY | QUALIFIED | QUOTED | NEGOTIATING | WON | LOST | CLOSED
- `conversation.control_mode`：AUTO | HUMAN | REVIEW_REQUIRED
- `conversation.next_action`：classify_inquiry / review_clarification / prepare_quote / review_confirmations / review_missing_fields / review_multi_sku / manual_split_inquiry / review_after_sales / review_knowledge_answer / verify_knowledge / review_lock_conflict / review_late_message / schedule_callback / other / none 等（见 pipeline.py）
- `quote.status`：PREVIEW | APPROVED | ISSUED | SENT | REJECTED | SUPERSEDED | EXPIRED | VOID
- `confirmation.status`：PENDING | APPROVED | REJECTED | EXPIRED | STALE；type=discount | stock | delivery
- `draft.status`：PENDING_APPROVAL | APPROVED | QUEUED | SENT | UNKNOWN | BLOCKED | CANCELLED
- `job.kind`：PROCESS_INBOUND / FOLLOWUP_SCAN / FOLLOWUP_DRAFT / DELIVER_OUTBOX / RECONCILE_OUTBOX
- `job.state`：PENDING | RUNNING | DONE | FAILED | CANCELLED（v1 无 READY 状态；v2 新增 READY/DISPATCHED/QUARANTINED 等）
- `outbox.status`：QUEUED | SENT | UNKNOWN | FAILED | BLOCKED | CANCELLED（v1 无 ACCEPTED/SUBMITTING/DELIVERED/BOUNCED）
- `playbook.status`：DRAFT | PUBLISHED | RETIRED
- `knowledge_doc.status`：DRAFT | PUBLISHED | RETIRED；disclosure_level=public | internal
- `membership.role`：salesperson | manager | knowledge_editor | tenant_admin

## 4. 待处理任务与“已发送”语义

- v1 `jobs` 表为数据库持久任务表（`state + due_at` 索引，`dedupe_key` 唯一），由 `app/worker/runner.py` 进程内轮询或独立 `python -m app worker` 执行；**没有 Redis/Celery，没有租约代次（generation）与调度器**。
- v1 `outbox.status=SENT` 由本地模拟接收端 `sink_receipts` 的 `delivered` 回执直接写入，语义等同于“已送达”。生产要求拆分为 `QUEUED → SUBMITTING → ACCEPTED → SENT → DELIVERED`，且只有经核实的 `SENT` 才起算 +24h/+72h 内部跟进待办。v2 保留 v1 本地模拟路径供回归测试，新增 Graph 协议适配器与 `delivery_attempts`。
- v1 `drafts.dispatch` 以 `idempotency_key` 幂等创建 outbox；`sink_receipts` 以 `delivery_key` 主键去重。v2 沿用唯一键并新增 `operation_key` 业务级唯一索引（tenant, channel_account, operation_key）。

## 5. 权限与租户隔离缺口

- 认证：仅演示会话（`POST /api/v1/demo/session` 颁发 `auth_sessions` 随机令牌，可 Bearer 或 Cookie `td_session`；Cookie 写操作校验 `X-CSRF-Token`）。**无 OIDC、无真实企业身份、无会话轮换/撤销列表**。
- 租户隔离：应用层 `tenant_id` 过滤 + 逐资源归属校验（`get_conv` / `get_visible_conv_ids` 等）；**数据库层无 RLS、运行角色与迁移角色未分离**。少数目录表（tenants/users/memberships/auth_sessions/channel_accounts/kv/demo_clock/worker_heartbeats）不含租户隔离。
- 管理员（tenant_admin）默认无客户正文权限（`can_access_conversation` 仅 manager / 归属 salesperson），符合 v2 “管理员没有默认客户正文权限”。
- 折扣申请/批准分离：`confirmations.decide_confirmation` 拒绝自提自批、>5%、过期/旧范围；v2 需在撤权后让旧审批失效（P04）。
- 外部凭证：`MODEL_API_KEY` 仅存环境变量；没有邮件/ERP 真实凭证，v1 `channel_mode=local_sink` 为纯本地模拟。生产需接密钥管理引用（`*_FILE`）。

## 6. 本机环境与基线复现发现

- 首次复跑原有 48 条 pytest：**43 passed / 5 failed**；5 条全部位于 `tests/test_m4_live_stub.py`（live 协议桩）。根因：本机运行环境设置了 `HTTP(S)_PROXY`，httpx 默认 `trust_env=True` 把发往 `127.0.0.1` 协议桩的请求送进了系统代理，连接失败后降级为 rules。修复：模型客户端显式 `trust_env=False`（模型端点由配置显式给出，不应被宿主代理改写）；修复后 **48 passed**。该缺陷属于环境差异，已记录并与 v2 改动区分。
- 可用基础设施：Docker Desktop 29.7.2（可拉取 `pgvector/pgvector:pg16`）、Redis 7、Node v22.22.2 / npm 10.9.7；本机无 PostgreSQL/Redis 原生安装，v2 集成数据库与队列使用 Docker 回环端口（PostgreSQL 55432、Redis 56379），仅绑定 `127.0.0.1`。
- 演示环境宿主代理同样会影响任何本地协议桩 → v2 所有本地桩客户端统一 `trust_env=False`。

## 7. v2 兼容计划（增量、不丢历史）

1. **保留**：`app/domain/*`（需求合并、报价纯函数）、证据 span 校验、v1 API 路由与 48 条回归测试（SQLite）继续绿色；v2 新表/新接口使用 `/api/v2`，v1 路由在非 demo 环境按配置禁用演示入口（`DEMO_ROUTES_ENABLED=false` 硬阻断注册）。
2. **数据库**：Alembic `0002_v2` 增量迁移（新表 + `outbox`/`jobs` 扩展列 + PG 索引/RLS/角色），SQLite 仅建新表以便本地回归；PostgreSQL 运行角色 `trade_app`（NOSUPERUSER NOBYPASSRLS）与迁移角色 `postgres` 分离；每次事务 `set_config('app.tenant_id', …, true)`。
3. **身份**：新增 OIDC 授权码 + PKCE、JWKS 校验、服务端轮换会话 Cookie、CSRF、登出/撤权撤销；演示会话仅在 `APP_ENV in {demo,test}` 且 `DEMO_ROUTES_ENABLED=true` 时可用；`production` 启动强校验（P05）。
4. **渠道**：新增 Microsoft Graph 邮箱参考适配器（sync_page / prepare_draft / submit / reconcile / classify_event）+ 本地协议桩 `ops/stubs/graph_stub.py`；`DELIVERY` 状态机与 `delivery_attempts`；v1 本地模拟渠道保留用于 T 系列。
5. **异步**：数据库任务表仍为权威；新增 `job_dispatches` 租约/代次、Celery+Redis 通知队列（inbound/agent/knowledge/dispatch/reconcile 分队列）、Redis 丢失可扫描恢复；v1 进程内 runner 保留用于本地快速测试。
6. **智能体**：LangGraph 状态图包裹现有领域函数，检查点落库；模型路由/预算/工具白名单复用现有 `BudgetGuard`、`ToolRunner`、replay 机制；新增只读 MCP 服务端 + 客户端、pgvector+全文混合检索、ERP 只读适配器与协议桩。
7. **前端**：新增 `apps/web`（Next.js/React/TypeScript），v1 原生工作台保留在 `app/web` 作为回退；SSE `/api/v2/events` 支持 `Last-Event-ID` 与游标过期重同步。
8. **部署/观测**：Compose 集成栈、Helm chart、GitHub Actions、Prometheus/Grafana、OpenTelemetry、恢复演练与压测脚本；`make` 入口及 Python 等效入口，产物写 `artifacts/<run_id>/`。

## 8. 原始基线保留方式

- 基线报告：本文件；机器可读：`artifacts/<run_id>/baseline.json`；测试输出：`var/reports/test_report_v1_baseline.txt`。
- 演示库 `var/demo.sqlite3` 只读快照哈希见上；v2 的迁移演练（P01/P02）只读取该虚构库到隔离 PostgreSQL，**演示租户/身份/发件记录不进入任何生产库**。
