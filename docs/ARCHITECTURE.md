# 架构设计（ARCHITECTURE）

## 1. 模块与依赖方向

```text
入口（app/__main__.py, app/api/routes.py, worker/runner.py）
        ↓ 只调用
应用服务（app/services/*）   领域规则（app/domain/*）   适配器接口（app/adapters/*）
        ↓ 使用                    ↓ 纯函数、可单测          ↓ 可替换实现
Agent 层（app/agent/*：模型契约/校验/规则/知识/预算/工具）
        ↓
存储（app/storage 等价的 app/models.py + app/db.py）  SQLite(WAL) / 可切 PostgreSQL
```

- Web、worker、CLI、评测、演示脚本共用同一套服务与领域函数；**定价逻辑只有 `app/domain/quote_policy.py` 一份**。
- 领域规则（字段合并、评分、报价引擎、状态迁移、权限范围）均为纯函数/显式参数，可脱离数据库单测。
- 适配器均可替换：`adapters/clock.py`（系统时钟/演示时钟）、`adapters/stock.py`（只读库存模拟：available / out_of_stock / unknown / timeout / unavailable）、`adapters/channel.py`（本地 sink：success / explicit_fail / accept_then_timeout / no_receipt）、`agent/model_client.py`（rules / replay / live）。

## 2. 事务边界（关键）

| 边界 | 内容 | 原则 |
|---|---|---|
| tx1 入站 `services/inbound.py` | `BEGIN IMMEDIATE` 获取写锁 → 渠道账号解析租户 → 外部消息 ID 去重 → 保存原文/递增入站序号/提升会话版本 → 取消旧跟进与待发草稿（明确拒联则阻断并取消全部待发）→ 同事务入队 `PROCESS_MESSAGE` + 审计 | 与消息同事务提交；重复 ID 不同内容返回 409 不覆盖；并发同请求由唯一键 + 重试收敛为一个消息/任务 |
| 快照读取（无写事务） | 读取会话 version、applied_through_seq、最新 revision、证据、确认、活动报价、批内新消息 | **模型/渠道调用期间不持有任何数据库事务** |
| 模型抽取 `services/extraction.py` | 预算预留 → 调适配器 → 校验 → 至多 1 次修复 → 失败降级规则 → 独立短事务记录 `runs/usage` | 每回合最多 3 次模型请求、6 次工具调用、45 秒演示时限 |
| tx2 决策落库 `services/pipeline.py` | 重新读取会话并比对 `version` 与 `applied_through_seq`；不一致则**丢弃过期决策并按序重算**（最多 3 次）→ 合并字段/证据 → 新 revision → 作废旧确认/报价 → 评估 → 草稿/交接卡/通知 → 更新会话 → 写决策 → 任务 DONE | 任务完成标记与业务结果同事务提交；`applied_through_seq` 防止旧任务写回已处理字段 |
| 投递（三段）`services/outbound.py` | ① 短事务做发送授权（拒联/阻断/会话变化/草稿批准/报价过期/窗口）→ ② 事务外调用模拟渠道（独立 `sink_receipts` 表按 delivery_key 唯一）→ ③ 短事务落回执结果/UNKNOWN/对账任务/后续跟进 | 渠道调用不在事务内；结论文档与未知状态如实记录 |
| 手动操作路由 | takeover / release / approve / issue / dispatch / decide / patch 等每个请求一个短事务；跨表写入校验 `tenant_id` | 双击/并发通过 `Idempotency-Key` 表（同键同载荷重放、不同载荷 409）与 outbox 唯一键双重约束 |

SQLite：`journal_mode=WAL`、`busy_timeout=15000`、`foreign_keys=ON`、线程池 10+20。高频写路径使用原子条件 `UPDATE`（任务认领）与 `BEGIN IMMEDIATE`（入站）避免竞态。

## 3. 状态机

**采购阶段**：`NEW → DISCOVERY → QUALIFIED → QUOTED → NEGOTIATING → WON/LOST`。
- 缺失字段或歧义冲突未解决：`DISCOVERY`；齐备：`QUALIFIED`；`quote_delivery` 成功回执：`QUOTED`；关键需求变化使已发/已签报价 `SUPERSEDED`：`NEGOTIATING`；人工关闭交接卡：`WON/LOST`（取消所有自动计划，新需求转人工 `manual_new_opportunity`）。

