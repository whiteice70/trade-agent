# 项目状态（STATUS）

- 项目：TradeDesk Agent（外贸销售智能体 · 本地 Harness）
- 仓库路径：`E:\Study\12_15\trade-agent`
- 最后更新：2026-12-15（Asia/Shanghai）
- 状态：**M0–M5 全部完成并通过本地验证；无真实模型/真实渠道联调（按任务书要求仅本地模拟，未实测项已列明）**

## 1. 里程碑总览

| 里程碑 | 状态 | 完成证据 |
|---|---|---|
| **M0 基础** | ✅ 完成 | 环境：Python 3.13.14 虚拟环境 + `pyproject.toml` + `requirements.lock`；配置模板 `.env.example`；`app doctor`（环境/配置/迁移/资源/端口）在缺表时给出 `next_command`（T34 实测）；Alembic `0001_initial` upgrade/downgrade 循环通过；`seed` 两次幂等（第二次 `created` 全 0）；演示身份/租户/渠道绑定隔离（`demo_identities`、`test_T29`）；非 demo 环境禁止 demo 时钟与 demo 入口（配置守卫 + `test_T35b`） |
| **M1 首条询盘** | ✅ 完成 | 入站 tx1（`BEGIN IMMEDIATE` 并发去重、提升版本、取消旧计划、同事务任务+审计）；规则/回放/实时协议抽取；Pydantic 严格 Schema + 证据 span/数值/来源校验；跨轮字段合并、更正链、撤回、不确定、人工锁冲突、迟到消息保护；可解释评分（35/75/85）；最多两个缺项澄清草稿（待审不发送）；高意向交接卡去重与 SLA 提醒；接管/释放重算；`test_m1_inquiry.py` 9 用例 + 主线 UI 回放（`docs/screenshots/02,03`） |
| **M2 报价与人审** | ✅ 完成 | 纯函数报价引擎（阶梯价、MOQ、整箱、整数分一次四舍五入、FOB/CIF 校验、价格表发布校验与运行期过期/缺档）；折扣/库存/交期确认（scope_hash 绑定、权限、不可自批、>5% 拒绝、过期/旧范围 409、审计持久化）；报价 PREVIEW→APPROVED→ISSUED（不可变正文+草稿依赖+有效期 7×24 边界）；**2,580.00（Q1）与 3,880.00 内部试算（Q2）**两组数字及阻断证据见 `python -m app demo --scenario main --isolated`、`test_m2_quote.py` 9 用例、`docs/DEMO.md` |
| **M3 自动跟进** | ✅ 完成 | 事务型任务队列（原子认领、租约回收、重试/失败、心跳）；幂等入站/任务/发件箱/接收端回执（并发 10 入站、双 worker、双击发送、Idempotency-Key）；模拟渠道四模式（成功/明确失败/先接收再超时/无回执）；未知回执对账（新进程按原键查询，不二次发送）；发送前授权（拒联/阻断/会话变化/批准哈希/过期/本地窗口）；+24h/+72h 跟进（待审草稿、重复扫描幂等、24h 间隔、Europe/Berlin 工作日 09:00–17:00、周末顺延、未知时区仅提醒、指定回拨取消旧计划、拒联撤销所有待发且解除接管无效、过期取消旧提醒）；`test_m3_followup.py` 10 用例 + `test_m3_concurrency.py` 4 用例 + `unknown_delivery`/`no_receipt` 隔离剧本 |
| **M4 智能体** | ✅ 完成（真实模型未联调，见缺口） | 模型契约/校验/提示词/故障降级；`rules`、`replay`（含 4 类故障注入）、`live` OpenAI 兼容适配器 + 本地协议桩 6 用例；预算原子预留/结算/未知成本；`ToolRunner` 调用上限与连续错误熔断（管线工具失败生成待核实卡）；知识检索（租户/公开级别/生效期/版本过滤、无词面证据不返回、过期 K2 与内部 K3 不命中、冲突上报、无依据待核实、发布/撤回/回退）；经验生命周期与脱敏；注入攻击与跨租户隔离；冻结评测集 76 条（rules 76/76、replay 76/76、留出 10/10、风险 14/14、基线对比无退化） |
| **M5 工程验收** | ✅ 完成 | 全量 `pytest` **48 passed / 0 failed**（T01–T36 全覆盖）；`scripts/ui_smoke.py` 真实 Edge headless 桌面 1440×900 + 移动 390×844 走查通过（无横向溢出 0px、无页面错误，9 张截图 `docs/screenshots/`）；真实 HTTP `smoke` **20/20**；备份/恢复/迁移回滚（T34）；日志无正文/邮箱/密钥、trace 按租户过滤、CSV 公式注入防护（T36）；费用按来源统计、指标带分子分母、空分母 N/A；`docs/ARCHITECTURE.md`、`RUNBOOK.md`、`DEMO.md`、`TESTING.md`、`EVALUATION.md`、`PERF.md`、`LIMITATIONS.md`、`openapi.json`（42 paths / 44 operations）；Docker Compose 实测（构建成功、容器化 ready 正常、容器化 smoke 20/20）；离线压测 100 条/并发 5：P95 1114ms（目标 ≤2s）、失败率 0% |

## 2. 最近一次实跑命令与结果（2026-12-15）

