# 运维手册（RUNBOOK）

> 本手册面向本地演示与预演环境。所有“发送/渠道”均为本地模拟，不涉及真实客户系统。

## 1. 启动前检查与常规启停

```bash
python -m app doctor                 # 环境、配置、目录可写、迁移状态、seed、端口、离线资源
python -m app doctor --json          # 机器可读；缺表时 checks[].next_command 给出下一条命令
python -m app migrate                # Alembic 升级到 head
python -m app seed --dataset trade_demo   # 幂等：重复运行不会重复数据/重置时钟/覆盖操作记录
python -m app serve --host 127.0.0.1 --port 8080      # demo 默认内嵌 worker；加 --no-worker 关闭
python -m app worker                 # 独立 worker（与 Web 共享 DB 与演示时钟；可同时运行多个）
curl http://127.0.0.1:8080/api/v1/health/live
curl http://127.0.0.1:8080/api/v1/health/ready        # 数据库/迁移/worker 心跳/时钟/模型模式
```

心跳超过 60 秒未更新时 `ready.checks.worker = "stale(Ns)"`：确认 worker 进程是否存活、数据库路径是否一致（`DATABASE_URL` 必须相同）。Web、worker、CLI 的操作必须指向**同一个数据库文件**（否则演示时钟与队列不一致）。

## 2. 失败定位（按症状）

统一入口：每个响应都有 `trace_id`（body 与 `X-Trace-Id` 头）。

```bash
python -m app trace --trace-id <trace_id> --json
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/v1/traces/<trace_id>   # 经理/管理员，按租户过滤日志
```

| 症状 | 排查顺序 | 处理 |
|---|---|---|
| **漏消息** | 渠道绑定（`channel_accounts`）→ 幂等键（`messages` 唯一键 tenant+channel_account+provider_message_id）→ `jobs` 状态/租约/attempt/last_error → 会话 `applied_through_seq` 与 `version` | 修复原因后重放未处理入站：直接再次 `POST /api/v1/inbound` 同 `external_message_id` 会被去重；对需重算场景，调用 `POST /conversations/{id}/release`（或新增一条来信触发）——或使用服务层 `run_one_job` 重试；不要手改 `applied_through_seq` |
| **错价** | 冻结该报价（停止后续投递/审批）→ 查单位/数量/更正历史 `field_evidence` → 价格表版本、区间、生效期、折扣权限与舍入（`var/eval` 报价一致性指标） | 不修改历史已签发/已发送记录；用 `PATCH /conversations/{id}/requirements` 更正或让对方重发，再**重新创建并审批新报价**（旧报价自动 SUPERSEDED）；如价格表错误：不要在库中热改已用版本，应新增版本（如 A-v2）并重新 seed/迁移 |
| **重复跟进** | 对照入站序号 `last_inbound_seq`、`jobs.dedupe_key`（`followup:{quote_id}:{step}` 唯一）、`outbox.idempotency_key` 唯一、`sink_receipts.delivery_key` 主键 | 先停用相关计划（取消 PENDING 任务/草稿），在查明结果前不要再次发件；同一草稿重复点击只返回既有 outbox（duplicate=true） |
| **投递状态 UNKNOWN** | `outbox.unknown_reason`（ACCEPT_THEN_TIMEOUT / NO_RECEIPT_TIMEOUT / CHANNEL_ERROR）→ 是否已有 `RECONCILE` 任务 | 对账 `POST /api/v1/outbox/{id}/reconcile {"reason":"..."}` 或等待 worker 对账任务：只按原 `delivery_key` 查询 `sink_receipts`，**绝不重新创建发送**；无回执保持 UNKNOWN 并生成内部通知，需人工核对后再决定是否新建草稿（系统不会自动重发） |
| **模型失效** | `runs`/`decisions.validation`：JSON/Schema 校验错误、401/403、429/5xx、超时、预算耗尽（`MODEL_UNAVAILABLE:*`） | 规则或 replays 可继续工作；检查 `MODEL_BASE_URL/MODEL_NAME/MODEL_API_KEY/EXTERNAL_CALLS_ENABLED/MAX_EXTERNAL_COST_USD_PER_DAY` 与 `config/model_pricing.json`；用 `runs.cost_source=unknown` 识别可能已计费超时；修复后用回放/协议桩验证再恢复 live |
| **程序崩溃/重启** | `jobs` 中 RUNNING 且 `lease_until` 过期的任务 | worker 启动/每轮自动 `recover_stale_jobs`：attempt < max 回到 PENDING，否则 FAILED；DELIVER 重试前先走幂等键，接收端无第二份；超过 3 次进入 FAILED，需人工排查后通过重新 dispatch/新请求恢复（保留旧 job 审计） |
| **回执后客户拒联** | 查看 `audit_events`（contact.do_not_contact_set / outbox.delivered 顺序） | 保留已送达事实（不可撤回已在途消息），系统取消所有未来任务并阻断；通知负责人人工处理已发消息 |
| **任务卡住不执行** | worker 心跳、`jobs.due_at/next_retry_at/lease_until`、`sink_mode`、本地发送窗口（Europe/Berlin 09:00–17:00 工作日） | 窗口外的跟进任务会被**重排到下一个工作日 09:00**（正常现象）；`--once` 可单次 drain 验证 |

