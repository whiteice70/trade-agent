# TradeDesk Agent — 外贸销售智能体本地 Harness

> 项目代号 TradeDesk Agent · 版本 1.0 · 独立可执行的本地演示系统  
> 依据《外贸销售智能体｜本地 Harness 开发任务书》实现。所有联系人、价格、知识均为合成演示配置；**所有“发送”只进入本地模拟发件箱，不连接任何真实客户、真实渠道或付费模型**。

一条可以从客户来信跑到业务员接手的真实数据链：统一收件箱 → 中英双语字段提取与证据 → 缺项澄清 → 阶梯价与阻断项 → 报价审批/签发 → 模拟发件箱（幂等、回执、未知对账）→ 报价后 +24h/+72h 跟进 → 拒联与人工接管 → 指标/评测/审计。

| 能力 | 实现要点 |
|---|---|
| 接住询盘，问清需求 | 中英/混写规则提取、跨轮合并、更正/撤回/不确定/人工锁冲突、最多两个澄清问题、追问停滞协助卡 |
| 识别采购意向 | 可解释评分（35 / 75 / 85…）、高意向去重交接卡、30 分钟 SLA 内部提醒、负责人分配 |
| 按企业规则报价 | 版本化价格表 A-v1 / B-v1、整箱/MOQ/条款校验、整数分计算、一次四舍五入、折扣审批与范围绑定、签发时生成不可变正文 |
| 报价后跟进 | 成功回执后 +24h/+72h 候选草稿、Europe/Berlin 工作日 09:00–17:00 窗口、周末顺延、未知时区仅内部提醒、指定回拨、取消/过期 |
| 稳定交付 | 事务型任务队列、租约回收、Idempotency-Key、outbox 唯一键、未知回执对账、审计与 trace、备份恢复 |
| 智能体与知识 | rules / replay / live(OpenAI 兼容) 三种模式、Pydantic 严格校验、证据 span 校验、预算预留、工具熔断、知识版本/冲突/撤回、经验发布与回退 |
| 工程交付 | 48 个 pytest 用例（T01–T36 全覆盖）、76 条冻结评测集、100 条并发压测、桌面/移动端真实浏览器走查、Docker 配置、运维手册 |

---

## 1. 快速开始

要求：Python 3.11+（本项目在 **Windows 11 + Python 3.13.14** 实测）、Git；可选 Docker。

### Windows PowerShell

```powershell
cd E:\Study\12_15\trade-agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
# 若 PowerShell 禁止执行脚本：Set-ExecutionPolicy -Scope Process RemoteSigned
python -m pip install -e ".[dev]"
# 可选：复制配置模板（默认值即可离线运行）
Copy-Item .env.example .env
python -m app doctor
python -m app migrate
python -m app seed --dataset trade_demo
# 终端 1：Web（demo 环境默认内嵌一个 worker 线程，方便单终端演示）
python -m app serve --host 127.0.0.1 --port 8080
# 终端 2（可选）：独立 worker（与 Web 共享同一数据库与演示时钟）
python -m app worker
```

### macOS / Linux

```bash
cd trade-agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
cp .env.example .env
python -m app doctor
python -m app migrate
python -m app seed --dataset trade_demo
python -m app serve --host 127.0.0.1 --port 8080
# 另一个终端：
python -m app worker
```

打开 **http://127.0.0.1:8080/**：
1. 登录页点选演示身份（如 `Alice A · alice_a · 业务员`）；
2. 左侧“演示控制”点击“新案例”，选择主线消息预设或粘贴客户来信，点击“注入模拟来信”；
3. 顶栏可切换身份（`alice_a` / `manager_a` / `editor_a` / `admin_a` / `bob_b` / `manager_b`）、推进演示时钟（+1h / +24h）、查看模型模式与“模拟发件箱”标识；
4. 右侧面板依次完成：创建报价候选 → 批准报价 → 签发并生成外发草稿 → 批准草稿 → 投递到模拟箱；推进 +24h 可看到唯一的 `PENDING_APPROVAL` 跟进草稿。

> 说明：`serve` 在 `APP_ENV=demo` 下默认启动内嵌 worker 线程（`--no-worker` 可关闭）。单独运行 `python -m app worker` 也完全兼容（任务认领是原子条件更新，多 worker 安全）。独立 worker 模式下，界面在注入来信/点击操作后会自动轮询任务状态。

### Docker（可选）

