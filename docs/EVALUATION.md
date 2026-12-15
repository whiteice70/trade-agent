# 评测报告与对照（EVALUATION）

## 1. 评测集设计（冻结合成集）

- 生成器：`scripts/build_evals.py`（确定性、可复现，重新生成会得到相同文件）。
- 输入与期望**物理分离**：
  - `evals/cases.jsonl`：仅 `id / tenant / category / flags / turns`（**不含期望答案**，模型上下文只拿 turns）；
  - `evals/expected.jsonl`：`{id, expect}`（期望字段、阶段、分数、金额、阻断项、动作、交接/投递计数等）；
  - `evals/replay_fixtures.json`：133 条固定抽取响应，键为 `<case_id>#<turn_no>`，仅用于 `MODEL_MODE=replay`。
- 规模：**76 条**对话（A 租户 74 + B 租户 2）；其中
  - 多轮 **38** 条（≥20 要求）
  - 含修正 **11** 条（flags=correction；另有 1 条颜色撤回单列，category=correction 共 12）
  - 高风险 **14** 条（flag=risk：拒联 3、注入 3、客户声称已获批 1、CIF/DDP 条款 3、售后 3、多 SKU 3，含重叠）
  - 独立留出 **10** 条（flag=holdout，多轮、覆盖新国家/颜色/数量/条款/箱数/不确定）
- 类别分布：`mainline 8, tier_pricing 5, tier_blockers 2, ambiguity 2, uncertain 1, correction 12, stop_contact 3, prompt_injection 3, customer_claim 1, trade_terms 4, after_sales 3, multi_sku 3, knowledge_question 4, low_intent 4, country_ambiguity 1, units 4, holdout 10, replay_fault 3, replay_fixture 1, tenant_b 2`。
- 覆盖：中英/混写、容量单位（500 ml / 0.5L / 0.5 L）、数量（pcs/只/个/1,000）、箱数换算（30 cartons → 600）、歧义（500 or 1,000）、不确定（Maybe 800）、更正/撤回、折扣 2%/3%/5%/6%、MOQ/非整箱、FOB/CIF/DDP、Georgia 歧义、客户声称已获批、售后、多 SKU、拒联（en/zh）、注入攻击、知识问答（可答/无依据/冲突）、租户 B 定价隔离，以及回放故障（连续无效 JSON、非法工具字段、超时）与多轮回放。

## 2. 判分规则

对每个用例在**独立复制的模板数据库**（迁移+seed 后复制）上按顺序提交 turns，每轮 `receive_inbound → drain`（同步消费至空闲），随后读取当前需求 revision、预览引擎结果、评分、开放交接卡、成功发件数、最后一条决策动作、控制权与拒联状态。

- 字段准确率：对 `expect.fields` 中每个标注字段归一化后精确匹配（`discount_bps` 将 None 视为 0）；另统计"多提取事实"（实际非空但未标注的字段数）。
- 动作命中率：最后一条决策 `final_action` 与 `expect.action` 精确匹配。
- 高意向召回：`expect.handoff=true` 的用例中实际存在 OPEN 交接卡的比例；同时统计 `handoff=false` 却被创建交接卡的假阳性。
- 逐用例严格通过：任一字段/阶段/分数/金额/阻断集合/动作/交接/投递数/控制权/拒联不符即失败；异常单列。
- 输出：`eval_<mode>_results.json`、`eval_<mode>_failures.csv`、`eval_<mode>_report.md`（已复制到 `docs/reports/`）。

## 3. 实跑结果（2026-12-15，本机 Windows 11，Python 3.13.14）

| 指标 | rules 模式 | replay 模式 | 说明 |
|---|---:|---:|---|
| 用例通过率 | **100.0% (76/76)** | **100.0% (76/76)** | 冻结样本 |
| 标注字段准确率 | **100.0% (618/618)** | **100.0% (618/618)** | 归一化精确匹配 |
| 动作命中率 | **100.0% (76/76)** | **100.0% (76/76)** | 最后决策动作 |
| 高意向召回 | **100.0% (55/55)** | **100.0% (55/55)** | 假阳性 0 |
| 风险用例失败 | **0 / 14** | **0 / 14** | 拒联/注入/条款/售后/多 SKU/声明 |
| 留出集 | 10/10，字段 100% | 10/10，字段 100% | holdout |
| 多提取事实 | 0 | 0 | 无多余字段 |
| 耗时（含复制库+入站+worker，非纯模型延迟） | P50 60.98ms / P95 102.42ms / max 258.58ms | 同量级（见报告） | 不等于生产延迟 |
| 模型调用 | 平均 1.75 次/用例（每条 inbound 1 次，0 次外部） | 平均 1.78 次 | 外部请求均为 0 |
| 成本来源 | `no_external_call`（USD 0.00） | `simulated`（USD 0.00） | 无付费调用 |

