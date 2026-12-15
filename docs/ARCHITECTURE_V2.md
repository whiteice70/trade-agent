# v2 架构说明（增量升级）

## 1. 进程与数据
- **API**（FastAPI 模块化单体）：v1 路由兼容保留；v2 `/api/v2/*`；`/auth/*` OIDC；`/metrics`。金额/权限/动作全部服务端计算。
- **Web**（Next.js App Router，`apps/web`）：同源反向代理 `/api`、`/auth`、`/metrics`；SSE `/api/v2/events` 失败降级 8s 轮询；浏览器不接触模型/ERP/邮箱或任何密钥。
- **Worker**（Celery 队列 inbound/agent/knowledge/dispatch/reconcile/dead）：消息只含 `job_id, generation, trace_id, tenant_ref`；进程级 AppContext 从环境读配置。
- **Dispatcher**：周期 `reclaim_expired → republish_ready → dispatch_due`；PostgreSQL 任务表权威，Redis 仅短期通知。
- **PostgreSQL 16 + pgvector**：唯一权威数据源；Redis 不存报价/权限/拒联/跟进计划。

## 2. 事务、租约与 RLS
- 入站 tx1：去重事件、消息、序号、暂停旧计划、PROCESS 任务、审计同事务，提交后才确认。
- 认领：`v2_dispatch_due`（PENDING→READY，SKIP LOCKED，generation+1）→ `v2_claim_ready`（READY→RUNNING，generation+1、attempt+1、租约）；所有业务写入在 `job_guard(job_id, tenant, generation)` 下进行，提交前校验 `jobs.generation`，被接管则整事务回滚（P12）。后台线程续租；过期 RUNNING 由 `v2_reclaim_expired` 回收。
- RLS：38 张业务表 ENABLE+FORCE RLS，策略 `tenant_id = nullif(current_setting('app.tenant_id', true), '')`；PG 上 `after_begin` 注入事务级 `set_config`；新请求清空上下文。身份/路由表（tenants/users/memberships/auth_sessions/web_sessions/identity_links/channel_accounts/kv/demo_clock/worker_heartbeats）无客户正文、不启用 RLS；`migration_*` 不授权运行角色。运行角色 `trade_app` NOSUPERUSER NOBYPASSRLS。
- 唯一/幂等：`uq_inbound_provider_message`、`uq_business_dispatch(tenant, channel_account, operation_key)`、`uq_delivery_operation_key`、`jobs.dedupe_key`、`idempotency_keys`。

## 3. 身份与权限
- OIDC：state/nonce/PKCE 存于 HMAC 签名短时事务 Cookie；回调校验 state/时效→换码→RS256+JWKS 校验 iss/aud/exp/nonce→`identity_links(issuer,subject)` 映射成员（非 demo 关闭 JIT，须预绑定；demo 可按验证邮箱+域名白名单 JIT）→ 服务端 `web_sessions`（仅存令牌哈希、CSRF、IdP sid、过期/轮换/撤销）。Cookie HttpOnly/SameSite=Lax，非 demo Secure；到期轮换；登出撤销并给 IdP end-session；回渠道登出验签后按 sid 撤销。成员停用立即撤销全部会话并在每次请求复核。
- RBAC（`app/security/rbac.py`）：salesperson/manager/knowledge_editor/tenant_admin；tenant_admin 与 knowledge_editor 无默认客户正文权限；折扣不自批；最终发件授权依次复核租户停发/人工审批/授权人与审批人有效/草稿哈希/联系人拒联/控制模式/最新入站序号/报价期限/白名单/本地时间窗。