```bash
docker compose up --build
# 打开 http://127.0.0.1:8080/   （仅绑定宿主回环地址；web 与 worker 共享命名卷 trade_data）
```

`migrate` 服务先执行 `python -m app migrate && python -m app seed`，成功后 `web` 与 `worker` 才启动。**本机已实测**：`docker compose up -d --build` 成功，`/api/v1/health/ready` 返回 `database/migrations/worker = ok`，`python -m app smoke --base-url http://127.0.0.1:8080` **20/20 通过**（容器内 Web + worker 共享命名卷 `trade_data`）。测试后执行 `docker compose down -v` 清理容器与卷。

---

## 2. 演示身份（仅 demo/test 环境可用）

| 租户 | 别名 | 角色 | 说明 |
|---|---|---|---|
| TradeDesk Demo Co A | `alice_a` | 业务员 | 可确认库存与交期；默认高意向负责人；不可审批折扣 |
| A | `manager_a` | 销售经理 | 审批 0–5% 特例折扣（不能自提自批）、发布知识/经验、查看审计与 trace |
| A | `editor_a` | 知识编辑 | 编辑知识草稿，不可发布、不可看会话正文 |
| A | `admin_a` | 租户管理员 | 无会话正文权限；可看审计；管理入口预留 |
| TradeDesk Demo Co B | `bob_b` | 业务员 | 同 SKU 不同价格 B-v1；看不到租户 A 任何数据 |
| B | `manager_b` | 销售经理 | 租户 B 管理 |

渠道账号绑定：`demo_mail_a → 租户 A`，`demo_mail_b → 租户 B`。非 demo/test 环境（`APP_ENV=production` 等）下 `CLOCK_MODE=demo` 会拒绝启动，`/api/v1/demo/*` 与 `/api/v1/inbound` 返回 404。

---

## 3. 常用命令

```bash
python -m app doctor --json                     # 环境/配置/迁移/资源/端口自检（缺表时给出下一条命令）
python -m app migrate [--downgrade] [--json]     # Alembic 升级 / 回滚到 base
python -m app seed --dataset trade_demo --json   # 幂等初始化演示数据（重复运行不覆盖、不重置时钟）
python -m app serve --host 127.0.0.1 --port 8080 # Web（demo 默认内嵌 worker，可用 --no-worker 关闭）
python -m app worker [--once]                    # 任务 worker；--once 处理完到期任务即退出
python -m app demo --scenario main --isolated    # 隔离库跑完整 8 步主线（不触碰当前收件箱）
python -m app demo --scenario unknown_delivery --isolated   # 渠道先接收再超时 -> 重启后按原键对账
python -m app demo --scenario no_receipt --isolated         # 无回执 -> 保持 UNKNOWN，不盲重试、不开始跟进
python -m app eval --cases evals/cases.jsonl --mode rules   # 规则模式评测（输出 JSON/CSV/Markdown）
python -m app eval --cases evals/cases.jsonl --mode replay  # 回放模式评测（验证编排与校验，不代表真实模型准确率）
python -m app smoke --base-url http://127.0.0.1:8080        # 对运行中的服务做真实 HTTP 冒烟
python -m app backup --out backups/demo-$(date +%Y%m%d%H%M%S).sqlite3
python -m app restore --from backups/xxx.sqlite3 --to var/restored.sqlite3
python -m app trace --trace-id <trace_id> --json            # 按 trace_id 串起日志、决策、运行、任务、发件箱、审计
python -m app reset --confirm                    # 仅允许文件名含 demo 的演示库；删除并重建+seed
python -m pytest -q                              # 全量自动化测试
python scripts/ui_smoke.py --out docs/screenshots           # Edge headless 真机走查 + 1420/390 截图
python scripts/perf_100.py                                   # 100 条消息 / 并发 5 离线压测
```

所有 CLI 子命令支持 `--json`，失败返回非零退出码；`--db sqlite:///...` 可覆盖数据库路径。

---

## 4. 配置（`.env` 或环境变量）

见 [.env.example](.env.example)。要点：