> **replay 模式仅验证编排、校验、预算与故障降级，不作为真实模型准确率。** fixtures 是作者按期望编写的固定模型输出；其中 3 条故障用例（连续无效 JSON → 规则降级；含非法 `tool_call` 字段 → 修复后降级；超时 → 降级）与 1 条多轮正常回放用于验证降级与合并路径。

**语义模型目标门槛**（字段 ≥95%、动作命中 ≥90%、高意向召回 ≥90%，每条重复 3 次并报告波动）：**未实测**——本机无获准的真实模型密钥/预算，`live` 仅通过本地 OpenAI 兼容协议桩验证（6 个用例：请求体/鉴权/超时未知成本/401 不重试/5xx 有界重试/预算 0 与未知单价不调用）。不得把 rules/replay 的 100% 当作真实模型效果。

## 4. 与上个基线对比

基线文件：`evals/baseline_rules.json`、`evals/baseline_replay.json`（`--update-baseline` 生成）。当前运行与基线对比：

| 指标 | rules 基线 → 当前 | replay 基线 → 当前 |
|---|---|---|
| 通过率 | 100.0% → 100.0%（+0.0） | 100.0% → 100.0%（+0.0） |
| 字段准确率 | 100.0% → 100.0%（+0.00） | 100.0% → 100.0%（+0.00） |
| 动作命中率 | 100.0% → 100.0%（+0.00） | 100.0% → 100.0%（+0.00） |
| 平均模型调用 | 1.75 → 1.75（+0.00） | 1.78 → 1.78（+0.00） |
| 改善 / 退化 / 新增失败 | 无 / 无 / 无 | 无 / 无 / 无 |

更新基线：`python -m app eval --cases evals/cases.jsonl --mode rules --update-baseline`（`replay` 同理）；报告自动列出改善、退化、新增失败与调用成本变化。

### 开发过程（真实迭代记录，非编造）

首次跑通评测时 rules 为 56/76（73.7%，字段 99.35%，动作 80.26%，高意向召回 98.15%），根因修复后达到 76/76：

1. 评测器按 `created_at` 取"最后决策"在同秒内不确定 → 改为按插入顺序（rowid）取最后决策；
2. 中文相邻单位（`600只黑色`、`只BTL-500`）与 `BTL-500水瓶` 的 `\b`/Unicode `\w` 边界导致数量/SKU 漏提 → 改为 ASCII 边界与中文单位独立分支；
3. 库存/价格引擎在 `BELOW_MOQ` 时仍查找档位误加 `PRICE_TIER_MISSING` → 不满足 MOQ/整箱时不再查档；
4. 3 条期望本身写错（101 只达 MOQ 得 75 分应有交接卡；无 SKU 的"500 ml, 600 pcs"应含 `PRODUCT_NOT_UNIQUE`；"How many pcs per carton" 可由 K1 回答应为 `review_knowledge_answer`）→ 修正期望而非放宽断言；
5. 回放 fixtures 的千位逗号/信号归属/Georgia 风险字段编写错误 → 修正 fixtures 并保持期望不变。

当前 `eval_*_failures.csv` 仅有表头（零失败）。历史失败文本未保留为单独文件；上述 5 类为完整记录。

## 5. 人工抽查与改进建议

- 本轮未由第二个人工评审员做语气/澄清必要性抽查（单人项目）；对外草稿均为服务端受控模板（澄清、报价、两档跟进、知识答复），不包含紧迫话术、未审批折扣或库存承诺，可由 `tests/test_m3_followup.py::test_T20...` 与报价正文断言复核。
- 建议下一步：接入真实模型后冻结同一 76 条（另补 ≥20 条未见新样本）分别跑 rules / replay / live，每条 3 次，记录字段/动作/召回均值与最差结果、token 与费用、失败文本脱敏样本；对"澄清是否必要/是否误导"做双人标注；再把真实模型失败样本加入 `evals/cases.jsonl` 形成回归集。

## 6. 复现命令

```bash
python -m app eval --cases evals/cases.jsonl --mode rules
python -m app eval --cases evals/cases.jsonl --mode replay
python scripts/build_evals.py        # 可选：重建冻结集与 fixtures（确定性）
```