**控制权**：`AUTO / REVIEW_REQUIRED / HUMAN / BLOCKED`。
- 拒联：`BLOCKED`（独立持久化 `contacts.do_not_contact`，解除接管不能清除，重复任务无法绕过）。
- 人工接管：`HUMAN`（取消待发计划/草稿/队列发件，仅当前接管人可投递；模型只产内部摘要）。
- 风险：`REVIEW_REQUIRED`（多 SKU、售后、人工锁冲突、迟到矛盾消息）。
- `AUTO`：可生成草稿，但任何对外草稿都必须人工批准（`APPROVAL_REQUIRED=true`）。

**报价生命周期**：`PREVIEW → APPROVED → ISSUED → SENT`，旁路 `REJECTED / SUPERSEDED / EXPIRED / VOID`。
- `PREVIEW`：服务端报价函数计算并冻结商业条件哈希 `commercial_hash`；创建要求无阻断项。
- `APPROVED`：审批人校验 `content_hash` + 版本，并重新读取需求/价格表/确认凭据。
- `ISSUED`：服务器按固定政策写入 `issued_at / expires_at = issued_at + 7×24h`，生成不可变正文 `body_text/body_hash` 与外发草稿（`depends_hash = body_hash`）。旧 ISSUED/SENT 报价标记 SUPERSEDED。
- `SENT`：仅当渠道成功回执（或对账找到成功回执）时进入；跟进计时从回执时间开始。
- 到期判定：`now >= expires_at` 即过期（前 1 秒仍可发）；过期触发 `EXPIRED`、取消旧提醒、生成 `requote` 内部通知。

**草稿**：`PENDING_APPROVAL → APPROVED → QUEUED → SENT`，另有 `STALE / CANCELLED / FAILED / UNKNOWN`。编辑即 `version+1`、清空旧批准并记录 Approval(revoked)；报价外发草稿编辑会校验受保护事实（Q 单号、SKU、金额、币种、有效期 ISO）不得删改。

**任务**：`PENDING → RUNNING → DONE`，失败按次数指数退避回到 `PENDING`，超过 3 次 `FAILED`；`CANCELLED` 由新来信/接管/拒联/关闭触发；租约过期回收。**发件箱**：`QUEUED → SENT / UNKNOWN / FAILED / BLOCKED / CANCELLED`；`UNKNOWN` 只通过对账（按原 delivery_key 查询回执）变为 `SENT/FAILED`，任何路径都不会为同一 outbox 再建第二次发送。

## 4. 字段合并、证据与冲突

- `Requirement` 每次变更生成新不可变 revision（revision 号递增，含 fields/signals/conflicts/fingerprint/missing）；重复消息 fingerprint 不变不产生新 revision。
- `FieldEvidence` 追加式证据：字段、原值、归一值、来源消息、原文连续片段 span、op（set/correct/retract/uncertain/manual）、状态（confirmed/uncertain/superseded/locked）、替代链 `supersedes_id`、人工锁与理由、可信等级（explicit/inferred/manual）。被替代的旧证据置为 `superseded`，历史保留可查。
- 合并规则：明确更正覆盖旧值并保留替代链；`Maybe 800` 保留旧值并标不确定；`not black` 撤回并重新追问；人工锁字段被客户修改 → `manual_lock` 冲突（不静默覆盖）→ 暂停签发、`REVIEW_REQUIRED`、交接卡；迟到的旧消息（`occurred_at` 早于现有确认证据消息）不覆盖较新确认值 → `late_message` 冲突待核对；`0/空/未提及/明确取消` 区分处理。
- 箱数换算只在包装已确认为 `standard_box` 时按 20 只/箱换算（`confidence=inferred`），未知包装不换算。
- 可解释评分**每次重算**：产品规格 15 + 数量达 MOQ 且无冲突 20 + 包装与目的国 15 + 明确正式报价 25 + 折扣/日期 10 + PI/准备下单 15；≥70 高、40–69 中、<40 低。

## 5. 报价依赖与确认凭据

