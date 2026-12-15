# 五分钟演示脚本（DEMO）

> 所有消息均为合成演示数据；`hans.mueller@buyers.example` 等均为虚构 `.example` 域名；“投递”只写入本地模拟发件箱 `sink_receipts`，不发送真实邮件。

## 0. 准备（30 秒）

```bash
python -m app doctor && python -m app migrate && python -m app seed --dataset trade_demo
python -m app serve --host 127.0.0.1 --port 8080      # demo 默认内嵌 worker
# 可选另开终端：python -m app worker
```

浏览器打开 `http://127.0.0.1:8080/`，在登录页点击 **`Alice A · alice_a · 业务员`**。  
界面：顶栏（租户/身份/模型模式/模拟发件箱/演示时钟 +1h +24h）；左=收件箱与“演示控制”；中=消息时间线（客户原文 + 内部中文摘要）；右=交接卡/需求卡/报价卡/敏感确认/草稿与发件箱/观测。

**复位**：左侧“演示控制”点 **新案例**（生成独立 `thread_` 与联系人）即可开新会话，不影响旧会话；彻底复位用 `python -m app reset --confirm`（仅演示库）。

---

## 1. 逐字稿

### 0:00–0:50 输入英文 600 只询盘 → 只问两个缺项

- **界面位置**：左侧“演示控制” → 点“新案例” → “主线消息预设”选 `M1 首轮 600 只询盘`（或粘贴 `Hi, could you quote 600 black 500 ml stainless bottles?`）→ 点“注入模拟来信”。
- **预期看到**：
  - 时间线出现 `M1` 客户来信（`600`、`black`、`500 ml`、`stainless bottles` 高亮为证据片段）+ 中文内部摘要；
  - 右侧需求卡：数量 600、容量 500 mL、颜色 black、SKU BTL-500，缺项 `包装 / 目的国`；意向 **35**（✗产品规格? 实际为：产品规格 +15、数量达 MOQ +20，共 35；正式报价信号未出现）；
  - 草稿卡出现 1 条 **澄清草稿（PENDING_APPROVAL）**：`Thanks for your inquiry about 600 black 500 mL bottles. Would you like our standard individual boxes or custom packaging? Which country should we quote for?` —— 未批准，发件箱为空。

### 0:50–1:40 补包装与德国 → 75 分、交接卡、30 箱与 2,580 美元来源

- **操作**：预设选 `M2 补包装/德国/正式报价`（`Standard individual boxes, shipping to Germany. Please send a formal quote.`）→ 注入。
- **预期看到**：
  - 意向 **75 / high**；阶段 `已具备报价条件`；步骤条 `下一步：创建报价候选`；
  - 交接卡 OPEN：负责人 `alice_a`、截止 30 分钟后、摘要：“德国买家，600 只黑色500 mL BTL-500，标准独立盒，共 30 箱。客户明确要求正式报价。A-v1 算得 **USD 2,580.00**，条件 FOB Ningbo。尚未确认现货或交期。…证据来自 M1、M2。”；
  - 报价卡：`A-v1 · FOB Ningbo · 有效期 7×24h`；阶梯价 `100–499：USD 4.80/只`、`500–999：USD 4.30/只`、`1000+：USD 4.00/只`；无阻断项；金额：数量/箱数 `600 只 / 30 箱`、原价小计 `2580.00`、折扣 `0.00`、**对外可报总额 USD 2580.00**；
  - 需求卡每条字段都带 `来源 M1/M2 · 原文 “…”`，点击 M1/M2 可定位原始消息。

### 1:40–2:30 审批并模拟投递，推进一天 → 真实回执、唯一草稿

