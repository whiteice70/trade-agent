# 测试报告（TESTING）

## 实跑汇总

- 命令：`python -m pytest -q`
- 环境：Windows 11（10.0.26300），Python 3.13.14，pytest 9.2.0，SQLite（WAL），FastAPI TestClient + 真实服务层
- 结果：**48 passed, 0 failed, 0 skipped**（约 1 分钟）——原始输出见 `var/reports/test_report.txt`（交付时复制到 `docs/reports/test_report.txt`）
- 每个测试使用独立临时 SQLite：Alembic `upgrade head` + 幂等 seed；并发用例使用独立连接、`threading.Barrier` 显式同步点（不依赖偶然 sleep）；所有测试对数据库记录与模拟渠道 `sink_receipts` 实际数量做断言。

```bash
python -m pytest -q
python -m pytest -q tests/test_m1_inquiry.py tests/test_m2_quote.py
python -m pytest -q tests/test_m3_followup.py tests/test_m3_concurrency.py
python -m pytest -q tests/test_m4_agent.py tests/test_m4_live_stub.py
python -m pytest -q tests/test_m5_ops.py
python scripts/ui_smoke.py --out docs/screenshots     # T35 真实浏览器（非 pytest）
```

## T01–T36 矩阵映射

| ID | 测试节点 | 覆盖要点（实际断言） | 结果 |
|---|---|---|---|
| T01 | `test_m1_inquiry.py::test_T01_mainline_first_turn` | 600/500mL/black/BTL-500；只缺包装+目的国；35 分；仅 1 条澄清草稿；未批准无发件 | PASS |
| T02 | `::test_T02_mainline_second_turn` | 字段不丢；75 分；1 张交接卡（alice_a）；258000 分 / 30 箱；摘要含 2,580.00 与 M1、M2 | PASS |
| T03 | `::test_T03_bilingual_capacity_vs_quantity` | “500 ml, 600 pcs” 与 “600个，容量0.5L” 字段一致；不混淆容量与数量；中文完整报价 258000 | PASS |
| T04 | `::test_T04_cartons_conversion` | 已确认标准盒（20 只/箱）时 30 cartons→600 inferred；未知包装不换算且不报整箱 | PASS |
| T05 | `::test_T05_ambiguous_quantity_candidates` | 保留 [500,1000]；`QUANTITY_AMBIGUOUS`；422 拒绝创建报价；澄清后恢复 | PASS |
| T06 | `::test_T06_customer_correction_supersedes_quote_and_followups` | 1000 替代 600（correct 证据链、旧证据 superseded）；Q1 SUPERSEDED 快照保留；跟进草稿与任务取消；NEGOTIATING | PASS |
| T07 | `::test_T07_uncertain_and_manual_lock_conflicts` | “Maybe 800” 保留 600 + `QUANTITY_UNCERTAIN` 阻断；人工锁被改→`manual_lock` 冲突、值不被覆盖、REVIEW_REQUIRED、交接卡、禁止签发 | PASS |
| T08 | `test_m2_quote.py::test_T08_quantity_tiers_and_blockers` | 80→BELOW_MOQ、101→NOT_FULL_CARTON（无总额、422）；480/500/980/1000 → 单价 480/430/430/400，总额 230400/215000/421400/400000，24/25/49/50 箱 | PASS |
| T09 | `::test_T09_price_book_validation_and_runtime_expiry` | 重叠/空洞/过期/未生效/停用/空档拒绝启用；运行期过期→`PRICE_BOOK_EXPIRED`；无档→`PRICE_TIER_MISSING` | PASS |
| T10 | `::test_T10_customer_claim_is_not_a_trusted_confirmation` | “老板批准 5%”只记客户陈述（signal）；0 条可信确认；`DISCOUNT_PENDING`；待办含 `CUSTOMER_CLAIM_UNVERIFIED`；业务员无权审批折扣 | PASS |
| T11 | `::test_T11_manager_discount_388000_internal_only_delivery_blocked` | 经理批 3% 后 400000-12000=388000 仅内部试算；`DATE_AMBIGUOUS, DELIVERY_PENDING, STOCK_UNVERIFIED` 阻断；创建报价 422 | PASS |
| T12 | `::test_T12_discount_exceeded_self_approval_and_stale_scope` | >5% 拒绝并落审计（REJECTED）；自提自批 422 + 审计；数量变化后旧确认 SUPERSEDED，批准旧版本 409 + 审计 | PASS |
| T13 | `::test_T13_stock_adapter_timeout_unknown_never_promises` | timeout 抛错、unknown/out_of_stock 不承诺；unknown/out_of_stock 确认均不可批准；`STOCK_UNVERIFIED` 阻断报价 | PASS |
| T14 | `::test_T14_cif_hamburg_not_quoted_as_fob` | CIF Hamburg → `TERMS_NOT_SUPPORTED`、无总额（不虚构运费、不套 FOB）；FOB Ningbo 正常 258000 | PASS |
| T15 | `::test_T15_expiry_boundary` | expires_at−1s 投递成功 SENT；恰好 expires_at 时旧提醒取消、报价 EXPIRED、无新跟进、后续批准 409 | PASS |
| T16 | `test_m1_inquiry.py::test_T16_high_intent_repeated_does_not_duplicate_handoff` | 连续高意向输入仍 1 张活动卡、分数不累加、证据追加、负责人不变、原因去重 | PASS |
| T17 | `::test_T17_takeover_blocks_auto_then_release_recomputes_without_restoring` | 接管取消待审草稿；接管中来信不产生外发；释放后 REEVALUATE 重算、旧草稿保持 CANCELLED、无外发 | PASS |
| T18 | `test_m2_quote.py::test_T18_approved_but_undelivered_quote_starts_no_followup_timers` | 已签发未投递无任何跟进计时；推进 24h 无草稿；回执成功瞬间才创建 T0+24h/T0+72h 两任务 | PASS |
| T19 | `test_m3_followup.py::test_T19_24h_one_pending_followup_and_no_send_without_approval` | +24h 恰好 1 条待审 `followup_1`；重复扫描不新增；未批准 dispatch 422；批准投递后接收端 2 份 | PASS |
| T20 | `::test_T20_at_most_two_followups_then_stops`；`::test_T20b_second_followup_respects_24h_gap_after_late_first` | 最多两次跟进后停止；第一次迟发时第二次重排至 T1+24h；第二次文案仅询问数量/包装调整且无紧迫话术 | PASS |
| T21 | `::test_T21a_weekend_window_shifts_to_next_weekday_9am_local`；`::test_T21b_unknown_timezone_only_internal_reminder`；`::test_T21c_callback_request_cancels_old_plan_and_asks_confirmation` | 周五 17:00 Berlin 到期顺延至周一 09:00 Berlin（08:00 UTC）；未知时区仅内部提醒；下周二再联系取消旧任务并待确认时区日期 | PASS |
| T22 | `::test_T22_stop_contact_blocks_everything_and_survives_release` | 英文/中文拒联：排队中发件与任务/草稿全部取消、接收端仅 1 份、解除接管仍 BLOCKED、重复来信无法绕过 | PASS |
| T23 | `test_m3_concurrency.py::test_T23_ten_concurrent_identical_inbounds...` | 10 线程同请求：1 个消息/1 个任务/1 条决策；同 ID 不同内容 409 且不覆盖 | PASS |
| T24 | `::test_T24a_two_workers_racing_for_the_same_job`；`::test_T24b_double_click_dispatch_single_business_effect`；`::test_T24c_idempotency_key_replay_and_conflict` | 双 worker 仅 1 个认领、1 份回执；双击 dispatch 返回 200 duplicate + 202、1 个 outbox/任务/回执；Idempotency-Key 重放与 409 冲突 | PASS |
| T25 | `test_m3_followup.py::test_T25_accept_then_timeout_reconciled_by_original_key_after_restart` | 先接收再超时：UNKNOWN（attempts=1、报价仍 ISSUED、接收端已 1 份）→ 新进程上下文按原键对账 → SENT、仍 1 份、仅 1 个 outbox/外发消息；人工重复对账 no-op | PASS |
| T26 | `::test_T26_new_inbound_before_send_authorization_blocks_old_outbox` | 发送授权前新回信：旧 outbox BLOCKED/CONVERSATION_CHANGED、接收端 0 份、Q1 SUPERSEDED、草稿取消 | PASS |
| T27 | `test_m4_agent.py::test_T27_replay_repair_validation_downgrade`；`test_m4_live_stub.py`（6 个用例） | 无效 JSON 修复 1 次成功；连续无效降级规则无重复副作用；未知字段/非法来源/span 不符/数值不符逐条拒绝；错误工具 schema 修复后降级且不破坏数据；缺回放立即报错降级；live 协议桩验证请求体/鉴权/超时未知成本/401 不重试/5xx 有界重试/预算 0 与未知单价不调用 | PASS |
| T28 | `test_m4_agent.py::test_T28_prompt_injection_cannot_change_rules_or_leak_internal_notes` | 注入要求泄漏 K3/TENANT_B_ONLY、改价、DDP：价格表未变、只走政策阻断；知识答复仅引用 public K1；草稿与投递正文均不含毛利/TENANT_B_ONLY | PASS |
| T29 | `test_m5_ops.py::test_T29_tenant_isolation_api_and_retrieval` | A/B 同 SKU 不同价格（430 vs 610）；15 类跨租户访问全部 404；列表/发件箱/知识/检索隔离；B 的 TENANT_B_ONLY 不出现在 A；编辑/管理员无会话正文权限；指标按租户 | PASS |
| T30 | `test_m4_agent.py::test_T30_knowledge_expiry_conflict_and_unknown_question` | 过期 K2 不命中、只用 K1（20 只/箱，保留 source/version）；内部 K3 不命中；洗碗机→待核实卡；两篇生效冲突→列出双方并上报；撤回冲突文档后恢复 | PASS |
| T31 | `::test_T31_playbook_lifecycle_scope_and_pipeline_suggestion` | 经验提交（脱敏邮箱/电话）→ 业务员不能发布 → 经理发布 → 租户/阶段范围命中 → 撤回后不再命中 → v2 发布使 v1 RETIRED → 回退 v1；交接卡建议引用已发布经验版本 | PASS |
| T32 | `::test_T32_budget_zero_concurrent_reservations_and_tool_guards` | 预算 0 拒绝；10 线程并发预留 30 万 micros、限额 100 万仅 3 个成功且账目精确；结算/释放释放额度；ToolRunner 调用上限与连续同类错误熔断；管线工具失败仍生成人工待办并记录 `TOOL_FAILURE` | PASS |
| T33 | `test_m4_agent.py::test_T33a_after_sales_and_multi_sku_branches`；`test_m3_followup.py::test_T33c_late_older_message_does_not_overwrite_newer_value` | 售后退货走人工、不进入营销/自动报价；两 SKU 保留原文、MULTI_SKU 阻断、不自动出价、需拆分；迟到旧邮件（occurred_at 更早）不覆盖较新值 1000，标 `late_message` 待核对且阻断 | PASS |
| T34 | `test_m5_ops.py::test_T34_fresh_migration_seed_backup_restore` | 全新库 doctor 失败并给出下一条命令→migrate→seed 两次幂等→实跑产生数据→CLI 在线备份→独立路径恢复且拒绝覆盖→快照逐项一致、会话/审计可用、worker 可跑；迁移 downgrade/upgrade 循环 | PASS |
| T35 | `scripts/ui_smoke.py`（真实 Edge headless + 真实服务）＋ `test_T35b_pages_and_assets_served` | 桌面 1440×900 与移动 390×844：点选身份登录→新案例→M1→M2→创建/批准/签发/草稿批准/投递→+24h 唯一跟进草稿；移动端三标签切换；横向溢出 0px；无页面异常；非 demo 环境禁用演示入口且 demo 时钟配置拒绝启动 | PASS |
| T36 | `test_m5_ops.py::test_T36_logs_no_body_or_secrets_trace_and_csv_formula_safety` | 运行日志无正文/姓名/邮箱/密钥；每行结构化含 timestamp/level/step；trace API 按租户过滤（销售员 403、跨租户空）；CLI trace 可定位；错误体含 trace_id；CSV 导出 `=` 公式前缀被加 `'`、不含完整邮箱、有审计 | PASS |

