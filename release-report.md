# TradeDesk Agent v2 · 生产环境升级交付与放行评估（release-report）

生成日期：2026-12-15 · 代码版本：见 `git rev-parse HEAD`（本地提交后推送 `whiteice70/trade-agent`）· 迁移版本：`0003_v2_worker`（head）

## 1. 当前最高放行级别与范围

**最高放行级别：G0 本地集成（仅本地模拟渠道 / 本地协议替身 / 隔离数据库）。未达到 G1 隔离预发布，更未达到 G2–G5。**

- 允许：在本地隔离环境（回环端口、虚构数据、本地协议桩 OIDC / Graph / ERP）运行全部自动化测试、工作台演示、恢复演练与压测 smoke。
- 允许动作：登录演示身份或本地 OIDC 替身、读取/注入演示来信、人审报价、模拟渠道投递、查看回执与对账（本地）。
- **禁止动作**：任何真实企业邮箱、真实客户、真实模型、真实发信、生产/预发布发布、跨企业数据导入。`production`/`staging` 启动守卫会在演示路由、默认凭据、SQLite、无人工审批外发、无白名单外发等情况下拒绝启动（P05）。
- 仍缺少的企业信息：真实 IdP/租户域名与成员清单、Microsoft 365 邮箱授权与受控邮箱、真实 ERP 契约与时效、企业 SLA/容量基线、真实模型密钥与费率、试点收件人白名单、值班人与停发责任人。

## 2. 版本与可回退信息

| 项 | 值 |
|---|---|
| 依赖锁 | Python `requirements.lock`（FastAPI 0.115.12、SQLAlchemy 2.1.10、Alembic 1.20.1、psycopg 3.3.10、Celery 5.7.0、redis 8.2.1、LangGraph 1.3.3、mcp 2.3.0、pgvector 0.5.1 等）；前端 `apps/web/package-lock.json`（Next 15.5.4 / React 19.1.1，`npm ci`） |
| 镜像 | **未构建/未推送**；`Dockerfile`、`Dockerfile.web`、`ops/compose/docker-compose.integration.yml` 已提供并通过 `docker compose config`；镜像摘要待 CI 构建后记录 |
| 数据库迁移 | `alembic upgrade head` → `0003_v2_worker`；回退：`alembic downgrade 0002_v2_prod` / 代码回退到上一提交；v1 SQLite 库不被 v2 原地改写（迁移工具只读快照，见 §5） |
| 生产开关 | 默认安全：`OUTBOUND_ENABLED=false`、`REQUIRE_HUMAN_APPROVAL=true`、`FOLLOWUP_ANCHOR=sent`、`ALLOW_EXTERNAL_MODEL=false`、`ENABLE_MCP_READONLY=false`、`DEMO_ROUTES_ENABLED=false`、`AUTH_MODE=oidc`；示例 `ops/helm/trade-agent/values-production.yaml` |
| 回退 | 关闭外发授权（租户停发）→ 保存日志/在途清单 → 对账 → 回滚功能开关或兼容镜像 → 校验拒联与数据；**回滚容器不能撤回已发出邮件** |

## 3. 测试证据索引（本地 / 预发布 / 真实分开统计）

| 层级 | 用例 | 结果 | 证据 |
|---|---|---|---|
| L 本地 | 附录 T01–T36（v1 API + SQLite 回归；新增 T35b 改为验证 v2 生产守卫） | **48 passed / 0 failed**（`docs/reports/test_v1_full.txt`） | `pytest -q` |
| L 本地（PostgreSQL 16 + pgvector + Redis 7） | P01–P19、P20/P23/P24 本地部分（22 项） | **22 passed / 0 failed** | `docs/reports/test_v2.txt` |
| L 本地 | 固定评测集 76 条：rules 76/76、replay 76/76，字段 618/618=100%，无基线退化 | 通过 | `docs/reports/eval_*_report.md`、`eval_*_results.json` |
| L 本地 | 浏览器走查（Edge headless，真实 Next.js 构建 + API）：主线 2,580.00/30 箱、草稿并发编辑 409 保留本地文本、投递 SENT 证据、移动端 390×844 三标签、横向溢出 0、无页面异常 | 通过（8 张截图） | `docs/reports/ui_v2_smoke.json`、`docs/screenshots_v2/` |
| L 本地 | 压测 smoke（30s@5/s+20 突发=170 条，SQLite 单实例） | 入站落库 P95 **225ms ≤ 500ms**；来信到可见下一步 P95 **29.2s > 15s（未达标，见限制）** | `docs/reports/load_test.json` |
| L 本地 | 恢复演练（逻辑 `pg_dump`/`pg_restore` 到独立库） | 51 表行数/关键安全行一致；实测 RTO 1.82s、单次备份 RPO 17.4s（**仅逻辑备份，不等于连续归档**） | `docs/reports/restore_drill.json` |
| L 本地 | Helm：`helm lint` + `helm template` staging/production | 通过（12 资源） | 见 STATUS §M6 |
| S 预发布 | P03/P04/P05/P17/P19/P20/P23/P24 的 S 级环境验证、P21 滚动升级、P22 正式备份恢复 | **未执行**（无预发布基础设施） | — |
| R 真实 | P06–P09、P18、P24 的真实 Graph/ERP/OIDC/模型与白名单投递 | **未执行**（无企业授权/凭据） | 见 `docs/LIMITATIONS.md` |