## 3. 重试与对账速查

- 任务自动重试：仅对可重试异常；退避 `2 × 2^(attempt-1)` 秒；`max_attempts=3`。
- 发件相关永不自动重发新事件：`outbox` 先落库（QUEUED）→ worker 认领 → 发送授权（拒联/阻断/会话变化/草稿批准哈希/报价过期/本地窗口）→ 渠道调用（事务外）→ 落结果；`Idempotency-Key`（客户端）+ outbox 唯一键（服务端业务键）双重约束。
- 发送授权关键比较：`conv.last_inbound_seq > outbox.base_inbound_seq` → `BLOCKED/CONVERSATION_CHANGED`（新来信先到则旧发件绝不发出）。
- 对账：`RECONCILE` 任务最多 3 轮（60s、120s 间隔重排），仍无回执 → 保持 UNKNOWN + 内部 `unknown_delivery` 通知；人工 `POST /outbox/{id}/reconcile` 只查询不发送。
- 回执成功后：`quote SENT`、阶段 `QUOTED`、按**同一回执时间** T0 创建 `T0+24h` 与 `T0+72h` 两个候选扫描；第二次要求第一次已投递且间隔 ≥24h（否则重排到 T1+24h）；第二次投递后停止；第一次仍待审批时只提醒负责人、不生成第二次。

## 4. 备份与恢复（独立路径，演练期间关闭外联）

```bash
# 一致性在线备份（sqlite3 backup API，WAL 写入中也可用；禁止只复制主文件）
python -m app backup --out backups/demo-20260105.sqlite3 --json
# 恢复到独立路径（不覆盖生产/当前演示库；已有文件需 --force）
python -m app restore --from backups/demo-20260105.sqlite3 --to var/restored-20260105.sqlite3 --json
# 用恢复库校验（独立进程/独立端口，不对外）：
DATABASE_URL=sqlite:///./var/restored-20260105.sqlite3 python -m app doctor --json
DATABASE_URL=sqlite:///./var/restored-20260105.sqlite3 python -m app worker --once --json
```

校验项：`tenants/users/conversations/messages/quotes(金额与状态)/drafts/jobs(pending)/outbox/receipts/audit` 计数一致；恢复库可打开会话详情与审计并可继续处理任务。演练期间所有外联保持关闭（`EXTERNAL_CALLS_ENABLED=false`、模拟渠道）。

保留与清理：`var/` 为本地数据与日志（已在 `.gitignore`）；备份放 `backups/`（同样不入库）。日志不存正文与密钥，可按需删除旧 `var/logs/app.jsonl`；审计表按合规要求保留。

## 5. 降级方案