- **操作**（右侧报价卡/草稿卡按钮）：
  1. 报价卡点 **创建报价候选（rev 2）** → 出现 `Q1 PREVIEW`（显示商业条件哈希）；
  2. 点 **批准报价** → 状态 `APPROVED`；
  3. 点 **签发并生成外发草稿** → 生成 `Q1` 不可变正文（含 SKU、数量 600 pcs (30 cartons)、单价 USD 4.30、小计/总额 USD 2580.00、FOB Ningbo、排除项、有效期至 `2026-01-12T09:00:00Z`、现货交期以书面确认为准）；
  4. 草稿卡“报价外发草稿”点 **批准草稿** → 再点 **投递到模拟箱**（左侧“模拟渠道模式”先确认 `成功`）。
- **预期看到**：toast “已进入发件箱…”→ 发件箱 `SENT`，时间线出现已投递外发消息（状态“已投递”），阶段 `已报价`，报价卡 Q1 `SENT`（签发/到期时间、批准人）。此时才创建 +24h/+72h 两个候选任务（草稿/发件箱计数不变）。
- **操作**：顶栏点 **+24h**（演示时钟变为 `2026-01-06 09:00 UTC`）。
- **预期看到**：草稿卡出现恰好 1 条 **第一次跟进草稿 PENDING_APPROVAL**（引用 Q1，询问是否收到、规格是否合适；不虚假紧迫、不承诺优惠/库存）；发件箱仍只有 1 条 SENT（未批准不发送）。再点 +24h 或重复扫描不会增加第二条。

### 2:30–3:30 改为千只、要求 3% 与周五发货 → 旧任务取消、阻断仍在

- **操作**：预设选 `M3 改 1000 只 + 3% + 周五`（`Actually, make it 1,000. Can you offer 3% off and ship by Friday?`）→ 注入。
- **预期看到**：
  - 需求卡数量 1000（证据 `M3 “1,000”` 替代 `M1 “600”`，旧证据标 `superseded`），折扣 300 bps，日期原文 `ship by Friday`；
  - 阶段 `议价/变更`；旧 Q1 标 `SUPERSEDED`（快照与历史保留），旧跟进草稿 `CANCELLED`；
  - 报价卡阻断项：`折扣待经理审批`、`日期需确认发货/送达`、`交期待负责人确认`、`库存未核实`；显示“原价小计 4000.00、折扣（3.00%，未获批/待批）-120.00、**内部试算总额（不可对外）USD 3880.00**”；“创建报价候选”按钮禁用，旁边写明原因。
- **操作**：先点交接卡 **接手（人工接管）**（确认原因）→ 切到 `manager_a`？折扣确认由业务员提交、经理审批：
  1. alice 视角：敏感确认 → 提交折扣审批（bps 默认 300，点“提交折扣审批”）；
  2. 顶栏切换身份为 `Morgan A · manager_a`（会话仍可见）→ 敏感确认卡片点 **批准**；
  3. 顶栏切回 `alice_a`。
- **预期看到**：折扣确认 `APPROVED`；报价卡显示“原价 4000.00、折扣（3.00%，已获批）-120.00、**内部试算总额（不可对外）USD 3880.00**”，仍被 `日期需确认发货/送达 / 交期待负责人确认 / 库存未核实` 阻断，不能创建/签发报价（交期与库存仍无承诺）。
- **可选验证审批边界**：manager_a 在“新建折扣确认”填 600 bps 提交并尝试批准 → 被拒 `DISCOUNT_EXCEEDED`（超过 5% 必须拒绝）；或经理自提自批 → `SELF_APPROVAL_FORBIDDEN`。

### 3:30–4:15 补齐交期/库存凭据并重发 Q2，随后拒联

- **操作**（仍为 `alice_a`，接管人，具备库存确认权限）：
  1. 敏感确认 → 提交交期确认：含义 `ship 发货`、日期 `2026-01-09`（周五）、支撑记录 `SF-EXP-2026-0109`、证据文本保持默认；再点 **批准**；
  2. 提交库存确认：仓库 `NB-01`、状态 `available`、证据默认；点 **批准**；
  3. 报价卡：阻断项清空 → 点 **创建报价候选**（生成 `Q2`，绑定最新需求 rev3 与确认凭据）→ **批准报价** → **签发并生成外发草稿** → 草稿卡 **批准草稿** → **投递到模拟箱**。