> `pytest tests/v2` 覆盖：P01–P19 全部，P20（SSE 游标/重连/resync/无正文/租户隔离/409 不覆盖）与 P23（指标/追踪/日志脱敏、80% 预算告警）、P24（白名单阻断 + 租户停发/恢复不重发）的 **L 级**部分。P21/P22 的预发布演练未执行。

## 4. 业务与安全证据摘要

- **报价审批**：600 只 × USD 4.30 = **USD 2,580.00**（30 箱，FOB Ningbo），7×24 有效期；人审草稿编辑保留 Q 号/SKU/金额/币种/有效期等保护事实，并发 409 保留本地文本。
- **投递状态机**：`QUEUED→SUBMITTING→ACCEPTED→SENT/DELIVERED`（异常 `UNKNOWN/BOUNCED/FAILED/CANCELLED`）。202 仅 ACCEPTED、无 sent/delivered 时间、无跟进（P08）；Sent Items 唯一副本（`x-trade-operation-id`）核验后才 SENT 并生成恰好一组 +24h/+72h 候选跟进（P09）；迟到的退信取消提醒且不降级已确认状态（P09）；崩溃后只对账不重发，接收端仅一次（P10）；Redis 丢失通知按库扫描恢复（P11）；租约接管后旧进程写回被 generation 守卫回滚（P12）；双 dispatcher 不重复（P13）。
- **身份与隔离**：OIDC 授权码 + PKCE + JWKS + nonce/state/audience 校验，服务端会话 Cookie（HttpOnly/SameSite/Lax、CSRF、可轮换与撤销）+ 回渠道登出；成员停用后详情/导出/SSE/已排队投递全部受阻（P04）；`trade_app` 非超级用户非 BYPASSRLS，38 张表 FORCE RLS，缺失租户上下文读 0 行、跨租户写入被 WITH CHECK 拒绝（P03/P05）。
- **迁移**：只读快照 + 哈希；`migrate()` 崩溃中断后可恢复、孤立坏行隔离并报告、重复执行零新增；导入任务全部 QUARANTINED，模拟 SENT 不视为真实 SENT，外发保持关闭（P01/P02）。
- **智能体**：伪造证据/越权建议被校验器拒绝并记录（P15）；LangGraph 在人工等待点落检查点，恢复时按“人工所见”核对 revision/inbound_seq/hash，改量后旧批准 `STALE_APPROVAL`（P14）；MCP 只读桥真实 stdio 往返，租户仅来自签名令牌，未知参数/未知工具/超时/错签均拒绝（P16）；混合检索（FTS+pgvector+RRF）撤回立即失效、向量故障降级关键词（P17）；ERP 四态且从不承诺发货（P18）；预算并发只放行额度内预留、超时费用 UNKNOWN 待核对（P19）。
- **脱敏**：`/metrics`、OTel span 属性、结构化日志均无客户正文/邮箱/密钥/租户 slug（P23）；SSE 仅推引用与版本（P20）。

## 5. 迁移差异、压测环境、监控与值班

- **迁移差异**：v1 演示库为虚构数据，**不迁入生产**；工具 `app/migration_tool.py` 仅对隔离 PG 演练。正式切换按任务书 §3.2 短维护窗口执行并逐项核对（脚本输出 `migration_report.json`，含每表 source/inserted/skipped/errors、金额与正文哈希、拒联/接管、孤儿与重复键、隔离任务）。
- **压测环境**：Windows 本机单进程 API + SQLite WAL + 内嵌 worker + rules 模式；**不是** S 级容量验收。已知问题：来信到可见下一步 P95 29s 不达标（串行 worker + 轮询），需在 PG + Celery 多 worker + 多租户环境实测后再定标。
- **监控**：`/metrics`（Prometheus 低基数计数/直方图）、OTel OTLP（`TRACING_ENABLED`）、Prometheus 规则 `ops/observability/alerts.yml`、Grafana 4 页 `ops/observability/grafana/dashboards/`；告警路由与测试接收端未配置（未验证）。
- **值班/回退**：`docs/RUNBOOK.md` 与 `ops/runbooks/`（停发/邮箱重连/恢复/值班）。停发：租户管理员带原因调用 `POST /api/v2/tenants/current/pause-outbound`；恢复需 `confirm=true` 且不自动重发历史积压。

## 6. 租户上线登记表（模板，见 `docs/TENANT_ONBOARDING.md`）

负责人 / 实际邮箱服务与授权范围 / 商品与政策版本 / 折扣权限 / 不可披露字段 / 数据保留周期 / 客户联系窗口 / 模型预算 / 试点收件人白名单 / 停发责任人 —— **未填写时外发保持关闭（`OUTBOUND_ENABLED=false`、空 allowlist 阻断）**。

## 7. 结论与下一步

G0 达成：本地 L 级自动化覆盖 T01–T36 与 P01–P20、P23/P24 的本地部分全部通过，静态守卫与 Helm 模板通过。进入 G1 前必须：① 在隔离预发布用 PostgreSQL + Redis + Celery + Next.js 完成 P21 滚动升级/回滚、P22 正式备份恢复与完整容量测试（15min@5/s、50 会话、10 租户）；② 修复/复测来信到可见下一步 P95 不达标；③ 完成真实 IdP、受控测试邮箱、ERP、模型授权的 R 级验证与业务放行签字；④ 镜像构建并记录摘要、启用 CI 必需检查。