- `MODEL_MODE=rules|replay|live`；`EXTERNAL_CALLS_ENABLED=false` 与 `MAX_EXTERNAL_COST_USD_PER_DAY=0` 为默认值（禁用付费调用）。
- `live` 模式需要同时配置 `MODEL_BASE_URL`（OpenAI 兼容 `/chat/completions` 基地址）、`MODEL_NAME`、`MODEL_API_KEY`、`EXTERNAL_CALLS_ENABLED=true`、正数日预算，以及 `config/model_pricing.json` 中该模型的单价；任一条件不满足时自动降级到规则抽取并在决策 `reason_codes` 中记录原因（如 `MODEL_UNAVAILABLE:BUDGET_ZERO`、`MODE_UNAVAILABLE:PRICE_UNKNOWN`）。
- 真实密钥只从环境变量读取，不写入网页、日志或回放文件。
- `CLOCK_MODE=demo` 仅允许 `APP_ENV` 为 `demo`/`test`；非演示环境必须使用 `system`。

---

## 5. 主线剧本与关键数字（已实跑验证）

以演示身份 `alice_a`、时区 `Europe/Berlin` 为例：

| 步骤 | 输入/操作 | 系统结果 |
|---|---|---|
| 1 | `Hi, could you quote 600 black 500 ml stainless bottles?` | 识别 600 只、500 mL、黑色、BTL-500；只追问包装与目的国；意向 **35**；`DISCOVERY`；澄清草稿 `PENDING_APPROVAL`（未批准不发送） |
| 2 | `Standard individual boxes, shipping to Germany. Please send a formal quote.` | 意向 **75**；1 张交接卡（alice_a，30 分钟 SLA）；预览 30 箱 × USD 4.30 = **USD 2,580.00**（258000 分），FOB Ningbo，排除运费/保险/目的地税费 |
| 3 | 创建报价 → 批准 → 签发 → 批准草稿 → 投递（模拟成功） | 生成 Q1 不可变正文；唯一 outbox 与投递键；回执成功后报价 `SENT`、阶段 `QUOTED`，才创建 +24h/+72h 候选任务 |
| 4 | 推进演示时钟 24h（重复扫描） | 恰好 1 条 `followup_1` 草稿待审，未审批无任何投递 |
| 5 | `Actually, make it 1,000. Can you offer 3% off and ship by Friday?` | 数量更正 1000（证据链 M3 替代 M1）；Q1 `SUPERSEDED`、旧提醒取消；阶段 `NEGOTIATING`；阻断 `DISCOUNT_PENDING, DATE_AMBIGUOUS, DELIVERY_PENDING, STOCK_UNVERIFIED`；内部试算 **USD 3,880.00** 不可对外 |
| 6 | alice 接管；提交 3% 折扣确认；manager_a 批准 | 人工接管（`HUMAN`）停止自动对话与旧草稿；原价 4,000.00、折扣 120.00、折后 3,880.00 仍 `public_price_allowed=false`（交期/库存未核实） |
| 7 | 明确周五=发货（2026-01-09）、录入库存 NB-01 与交期确认凭据（alice 有库存确认权限）→ 重新审批 Q2 → 当前接管人投递 | Q2 绑定最新需求与确认范围；`blockers=[]`；Q2 `SENT`；人工模式下不自动创建跟进 |
| 8 | `Please stop contacting me.`（或 `不要再发了`） | 联系人 `do_not_contact=true`；会话 `BLOCKED`；所有 PENDING 任务/草稿/QUEUED 发件取消；解除接管仍 `BLOCKED`；重复来信不能绕过 |

隔离实跑：`python -m app demo --scenario main --isolated`（输出见 [docs/STATUS.md](docs/STATUS.md)）。

---

## 6. 项目结构

```text
trade-agent/
  app/
    __main__.py        # CLI：doctor/migrate/seed/serve/worker/demo/eval/smoke/backup/restore/trace/reset
    config.py context.py db.py models.py errors.py utils.py dbutil.py seed.py
    scenarios.py       # 服务层可复现演示剧本（isolated 使用独立临时库与时钟）
    eval_runner.py cli_eval.py cli_demo.py cli_smoke.py
    domain/            # requirements.py（字段合并/冲突/评分/人工锁）、quote_policy.py（纯函数报价引擎）
    agent/             # schema.py(Pydantic) validator.py rules.py prompts.py model_client.py
                       # budget.py tools.py knowledge.py
    adapters/          # clock.py(系统/演示时钟)、stock.py(只读库存模拟)、channel.py(本地 sink 四模式)
    services/          # inbound.py pipeline.py extraction.py quotes.py confirmations.py drafts.py
                       # outbound.py followups.py handoffs.py kb_service.py metrics.py jobs.py common.py
    worker/runner.py   # 原子认领、租约回收、重试/失败、心跳、drain
    api/               # app.py(工厂/中间件/异常)、routes.py(全部 /api/v1)、deps.py(auth/租户隔离)、serializers.py
    telemetry/logging.py  # 结构化 JSON 日志（禁止正文/邮箱/密钥）
    web/               # templates/index.html、static/app.css、static/app.js（Jinja2 + 本地静态 JS/CSS）
  migrations/          # Alembic（0001_initial：全量表结构，可 downgrade 到 base）
  config/              # policy_a_v1.json（策略文档副本）、model_pricing.json（live 模式价格配置）
  fixtures/            # trade_demo.json（租户/用户/产品/价格表/知识/经验）、model_replays.json（演示回放样例）
  evals/               # cases.jsonl / expected.jsonl（分离）/ replay_fixtures.json / baseline_*.json
  tests/               # 48 个 pytest 用例（unit/integration/e2e/contract/并发）
  scripts/             # build_evals.py、ui_smoke.py、perf_100.py
  docs/                # STATUS、ARCHITECTURE、RUNBOOK、DEMO、TESTING、EVALUATION、PERF、LIMITATIONS、openapi.json、screenshots/
  Dockerfile compose.yaml .env.example alembic.ini pyproject.toml
```