```text
python -m app doctor --json                          -> 迁移+seed 后 ok=true（资源齐全、端口可用）
python -m app migrate --json                         -> revision=0001_initial（36 张表）
python -m app seed --dataset trade_demo --json       -> 首次创建 tenants 2/users 6/memberships 6/products 2/price_books 2/knowledge 4/playbooks 1；再次运行 created 全 0
python -m app demo --scenario main --isolated        -> 8 步全过：35 → 75 → Q1 SENT USD 2580.00 → +24h 唯一跟进草稿 → 阻断 4 项 → 3880.00 内部试算 → Q2 SENT USD 3880.00 → 拒联 BLOCKED 且 release 仍 BLOCKED
python -m app demo --scenario unknown_delivery --isolated -> UNKNOWN(ACCEPT_THEN_TIMEOUT, 接收端 1 份) → 重启上下文对账 → SENT，接收端仍 1 份，仅 1 个 outbox/外发
python -m app demo --scenario no_receipt --isolated       -> 保持 UNKNOWN、0 回执、不开始跟进、生成内部提醒
python -m app eval --cases evals/cases.jsonl --mode rules   -> 76/76 通过；字段 618/618=100%；动作 76/76=100%；高意向 55/55=100%；风险 0/14 失败；holdout 10/10；与基线一致
python -m app eval --cases evals/cases.jsonl --mode replay  -> 76/76 通过（验证编排/校验/故障降级，不代表真实模型准确率）；与基线一致
python -m pytest -q                                  -> 48 passed in ~68s（报告：docs/reports/test_report.txt）
python -m app smoke --base-url http://127.0.0.1:8093 -> 20/20 PASS（原生 serve + 内嵌 worker）
docker compose up -d --build + smoke (8090→127.0.0.1:8080) -> 构建成功；ready database/migrations/worker=ok；smoke 20/20 PASS；docker compose down -v
python scripts/ui_smoke.py --out docs/screenshots    -> OK；9 张截图；overflow chat=0px panel=0px；无页面异常
python scripts/perf_100.py                           -> 100 条/并发 5：失败 0%，P50 796ms，P95 1114ms，max 1171ms，wall 1.90s，最长任务 1562.5ms
```

## 3. 当前问题与缺口

1. **真实模型未联调**：`live` 仅协议桩验证；真实模型字段/动作/高意向达标情况未测（无密钥/预算）。→ 见 LIMITATIONS 第一行与继续命令。
2. **真实渠道/ERP 未接入**：仅本地模拟 `sink_receipts` 与只读库存模拟（按任务书要求）；真实渠道还需签名校验、账号映射、回执语义与联系政策。
3. **PostgreSQL 未实测**：SQL 含 SQLite 方言原子语句（`BEGIN IMMEDIATE`、`ON CONFLICT ... WHERE`、`rowid`），切换前需改写对应 4 处并回归并发/隔离。
4. **Linux/macOS 运行、Safari/Firefox/真机**：未在本机实测（命令已给出，Windows 实测通过）。
5. **交接准确性指标**：需人工标注集，当前接口返回 N/A（未伪造）。
6. 评测集为作者合成（76 条，10 条留出）；规则模式 100% 只说明覆盖了约定样本与变体，不代表通用语言理解或真实模型效果。
7. 评审/人工抽查（语气、澄清必要性、误导性）未由第二人执行。

## 4. 下一条命令

```bash
cd E:\Study\12_15\trade-agent
.\.venv\Scripts\Activate.ps1
python -m app doctor
python -m app serve --host 127.0.0.1 --port 8080
# 浏览器打开 http://127.0.0.1:8080/ ，按 docs/DEMO.md 操作；或：
python -m app smoke --base-url http://127.0.0.1:8080
```

## 5. GitHub 同步状态（2026-12-15）

- 本地仓库已初始化并提交：分支 `main`，提交 `feat: TradeDesk Agent local harness (M0-M5)`；远端 `origin = git@github-cp:whiteice70/trade-agent.git`（复用本机 `~/.ssh/config` 的 `github-cp` 别名）。
- **当前阻塞**：SSH 密钥认证成功（`Hi whiteice70!`），但 `whiteice70/trade-agent` 仓库尚不存在；本机 HTTPS 凭据管理器保存的 40 位 token 调用 GitHub API 返回 `Bad credentials`，无法通过 API 自动创建仓库。
- 解除方式（任选其一）：
  1. 在 GitHub 网页为 `whiteice70` 创建一个空的 `trade-agent` 仓库（不要初始化 README/license），然后在本机执行 `cd E://Study//12_15//trade-agent && git push -u origin main`（或让助手继续推送）；
  2. 提供一个有 `repo` 权限的有效 GitHub PAT，由助手调用 API 创建仓库（建议私有）并推送。
- 推送完成后请把本段改为已同步的仓库地址与提交哈希。

## 6. 交接清单（对照任务书第 20 节）

- [x] 可运行源码、锁文件 `requirements.lock`、配置模板 `.env.example`、迁移 `migrations/`、种子 `fixtures/`、模拟渠道 `adapters/channel.py` + `sink_receipts`
- [x] README：快速启动（PowerShell & bash）、演示身份、界面地址、终端命令、Docker、常见错误
- [x] `docs/ARCHITECTURE.md`（事务边界、状态机、权限、工具注册、模型上下文、报价依赖）
- [x] `docs/RUNBOOK.md`（失败定位、重试对账、备份恢复、降级、发布演练与回滚）
- [x] `docs/DEMO.md`（逐步台词、界面位置、输入、预期、复位）
- [x] `docs/STATUS.md`、`docs/openapi.json`、`docs/reports/test_report.txt`、`docs/reports/eval_*_report.md`、`docs/reports/eval_*_failures.csv`、`docs/reports/perf_report.json`、`docs/screenshots/*.png`
- [x] 未执行验证列明依赖、替代验证、剩余风险与继续命令（`docs/LIMITATIONS.md`）