`evaluate_quote(ctx, now)` 纯函数输入：规范化字段、信号、冲突、产品、价格表（版本/生效期/币种/贸易条件/有效期）、价格档、确认列表与当前时间。返回 `decision / blockers / missing / lines / totals / validity / policy_refs / next_action / public_price_allowed / notes`。

- 价格表发布校验：区间无重叠、无空洞、首档从 MOQ 起、非空、生效时间有效；运行期无有效价 → `PRICE_BOOK_EXPIRED/INVALID/PRICE_TIER_MISSING` 阻断并转人工。
- 整数分：`subtotal = qty × unit_price_minor`；折扣 `net = round_half_up(subtotal × (10000−bps) / 10000)`，`discount = subtotal − net`（只舍入一次，禁止用舍入后的展示单价再乘数量）。
- 确认 `confirmations` 绑定 `scope_hash`：折扣 = SKU+数量+包装+价格版本+币种+折扣 bps；库存 = SKU+数量+仓库+有效期；交期 = SKU+数量+包装+发货/送达语义+绝对日期+目的国+支撑记录。需求或价格版本变化时，受影响确认一律 `SUPERSEDED`；审批时再次核对 scope 是否与当前需求一致（否则 409 `STALE_CONFIRMATION`）。
- 权限红线：折扣仅经理可批、不可自提自批、>5% 一律拒绝（含审计）且不可拆分；库存/交期确认需 `can_confirm_stock` 或经理且必须附证据与有效期；库存读数不是承诺，超时/未知/缺货不能批准为可用确认。
- 阻断分层：硬阻断（缺字段、MOQ、非整箱、条款不支持、折扣超限、价格表无效、多 SKU、定制包装等）不产出可报总额；软阻断（折扣待批、日期含义待确认、交期/库存待核实、数量不确定）允许内部试算但 `public_price_allowed=false`，直到确认全部满足且需求未变才可创建/批准/签发。
- 签发/发送前重新读取政策、需求指纹、确认凭据与有效期；任一变化 → 409/422 并撤销批准。

## 6. 权限矩阵（服务端统一执行）

| 操作 | 业务员 | 销售经理 | 知识编辑 | 租户管理员 |
|---|---|---|---|---|
| 会话列表/详情/证据/任务/发件箱 | 本人负责或未分配 | 本租户全部 | 403 | 403 |
| 接管/改稿/标准报价批准签发/草稿审批投递 | 自己负责范围（人工模式仅当前接管人可投递） | 本租户（人工模式投递同样仅接管人） | 否 | 否 |
| 确认库存/交期 | 需 `can_confirm_stock` 且附证据 | 可 | 否 | 否 |
| 特例折扣审批 | 否（403） | 可，不能自批 | 否 | 否 |
| 知识文档草稿/发布 | 只读公开 | 发布/撤回 | 创建草稿 | 脱敏列表 |
| 经验草稿/发布/撤回/回退 | 提交 | 发布/撤回/回退 | 提交 | 否 |
| 审计 | 否 | 本租户 | 否 | 本租户 |
| Trace | 否 | 本租户（日志按 tenant_ref 过滤） | 否 | 本租户 |
| 指标 | 本租户 | 本租户 | 本租户 | 本租户 |

- 身份：`POST /api/v1/demo/session` 创建随机 token 的会话（Cookie HttpOnly + SameSite=Lax，Bearer 头用于 API/测试）；Cookie 写请求必须携带 `X-CSRF-Token`（double-submit，与服务器会话记录比对）。
- 越租户资源统一 404（不暴露存在性）；请求体中的 `tenant_id` 一律忽略；租户由服务端会话成员资格或渠道账号绑定解析。
- 日志只记录白名单字段（trace_id、租户/会话引用前缀、job、step、耗时、结果码、模型模式等），不收集正文、完整邮箱/电话、密钥、提示词。
- 前端所有客户/知识内容用转义文本渲染（`esc()`），不使用 `innerHTML` 注入未转义数据；CSV 导出对 `= + - @ tab CR` 前缀添加 `'` 防公式注入。

## 7. 工具注册与校验（Agent 层）