---

## 7. 验证摘要（真实运行结果）

| 验证 | 结果 | 证据 |
|---|---|---|
| pytest 自动化测试 | **48 passed, 0 failed**（约 1 分钟） | [docs/TESTING.md](docs/TESTING.md)、`var/reports/test_report.txt` |
| 评测集（rules） | **76/76 通过**；字段准确率 100%（标注字段）/ 动作命中 100% / 高意向召回 100%；holdout 10/10 | [docs/EVALUATION.md](docs/EVALUATION.md)、`docs/reports/eval_rules_report.md` |
| 评测集（replay） | **76/76 通过**（验证编排/校验/故障降级，**不代表真实模型准确率**） | `docs/reports/eval_replay_report.md` |
| 隔离主线剧本 | `main` / `unknown_delivery` / `no_receipt` 全部通过 | [docs/STATUS.md](docs/STATUS.md) |
| HTTP 冒烟（真实服务 + worker） | **20/20 检查通过** | `python -m app smoke`（见 DEMO.md） |
| 浏览器走查（Edge headless，1440×900 与 390×844） | 通过；桌面/移动端无横向溢出（0px）、无页面错误；9 张截图 | `docs/screenshots/` |
| 离线压测（100 条消息、并发 5） | 失败率 0%；P50 796ms / P95 **1114ms**（目标 ≤2s）；最长任务 1562ms；1.9s 完成 100 条 | [docs/PERF.md](docs/PERF.md) |
| 备份/恢复/迁移升级回滚 | T34 覆盖：全新库迁移、seed 两次幂等、在线备份、独立路径恢复后数据一致、downgrade/upgrade | tests/test_m5_ops.py |
| Docker Compose（web + worker + 迁移任务） | 镜像/编排构建成功；容器化 `ready` 正常；容器化 smoke **20/20 通过** | `docker compose up -d --build` + `smoke`（见 STATUS） |

---

## 8. 常见错误与排查

| 现象 | 原因/处理 |
|---|---|
| `doctor` 提示 `database_migrations` 未 OK | 运行下一条命令 `python -m app migrate`，再 `python -m app seed --dataset trade_demo` |
| 端口 8080 被占用 | `python -m app serve --port 8081` 或释放端口；`doctor --json` 的 `port` 检查会提示 |
| 注入来信后一直“待处理” | 使用 `serve` 默认的内嵌 worker，或另开终端运行 `python -m app worker`；`/api/v1/health/ready` 的 `checks.worker` 可看心跳 |
| 页面点“投递到模拟箱”提示需先批准 | 草稿必须先“批准草稿”；草稿编辑会撤销旧批准（这是有意行为） |
| 创建报价按钮禁用/422 | 看报价卡的阻断项与原因：字段缺失、MOQ/整箱、条款不支持、折扣未批、交期/库存未确认等；按钮旁始终有原因文字 |
| `401 UNAUTHENTICATED` | 演示会话 24h 过期；刷新页面重新点选身份 |
| `409 STALE_VERSION` / `CONTENT_HASH_MISMATCH` | 数据已被其他操作更新；界面会保留未提交文本并提示刷新比较 |
| `409 IDEMPOTENCY_CONFLICT` | 同一 `Idempotency-Key` 被用于不同载荷；换新 key |
| `503` / 任务 `FAILED` | 查看 `GET /api/v1/jobs/{id}` 的 `last_error`，用 `python -m app trace --trace-id ...` 定位 |
| Docker 构建失败 | 确认 Docker Desktop 已启动且可拉取 `python:3.12-slim` / PyPI；若受限请使用原生虚拟环境（功能等价） |