| 场景 | 降级动作 |
|---|---|
| 模型超时/限额/鉴权失败/预算耗尽 | 自动降级到规则抽取（明确记录 `MODEL_*_FALLBACK` / `MODEL_UNAVAILABLE:*`），保留来信与人工处理路径；需要完全关闭外部调用：设置 `MODEL_MODE=rules` 或 `EXTERNAL_CALLS_ENABLED=false` |
| 库存接口超时/未知 | 不输出“有货/缺货/保证日期”；预览显示 `STOCK_UNVERIFIED` 与“暂时无法核实”→ `verify_stock_delivery`；人工重查（`POST /api/v1/demo/adapters/stock-mode` 可模拟 timeout/unknown/out_of_stock）并录入带证据的确认 |
| 渠道明确失败 | 发件箱 `FAILED` + 内部通知；不自动重试；业务员修改草稿（新版本需重新批准）再投递 |
| 知识冲突/无依据 | 不自动答复；`knowledge_conflict/knowledge_missing` 交接卡，列出冲突来源，人工核实后回复或先发布/撤回知识 |
| 人工接管 | 取消所有自动草稿与任务；只允许接管人操作；模型仅提供内部摘要与建议 |

## 6. 发布演练（本地预演，不等于生产上线）

1. **干净临时目录安装锁定版本**  
   `python -m venv .venv && pip install -e ".[dev]"`；确认 `pip freeze > requirements.lock` 已生成；运行 `pytest -q`、`python -m app eval ...`；核对默认 `EXTERNAL_CALLS_ENABLED=false`、`MODEL_MODE=rules`、`CHANNEL_MODE=local_sink`、`LOG_BODY=false`。
2. **一次性本地实例 + smoke**  
   新 `DATABASE_URL=sqlite:///./var/release.sqlite3`，`migrate → seed → serve`；`python -m app smoke --base-url http://127.0.0.1:8080`（20 项检查：健康、登录、建询盘、受限报价、模拟发件、回执、时钟推进与唯一跟进草稿、指标、UI）；确认非演示环境 `APP_ENV=production CLOCK_MODE=system` 下 `/api/v1/demo/*` 与 `/api/v1/inbound` 返回 404（T35b/配置守卫测试覆盖）。
3. **一致性备份与恢复验证**  
   按第 4 节执行并比对计数/金额/活动任务/审计（T34 自动化覆盖同过程）。
4. **模拟升级失败与回滚**  
   - 停止 worker（或不再启动新 worker），记录未决发件状态（`outbox.status IN ('QUEUED','UNKNOWN')`）。  
   - 记录当前版本与备份：`python -m app backup --out backups/pre-upgrade.sqlite3`。  
   - 若新迁移/新版本失败：回滚代码到上一个已验证提交；恢复升级前快照到独立路径并校验：`python -m app restore --from backups/pre-upgrade.sqlite3 --to var/rollback.sqlite3`；将 `DATABASE_URL` 指向 `var/rollback.sqlite3`。Alembic 回滚：`python -m app migrate --downgrade`（`0001_initial` 支持降级到 base，会删除全部表——仅在一次性库使用）。  
   - 检查 `UNKNOWN` 回执：调用对账或 `python -m app worker --once` 让 RECONCILE 任务按原键查询；**不创建新发送**；确认无重复风险后再恢复 worker。  
   - 不可逆限制：一旦某迁移删除了列/表，简单回退应用代码无法恢复数据，必须依赖备份快照；本仓库当前仅 0001 初始迁移（可逆）。
5. **上线前真实渠道额外核对（未在本项目执行）**：身份/签名验证、投递回执语义、客户联系政策（拒联优先/退订）、企业授权、预算与告警、监控责任人、数据保留与脱敏。**不得把本地模拟预演标注为生产上线。**

实测记录（2026-12-15，本机）：`smoke` 20/20 通过；`backup→restore` 后快照完全一致；`migrate→downgrade→migrate` 通过（详见 docs/STATUS.md）。