## 4. 渠道与投递状态机（`app/integrations/`）
- `graph_mail.py`：参考适配器 + 能力矩阵（可查 Sent Items、稳定 ID、**发送非幂等**、退信为 NDR、送达回执不保证、默认锚点 `sent`）。`graph_stub.py` 为同协议本地替身。
- `mail_sync.py`：Inbox/Sent Items 独立游标（Fernet 加密入库）；整页事件与 nextLink 同事务提交，末页写 deltaLink；首次同步全量归档历史，不触发旧询盘；410→generation++ 受控重同步并去重；重复通知无损；分类 own_sent/bounce/auto_reply/forward/customer_reply/new_inquiry/同主题他人（不合并、TRIAGED）；回复链优先 In-Reply-To→internetMessageId→消息，其次会话键+同发件人。
- `delivery.py`：DELIVER tx1 提交 SUBMITTING 尝试（operation_key，邮件头 `x-trade-operation-id`）→ 事务外 prepare_draft + 单次 submit（不重试非幂等 POST）→ 写回 ACCEPTED/UNKNOWN/FAILED；RECONCILE 用 Sent Items `$filter` 唯一副本核验→SENT（报价 SENT，按 SENT 时间建 +24h/+72h 候选跟进）；ACCEPTED/UNKNOWN 不起算；未找到/多项→最多 3 轮后保持 UNKNOWN+通知+人工对账（只查证据不重发）；退信→BOUNCED 并取消未发提醒。存在未决尝试的 DELIVER 重入只重建 RECONCILE。

## 5. 编排、工具、检索与预算
- LangGraph（`app/agent/graph.py`）：`load_evidence → gates →(条件) await_human →(条件) finalize`；节点包装领域函数并把状态写入 `graph_checkpoints`；恢复重载最新证据按人工所见 hash/revision/inbound_seq 校验，陈旧→`BLOCKED/STALE_APPROVAL` 且不调用批准；批准仍走 `drafts.approve_draft`（幂等+审计）。
- 抽取校验：Pydantic 契约→span/数值/来源/字段白名单→受限修复→rules 降级；伪造变更进入 `rejected` 并写入 decision/audit；模型只建议动作。
- MCP 只读：`mcp_server.py`（MCPServer stdio）仅 catalog.lookup/stock.read/knowledge.search/system.ping；租户只来自 HS256 短 TTL 令牌；`mcp_client.py` 白名单工具+参数、超时（`MCP_TIMEOUT`）、错误映射；`ReadOnlyTools` 关闭桥接时回退受控内部函数。
- 混合检索（`retrieval.py`）：`knowledge_chunks` 保存 doc 版本/哈希/授权/有效期/预分词文本（英文词+中文二元组）与 pgvector(384) 向量（本地确定性 `local-hash-v1`，版本化）；发布钩子生成块；读取先按租户/SKU/语言/授权/有效期/`knowledge_docs.status=PUBLISHED` 过滤；FTS GIN + 向量 HNSW 各取 20、RRF(k=60) 融合取 3；向量异常降级关键词并标记 degraded；撤回即时不可见。
- ERP 只读（`erp.py`）：sku/warehouse/available/reserved/unit/as_of/source_ref/status；available/out_of_stock/expired/timeout/unknown/unconfigured；`can_promise_shipment=false`，永不替代库存/交期/审批。
- 预算：`BudgetV2`（`usage_reservations`，每租户每日整数微美元，PG 事务级 advisory lock 防并发超预留，operation_key 幂等，超时费用 UNKNOWN 持续计入）。

## 6. SSE、观测与配置守卫
- SSE：`event_stream` 载荷仅引用/版本/状态白名单；`Last-Event-ID`；游标过期发 `resync`；每次投递按会话归属过滤。
- 观测：Prometheus 低基数指标；OTel span 属性白名单；JSON 日志无正文/邮箱/密钥；Langfuse 未接真实上报。
- 守卫：`Settings.validate_environment()` 在 staging/production 拒绝演示时钟/演示路由/非 OIDC/SQLite/弱密钥/默认 DB 密码；外发需 graph+人工审批+显式白名单禁通配；live 模型需 ALLOW_EXTERNAL_MODEL 与正预算；`create_app` 再次校验。