- **预期看到**：Q2 正文含 `1000 pcs (50 cartons)`、`Unit price (FOB Ningbo): USD 4.00 per pc`、`Discount: 3.00% (-USD 120.00)`、`Total: USD 3880.00`、有效期与排除项；Q2 `SENT`；**人工接管模式下不自动安排跟进**（推进时钟也不会出现跟进草稿，仅内部提醒）。
- **操作**：预设选 `M4 拒联`（`Please stop contacting me.`）→ 注入。
- **预期看到**：联系人标签 `已拒联，禁止外联`；控制 `阻断（拒联）`；所有待审草稿/待发任务取消；尝试“解除接管并重算”→ 提示拒联持续生效仍为 `BLOCKED`；再次来信不会产生新的对外草稿或投递（可试 `不要再发了` 中文变体）。

### 4:15–5:00 异常、对账、评测与观测

- **未知回执对账**：新案例走完整 M1/M2 并生成/批准/签发 `Q3` 草稿；左侧“模拟渠道模式”选 `先接收再超时` → 点 **投递到模拟箱**：发件箱短暂 `UNKNOWN`，worker 的 `RECONCILE` 任务按原 `delivery_key` 查询 `sink_receipts` 找到回执 → 变 `SENT`，接收端仅 1 份；如选 `无回执`，保持 `UNKNOWN` 并出现内部提醒“请人工核对渠道记录…不会自动重发或开始跟进”，草稿卡出现 **对账查询回执** 按钮。演示完成可把模式切回 `成功`。
- **模型异常降级**：终端运行隔离演示查看 `unknown_delivery` / `no_receipt` 剧本与回放故障：
  ```bash
  python -m app demo --scenario main --isolated
  python -m app demo --scenario unknown_delivery --isolated
  python -m app demo --scenario no_receipt --isolated
  python -m app eval --cases evals/cases.jsonl --mode rules
  python -m app eval --cases evals/cases.jsonl --mode replay
  ```
- **观测**：右侧底部“观测与复盘”展开看最近决策（最终动作、模型模式/名称、原因码、被拒候选、trace 后 8 位）；`GET /api/v1/metrics/summary` 看向询盘补齐率、报价一致性、延迟、费用（rules 为 `no_external_call`，费用 0；live 才有真实估算/未知成本）、外联风险；经理身份 `GET /api/v1/audit`、`GET /api/v1/traces/{trace_id}` 或 `python -m app trace --trace-id ...` 查看完整链路。
- **知识/经验**：右侧“知识与经验”可见 K1 生效、K2 已过期、K3 内部（绝不外发）；知识问答（预设“知识问答（洗碗机）”）应生成待核实交接卡而非编造答案；问 `How many pcs per carton for BTL-500?` 则草稿引用 K1（20 只/箱）。经理可发布/撤回文档与经验，撤回后下一轮检索立即失效。

---

## 2. 自动化替代脚本（无需手工点界面）

```bash
python -m app demo --scenario main --isolated --json       # 8 步主线 + 金额/状态断言
python scripts/ui_smoke.py --out docs/screenshots          # Edge headless 实际操作：登录→注入 M1/M2→建报价→审批→签发→草稿→投递→+24h→移动端
python scripts/perf_100.py                                 # 100 条消息/并发 5 压测
```

截图（`docs/screenshots/`）：`01_login_desktop_1440x900.png`、`02_round1_clarification_1440x900.png`、`03_round2_handoff_1440x900.png`、`04_quote_preview_1440x900.png`、`05_quote_sent_1440x900.png`、`06_followup_draft_1440x900.png`、`07_mobile_chat_390x844.png`、`08_mobile_panel_390x844.png`、`09_mobile_inbox_390x844.png`。