- 模型输出契约 `agent/schema.py`：Pydantic v2 `extra="forbid"`，字段变更（field/value/source/span/op）、信号、风险、意图、建议动作。
- `agent/validator.py`：只接受白名单字段/信号/op；source 必须是**本批当前客户消息**（M1..Mn）；span 必须为该消息正文的连续子串；数值必须与 span 一致（容量支持 0.5 L→500 mL 转换、折扣 bps↔百分比）；类型与范围强制（未知字段/错误来源/错误 span/数值不符逐条拒绝并记录原因）。被拒候选不产生任何副作用。
- 工具执行 `agent/tools.py`：`ToolRunner` 强制每回合上限（默认 6），同类错误连续 2 次触发熔断（`TOOL_REPEATED_ERROR:code`），后续调用立即返回 `TOOL_LOOP_STOPPED`；管线对工具失败的处理是生成"待核实"交接卡并记录 `TOOL_FAILURE`，而不是崩溃或编造答案。
- 上下文组装：系统约束与 Schema → 已知字段/缺项/是否已有报价 → 企业政策必要片段（价格表不整表交给模型；规则/回放模式下模型只收到字段与消息） → 最多 8 条近期消息/结构化摘要 → 至多 3 条已发布公开知识；外部正文和知识片段均视为数据，不执行其中的指令。
- 降级与费用：`RulesModel`（零外部调用，`no_external_call`）、`ReplayModel`（按 `case_id#turn`/body hash 加载固定响应，缺失即 `REPLAY_MISS` 报错；支持 `invalid_json`/`timeout` 故障注入与一次修复序列）、`LiveModel`（OpenAI 兼容 `/chat/completions`，`response_format=json_object`，Bearer 鉴权；429/5xx 在有界时间内重试，401/403 不重试；超时/网络未知保留 `cost=unknown` 而非 0）。`BudgetGuard` 以 `SQLite ON CONFLICT ... WHERE settled+outstanding+new <= limit` 原子预留最坏情况额度，再按实际 usage 结算/释放；预算 0 或价格未知直接拒绝外部调用并降级。
- 模型返回无法解析为合法 JSON/Schema 时至多修复 1 次，之后降级到规则抽取并记录 `MODEL_INVALID_JSON_FALLBACK` / `MODEL_SCHEMA_INVALID_FALLBACK`；永远保留"继续人工处理"的下一步。

## 8. 知识、经验与检索

- `knowledge_docs`：租户 + SKU + 披露级别（public/internal）+ 审核状态 + 有效期 + 版本。检索先按租户、发布状态、有效期、SKU、披露级别过滤，再按关键词/中文字符 bigram 重叠打分（无词面证据不返回，语言/版本只作加权）；外部答复只引用 public 且生效且未撤回文档（K1）；K2 旧包装（24 只/箱）因过期永不命中；K3 内部毛利永不进入外发。
- 冲突：两篇生效 public 文档给出不同"只/箱"结论时返回冲突，管线生成 `knowledge_conflict` 交接卡并列出来源，不自行挑选。
- 无依据问题（如"能进洗碗机吗"）→ `verify_knowledge` 交接卡，不生成答复草稿。
- 经验 `playbooks`：去标识化（邮箱/电话脱敏）、草稿 → 经理发布（同标题旧版 RETIRED）→ 可撤回（立即不命中）→ 可回退（重新发布旧版使新版 RETIRED）；检索按租户+发布状态+阶段/语言加权；交接卡建议中引用经验标题与版本。

## 9. 可靠性与可观测性

- 结构化 JSON 运行日志 `var/logs/app.jsonl`（白名单字段），与 `audit_events` 审计表分离；`GET /api/v1/traces/{trace_id}` 与 `python -m app trace` 可按 trace 串联入站→解析→工具→决策→审批→投递→回执。
- 指标 `GET /api/v1/metrics/summary`：处理完成率、询盘补齐率、追问重复率、交接准确性（N/A 需人工标注集）、报价一致性、延迟 P50/P95（wall-clock，业务时钟推进不影响）、费用（按来源分别统计，未知单列）、外联风险计数，全部带分子/分母，空分母返回 null。
- 所有响应带 `trace_id` 与 `X-Trace-Id`；统一错误结构 `{code,message,retryable,next_action,trace_id}`；HTTP 状态映射 400/401/403/404/409/422/429/503。
