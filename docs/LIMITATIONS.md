# 未实测项、依赖与剩余风险（LIMITATIONS）

| 项目 | 状态 | 依赖 / 原因 | 当前替代验证 | 剩余风险 | 继续验证命令 |
|---|---|---|---|---|---|
| 真实文本模型（live）效果与准确率 | **未实测** | 无获准的真实模型密钥、base URL 与预算；默认 `EXTERNAL_CALLS_ENABLED=false`、`MAX_EXTERNAL_COST_USD_PER_DAY=0` | `tests/test_m4_live_stub.py` 用本地 OpenAI 兼容协议桩验证：请求体/模型/`response_format`/Bearer 鉴权、usage 与费用估算、无效 JSON 修复 1 次、超时→未知成本并降级、401 不重试、5xx 有界重试、预算 0/未知单价不调用；`rules`/`replay` 评测 76/76（不代表真实模型准确率） | 真实模型的抽取质量、中文/噪声鲁棒性、幻觉与成本未知；协议桩不刻画真实模型行为 | 在 `.env` 配置 `MODEL_MODE=live MODEL_BASE_URL=... MODEL_NAME=... MODEL_API_KEY=... EXTERNAL_CALLS_ENABLED=true MAX_EXTERNAL_COST_USD_PER_DAY=<正数>` 并在 `config/model_pricing.json` 登记该模型单价与获准后，运行 `python -m app eval --cases evals/cases.jsonl --mode live`（每条重复 3 次），对比 `evals/baseline_rules.json` |
| 真实邮件/WhatsApp 等渠道 | **未接入**（仅边界与适配器） | 无授权账号、签名/回执协议未提供；规则禁止联系真实客户 | 本地 `sink_receipts` 四模式（成功/明确失败/先接收再超时/无回执）+ 幂等键 + 对账 + 未知状态；`unknown_delivery`/`no_receipt` 隔离剧本 | 真实投递语义（退信、投诉、撤回、速率限制）与本地模拟不同 | 为新渠道实现 `adapters/channel.py` 同接口（发送 + 按 key 查询回执 + 签名验证），增加契约测试后再启用；`python -m app demo --scenario unknown_delivery --isolated` 作为回归 |
| 真实库存/ERP | **未接入** | 无 WMS/ERP 接口与凭据 | `adapters/stock.py` 五种只读模式（available/out_of_stock/unknown/timeout/unavailable），超时/未知不承诺；确认必须人工带证据且有效期；`/api/v1/demo/adapters/stock-mode` 可模拟故障 | 真实库存读数的延迟/一致性、仓库映射 | 替换 `adapters/stock.py::get_stock` 为真实只读客户端，保留"读数≠承诺"；补集成契约测试 |
| PostgreSQL 运行路径 | **未实测** | 本机演示与测试均用 SQLite；部分 SQL 使用 SQLite 特性（`BEGIN IMMEDIATE`、`ON CONFLICT ... WHERE`、`rowid` 顺序、JSON 过滤在测试辅助） | SQLAlchemy 2 模型/Alembic 迁移按可移植方式编写；SQLite WAL + 条件更新完成并发验证 | 需替换/调整部分方言 SQL（入站立即锁、任务认领、预算 upsert、rowid 排序）并做并发/隔离回归 | 起本地 PostgreSQL 后设置 `DATABASE_URL=postgresql+psycopg://...`，调整 `inbound.py/jobs.py/budget.py/eval_runner.py` 的方言语句并跑 `pytest -q` 与 `smoke` |
| Docker 镜像构建/运行 | **已实测（Linux 容器，Docker Desktop 29.7.2）** | 仅本机 Docker Desktop 验证；未在其它容器运行时/远程 Registry 验证 | `docker compose up -d --build` 成功；`ready` 的 database/migrations/worker 均 ok；容器化 `smoke` 20/20 通过（web + worker 共享卷）；随后 `docker compose down -v` 清理 | Windows 绑定挂载、多节点/跨主机 SQLite 锁、镜像体积优化未验证 | `docker compose up -d --build`；`python -m app smoke --base-url http://127.0.0.1:8080`；`docker compose down -v` |
| Linux / macOS 运行 | **未实测**（仅提供命令） | 当前机器为 Windows 11 | Windows 上全部测试/评测/浏览器走查通过；跨平台代码避免 Windows 专有 API（脚本仅 `scripts/ui_smoke.py` 的 Edge 路径探测包含跨平台候选） | shell 差异、路径/信号、字体渲染 | 在 macOS/Linux 按 README 执行 `pytest -q`、`demo --scenario main --isolated`、`smoke` |
| 其他浏览器/真机移动端 | 未实测 | 仅本机 Edge headless（Chromium） | 1440×900 与 390×844 视口模拟走查 + 截图（无横向溢出、无页面异常） | Safari/Firefox 兼容性、真机触控/软键盘 | 用 Playwright/Selenium 在目标浏览器复跑 `scripts/ui_smoke.py` 同等步骤 |
| 语义模型评测门槛（字段≥95%/动作≥90%/高意向召回≥90%，3 次波动） | **未实测** | 依赖真实模型（同上） | 仅规则/回放 100%（76 条冻结合成集，含 10 条留出） | 不得宣称达成真实模型目标 | 同第一行 |
| 人工标注集与交接准确性指标 | 未开展 | 需双人标注高意向样本 | 指标接口对无标注数据返回 N/A（不伪造） | 真实交接准确性未知 | 标注 ≥50 条样本后扩展 `services/metrics.py` 计算 precision/recall 并展示样本数 |
| 真实成本/计费核对 | 未实测 | 无付费账号 | live 协议桩按 `config/model_pricing.json` 估算并记录 `estimated`；超时记 `unknown` 不记 0；预算预留原子化并单测 | 真实账单与估算偏差、汇率/计价单位差异 | 接入后对比 `usage` 表与账单，校准价格配置版本 |
| 生产级密钥管理/多实例部署/HA | 未实现（超出本地预演范围） | 任务书仅要求本地预演，禁止公开部署/真实外呼 | 令牌随机、Cookie HttpOnly/SameSite、CSRF double-submit、演示开关非 demo 拒绝启动 | 生产需接入 IdP、密钥托管、TLS、反向代理、限流 | 上线前单独设计评审；不要把本地预演标注为生产上线 |

**原则**：以上未实测项均未写入任何"已通过/已联调"结论；报告中所有数字均来自本机实跑（2026-12-15）。