---

## 9. 已知限制（请先读）

- **真实模型未联调**：`live` 模式仅用本地 OpenAI 兼容协议桩验证请求体、鉴权头、超时、重试、usage 与费用估算；没有可用密钥/预算，未产生任何真实模型准确率数据。评测门槛（字段 ≥95%、动作 ≥90%、高意向召回 ≥90%）是目标值，规则与回放结果不能替代真实模型结果。
- **真实渠道/ERP 未接入**：只有本地模拟渠道 `sink_receipts` 与只读库存模拟；真实邮件/WhatsApp/ERP 需实现同一适配器接口并补签名校验、账号映射、回执语义。
- **PostgreSQL**：SQLAlchemy 模型与 Alembic 兼容 Postgres，但任务认领等 SQLite 原子语句（`BEGIN IMMEDIATE`、`ON CONFLICT` 等）在 PostgreSQL 下未实测。
- **操作系统**：Windows 11 + Python 3.13 全程实测；Linux/macOS 命令已给出但未在本机实测；Docker 实测状态见 STATUS。
- 规则抽取器只承诺覆盖文档约定样本及常见变体，不冒充通用自然语言理解；模糊输入会澄清或转人工。

详见 [docs/LIMITATIONS.md](docs/LIMITATIONS.md) 与 [docs/STATUS.md](docs/STATUS.md)。

---

## 10. 文档索引

- [docs/STATUS.md](docs/STATUS.md) — 当前里程碑、完成证据、问题与下一条命令
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 事务边界、状态机、权限、工具注册、模型上下文、报价依赖
- [docs/RUNBOOK.md](docs/RUNBOOK.md) — 失败定位、重试与对账、备份恢复、降级、发布演练与回滚
- [docs/DEMO.md](docs/DEMO.md) — 五分钟演示逐字稿、界面位置、输入、预期结果、复位方法
- [docs/TESTING.md](docs/TESTING.md) — T01–T36 测试矩阵映射与实跑记录
- [docs/EVALUATION.md](docs/EVALUATION.md) — 评测集设计、对照基线、失败分析与门槛
- [docs/PERF.md](docs/PERF.md) — 压测条件与结果
- [docs/LIMITATIONS.md](docs/LIMITATIONS.md) — 未实测项、依赖与继续验证命令
- [docs/openapi.json](docs/openapi.json) — OpenAPI 3 快照


---

## v2 生产环境升级（2026-12）

在保留 v1 全部业务规则、v1 API 与 48 条回归测试的基础上增量升级：

- 文档入口：**`release-report.md`（放行评估）**、`docs/STATUS.md`（M0–M6 状态）、`docs/BASELINE.md`（基线审计）、`docs/ARCHITECTURE_V2.md`、`docs/RUNBOOK_V2.md`、`docs/DEPLOYMENT.md`、`docs/TENANT_ONBOARDING.md`、`docs/LIMITATIONS_V2.md`、`docs/openapi.json`。
- 新增：PostgreSQL 16+pgvector + 38 表 FORCE RLS + 运行角色 `trade_app`（迁移 `0002_v2_prod`/`0003_v2_worker`）；OIDC 授权码+PKCE 会话；Graph 邮箱参考适配器 + 投递状态机（ACCEPTED≠SENT、Sent Items 唯一副本核验、对账不重发）；Celery+Redis 通知 + DB 租约/代次守卫；LangGraph 审批图与检查点；只读 MCP 桥；FTS+pgvector 混合检索；ERP 只读适配器；按租户预算账本；`/api/v2/*` 与 SSE；Next.js 工作台 `apps/web`；Prometheus/OTel/Grafana；Helm chart；CI 与 `scripts/v2_ops.py`（Make 等价）。
- 本地复现：见 `docs/DEPLOYMENT.md`；测试证据：`docs/reports/test_v1_full.txt`（48 passed）、`docs/reports/test_v2.txt`（22 passed）、`docs/reports/eval_*_report.md`（76/76）、`docs/reports/ui_v2_smoke.json`、`docs/screenshots_v2/`。
- **当前最高放行级别 G0（本地集成）**；真实服务、预发布与生产放行项见 `release-report.md` 与 `docs/LIMITATIONS_V2.md`。