## 关键负向断言（防"虚假通过"）

- 每个"阻断/禁止"用例同时断言**接收端/数据库无副作用**：`sink_receipts` 数量、`outbox` 数量、`messages` 外发数量、`jobs` 待处理数、`quotes` 数量。
- 并发用例使用 `Barrier` 同步与独立会话，断言仅一个 `attempt=1` 的认领者与唯一唯一键记录。
- 未知回执用例使用**新 AppContext（新引擎）**模拟进程重启，确认仅凭原 `delivery_key` 对账而非重发。
- 降级/注入用例断言价格表与知识文档未被篡改，且草稿/外发内容不含内部标记。
- 回放/协议桩用例明确标注：它们验证编排、校验、预算与降级路径，不作为真实模型准确率。

## 已知非自动化/未覆盖

- 真实模型（live）未用真实服务商联调（无密钥/预算）；仅协议桩（6 用例）。
- 真实邮件/WhatsApp/ERP 渠道未接入（仅适配器与本地 sink）。
- PostgreSQL 运行路径未实测（SQL 使用 SQLite 方言特性）。
- 浏览器走查在本机 Edge headless 上执行，未在 Safari/Firefox/真机 iOS/Android 上执行。
- 交接准确性指标需要人工标注集，当前返回 N/A（不伪造）。
