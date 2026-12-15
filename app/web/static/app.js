/* TradeDesk Agent demo workbench - vanilla JS, no external dependencies. */
(function () {
  "use strict";

  const state = {
    token: null, csrf: null, me: null, identities: [], convs: [], detail: null,
    currentId: null, filter: "", busy: false, draftEdits: {}, knowledge: null, playbooks: null,
    clockNow: null,
  };

  const STAGE_LABEL = {
    NEW: "新建", DISCOVERY: "需求澄清", QUALIFIED: "已具备报价条件", QUOTED: "已报价",
    NEGOTIATING: "议价/变更", WON: "赢单", LOST: "输单",
  };
  const CONTROL_LABEL = { AUTO: "自动（需审批）", REVIEW_REQUIRED: "仅内部建议/核实", HUMAN: "人工接管", BLOCKED: "阻断（拒联）" };
  const ACTION_LABEL = {
    classify_inquiry: "待分类", review_clarification: "审阅澄清草稿", assist_clarification: "澄清停滞：协助",
    create_quote: "创建报价候选", review_quote_preview: "核对报价预览", review_quote_draft: "审阅报价外发草稿",
    request_confirmation: "等待折扣审批", ask_date_meaning: "确认日期含义", verify_stock_delivery: "核实库存与交期",
    reject_discount_request: "拒绝超限折扣", review_trade_terms: "复核贸易条款", revise_quantity: "与客户确认数量",
    review_custom_packaging: "核实定制包装", clarify_requirement: "澄清歧义字段", review_lock_conflict: "核对人工锁冲突",
    manual_split_inquiry: "人工拆分多商品询价", verify_knowledge: "人工核实知识", review_knowledge_answer: "审阅知识答复",
    confirm_callback_time: "确认回拨时间", human_review_inbound: "人工处理新来信", human_after_sales: "售后退货：转人工",
    human_in_progress: "人工跟进中", await_reply: "等待客户回复", await_reply_or_followup: "等待回复/跟进",
    reevaluating: "释放后重算中", blocked_no_contact: "已拒联：禁止外联", closed_won: "已赢单", closed_lost: "已输单",
    handoff_closed: "交接已关闭", manual_new_opportunity: "关闭商机的新需求：人工确认", review_requirements: "核对更正后的需求",
  };
  const PURPOSE_LABEL = {
    clarification: "澄清草稿", knowledge_answer: "知识答复草稿", quote_delivery: "报价外发草稿",
    followup_1: "第一次跟进草稿", followup_2: "第二次跟进草稿",
  };
  const PACKAGING_LABEL = { standard_box: "标准独立盒（20 只/箱）", custom: "定制包装（需人工核实）" };
  const FIELD_LABEL = {
    sku: "SKU", capacity_ml: "容量(mL)", color: "颜色", quantity: "数量", quantity_candidates: "候选数量",
    cartons: "箱数", packaging: "包装", destination_country: "目的国", requested_incoterm: "贸易术语",
    requested_incoterm_place: "术语地点", requested_date_text: "客户日期原文", discount_requested_bps: "折扣(bps)",
    contact_preference: "联系偏好", callback_text: "回拨原文",
    formal_quote: "正式报价信号", pi_order: "PI/下单信号", customer_claims_approval: "客户声称已获批",
  };
  const BLOCKER_LABEL = {
    MISSING_FIELDS: "采购字段缺失", QUANTITY_AMBIGUOUS: "数量有多个候选需澄清", QUANTITY_UNCERTAIN: "数量表达不确定",
    COUNTRY_AMBIGUOUS: "目的国有歧义", LOCK_CONFLICT: "人工锁字段被客户修改", MULTI_SKU: "多商品询价需人工拆分",
    PRODUCT_NOT_UNIQUE: "未匹配到唯一 SKU", CUSTOM_PACKAGING: "定制包装需核实", BELOW_MOQ: "低于 MOQ 100 只",
    NOT_FULL_CARTON: "须整箱（20 只/箱），禁止自动凑整", TERMS_NOT_SUPPORTED: "贸易条款不支持（仅 FOB Ningbo）",
    PRICE_BOOK_EXPIRED: "无生效价格表", PRICE_BOOK_INVALID: "价格表区间无效", PRICE_TIER_MISSING: "无匹配价格档",
    DISCOUNT_EXCEEDED: "折扣超过 5% 上限必须拒绝", DISCOUNT_PENDING: "折扣待经理审批", DATE_AMBIGUOUS: "日期需确认发货/送达",
    DELIVERY_PENDING: "交期待负责人确认", STOCK_UNVERIFIED: "库存未核实",
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function money(minor, cur) {
    if (minor === null || minor === undefined) return "—";
    const v = (minor / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return (cur || "USD") + " " + v;
  }
  function shortTime(iso) {
    if (!iso) return "—";
    return iso.replace("T", " ").replace("Z", " UTC").slice(0, 23);
  }
  function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
  function newId(prefix) { return prefix + Math.random().toString(36).slice(2, 8) + Date.now().toString(36).slice(-4); }

  function toast(msg, type) {
    const t = $("#toast");
    t.textContent = msg;
    t.className = "toast " + (type || "");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => { t.className = "toast hidden"; }, type === "error" ? 5200 : 3000);
  }

  async function api(method, path, body, extraHeaders) {
    const headers = Object.assign({ "Accept": "application/json" }, extraHeaders || {});
    if (state.token) headers["Authorization"] = "Bearer " + state.token;
    if (state.csrf) headers["X-CSRF-Token"] = state.csrf;
    let payload;
    if (body !== undefined && body !== null && method !== "GET") {
      headers["Content-Type"] = "application/json";
      payload = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch("/api/v1" + path, { method, headers, body: payload, credentials: "same-origin" });
    } catch (e) {
      throw { status: 0, data: { code: "NETWORK_ERROR", message: "无法连接服务" } };
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = { message: "响应解析失败" }; }
    if (!res.ok) throw { status: res.status, data };
    return data;
  }

  function errText(e) {
    if (!e || !e.data) return "请求失败";
    const d = e.data;
    let msg = "[" + (d.code || e.status) + "] " + (d.message || "请求失败");
    if (d.details && d.details.blockers) msg += " — " + d.details.blockers.map((b) => BLOCKER_LABEL[b] || b).join("；");
    if (d.trace_id) msg += " (trace " + d.trace_id.slice(-8) + ")";
    return msg;
  }

  /* ---------------------------------------------------------------- login */
  async function init() {
    bindStaticEvents();
    try {
      const res = await fetch("/api/v1/demo/identities");
      const data = await res.json();
      state.identities = data.items || [];
    } catch (e) { state.identities = []; }
    renderLogin();
    state.token = localStorage.getItem("td_token");
    state.csrf = localStorage.getItem("td_csrf");
    if (state.token) {
      try {
        const me = await api("GET", "/me");
        state.me = me;
        await enterApp();
        return;
      } catch (e) { state.token = null; localStorage.removeItem("td_token"); }
    }
    $("#login-screen").classList.remove("hidden");
    $("#app").classList.add("hidden");
  }

  function roleLabel(role, canStock) {
    return ({ salesperson: "业务员", manager: "销售经理", knowledge_editor: "知识编辑", tenant_admin: "租户管理员" }[role] || role)
      + (canStock ? " · 可确认库存" : "");
  }

  function renderLogin() {
    const box = $("#identity-cards");
    if (!state.identities.length) { box.innerHTML = '<p class="error-text">未找到演示身份，请先运行 python -m app seed --dataset trade_demo</p>'; return; }
    box.innerHTML = state.identities.map((i) =>
      `<button type="button" class="identity-card" data-alias="${esc(i.alias)}">
        <div class="alias">${esc(i.name)} <span class="muted small">(${esc(i.alias)})</span></div>
        <div class="meta">${esc(i.tenant)}</div>
        <span class="role-chip">${esc(roleLabel(i.role, i.can_confirm_stock))}</span>
      </button>`).join("");
    box.querySelectorAll(".identity-card").forEach((btn) => btn.addEventListener("click", () => login(btn.dataset.alias)));
  }

  async function login(alias) {
    try {
      const data = await fetch("/api/v1/demo/session", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ alias }),
      }).then((r) => r.json());
      if (!data.token) { toast(data.message || "登录失败", "error"); return; }
      state.token = data.token; state.csrf = data.csrf_token;
      localStorage.setItem("td_token", data.token); localStorage.setItem("td_csrf", data.csrf_token);
      state.me = await api("GET", "/me");
      await enterApp();
    } catch (e) { toast("登录失败", "error"); }
  }

  async function enterApp() {
    $("#login-screen").classList.add("hidden");
    $("#app").classList.remove("hidden");
    renderIdentitySelect();
    setView("inbox");
    await refreshAll();
    if (!init._poll) {
      init._poll = setInterval(async () => {
        if (!state.token || state.busy) return;
        if (isEditing()) return;
        try { await refreshAll(true); } catch (e) { /* ignore background errors */ }
      }, 3000);
    }
  }

  function isEditing() {
    const el = document.activeElement;
    return el && (el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && el.closest("#panel-content"))) && !el.dataset.noKeep;
  }

  function renderIdentitySelect() {
    const sel = $("#identity-select");
    const mine = state.me ? state.me.user.alias : "";
    sel.innerHTML = state.identities.map((i) => `<option value="${esc(i.alias)}" ${i.alias === mine ? "selected" : ""}>${esc(i.name)} · ${esc(i.alias)} · ${esc(roleLabel(i.role, i.can_confirm_stock))}</option>`).join("");
  }

  /* ---------------------------------------------------------------- refresh */
  async function refreshAll(background) {
    const me = await api("GET", "/me");
    state.me = me;
    const clock = await api("GET", "/demo/clock");
    state.clockNow = clock.clock.now;
    $("#clock-badge").textContent = "演示时钟 " + clock.clock.now.replace("T", " ").replace("Z", " UTC");
    $("#model-badge").textContent = "模型 " + me.model_mode;
    $("#tenant-badge").textContent = me.tenant.name + " · " + roleLabel(me.role, me.can_confirm_stock);
    await loadConversations();
    if (state.currentId) {
      try { await loadDetail(true); } catch (e) { if (!background) toast(errText(e), "error"); }
    }
  }

  async function loadConversations() {
    const data = await api("GET", "/conversations?limit=50" + (state.filter ? "&filter=" + encodeURIComponent(state.filter) : ""));
    state.convs = data.items || [];
    renderInbox();
  }

  async function loadDetail(background) {
    if (!state.currentId) return;
    const data = await api("GET", "/conversations/" + state.currentId);
    state.detail = data;
    if (state.currentId && (!state.threadId || state.threadId !== data.external_thread_id)) {
      state.threadId = data.external_thread_id;
      $("#new-thread-id").value = data.external_thread_id;
    }
    renderHeader();
    renderTimeline();
    renderPanel();
    if (!background) {
      const side = $(".side-pane");
      if (window.innerWidth <= 900) setView("chat");
    }
    renderInbox();
  }

  async function waitJob(jobId) {
    if (!jobId) return null;
    for (let i = 0; i < 60; i++) {
      const job = await api("GET", "/jobs/" + jobId);
      if (["DONE", "FAILED", "CANCELLED"].includes(job.state)) return job;
      await sleep(350);
    }
    return null;
  }

  async function afterJob(jobId, okMsg) {
    const job = await waitJob(jobId);
    if (job && job.state === "FAILED") toast("任务失败：" + (job.last_error || "未知错误"), "error");
    else if (okMsg) toast(okMsg, "ok");
    await refreshAll();
  }

  /* ---------------------------------------------------------------- inbox */
  function renderInbox() {
    const list = $("#conv-list");
    $("#conv-count").textContent = state.convs.length ? "(" + state.convs.length + ")" : "";
    if (!state.convs.length) {
      list.innerHTML = '<div class="empty-state">暂无会话。<br>在下方“演示控制”注入一条模拟来信开始。</div>';
      return;
    }
    list.innerHTML = state.convs.map((c) => {
      const tags = [];
      if (c.do_not_contact) tags.push('<span class="tag tag-dnc">拒联</span>');
      if (c.priority_band === "high") tags.push('<span class="tag tag-high">高意向 ' + c.priority_score + "</span>");
      else if (c.priority_band === "medium") tags.push('<span class="tag tag-med">中意向 ' + c.priority_score + "</span>");
      if (c.control_mode === "HUMAN") tags.push('<span class="tag tag-review">人工接管</span>');
      if (c.control_mode === "REVIEW_REQUIRED") tags.push('<span class="tag tag-review">待复核</span>');
      if (c.pending_confirmations) tags.push('<span class="tag tag-med">待确认 ' + c.pending_confirmations + "</span>");
      if (c.pending_drafts) tags.push('<span class="tag">待审草稿 ' + c.pending_drafts + "</span>");
      if (c.failed_jobs) tags.push('<span class="tag tag-high">失败任务 ' + c.failed_jobs + "</span>");
      return `<div class="conv-item ${c.id === state.currentId ? "active" : ""}" data-id="${esc(c.id)}">
        <div class="conv-top"><span class="conv-name">${esc((c.contact && c.contact.name) || "未知联系人")}</span>
          <span class="badge badge-${esc(c.stage)}">${esc(STAGE_LABEL[c.stage] || c.stage)}</span></div>
        <div class="conv-excerpt">${esc((c.last_message && c.last_message.excerpt) || "")}</div>
        <div class="conv-tags">${tags.join("")}
          <span class="tag">${esc(ACTION_LABEL[c.next_action] || c.next_action)}</span>
          <span class="tag">${esc(c.owner ? c.owner.alias : "未分配")}</span></div>
      </div>`;
    }).join("");
    list.querySelectorAll(".conv-item").forEach((el) => el.addEventListener("click", () => selectConv(el.dataset.id)));
  }

  async function selectConv(id) {
    state.currentId = id;
    state.draftEdits = {};
    try { await loadDetail(); } catch (e) { toast(errText(e), "error"); }
  }

  function renderHeader() {
    const d = state.detail;
    const head = $("#conv-header");
    if (!d) { head.innerHTML = '<div class="empty-state">选择左侧会话，或注入一条模拟来信开始演示。</div>'; return; }
    const c = d.contact || {};
    head.innerHTML = `<div>
        <h2>${esc(c.name || c.external_contact_id || "联系人")} <span class="muted small">· ${esc(d.channel_account)} / ${esc(d.external_thread_id)}</span></h2>
        <div class="sub">${esc(c.email || "")} · 语言 ${esc(c.language)} · 时区 ${esc(c.timezone || "未确认")} · 版本 v${d.version} · 需求 rev ${d.requirements_revision}</div>
      </div>
      <div class="conv-tags">
        <span class="badge badge-${esc(d.stage)}">${esc(STAGE_LABEL[d.stage] || d.stage)}</span>
        <span class="chip ${d.control_mode === "BLOCKED" ? "chip-danger" : d.control_mode === "HUMAN" ? "chip-purple" : ""}">${esc(CONTROL_LABEL[d.control_mode] || d.control_mode)}</span>
        <span class="chip ${d.priority_band === "high" ? "chip-danger" : d.priority_band === "medium" ? "chip-strong" : ""}">意向 ${d.priority_score} · ${esc(d.priority_band)}</span>
        <span class="chip">下一步：${esc(ACTION_LABEL[d.next_action] || d.next_action)}</span>
        ${d.do_not_contact ? '<span class="chip chip-danger">已拒联，禁止外联</span>' : ""}
      </div>`;
  }

  function highlightBody(body, spans) {
    let html = esc(body);
    (spans || []).forEach((s) => {
      if (!s.span) return;
      const e = esc(s.span);
      const idx = html.indexOf(e);
      if (idx >= 0) html = html.slice(0, idx) + '<mark class="highlight">' + e + "</mark>" + html.slice(idx + e.length);
    });
    return html;
  }

  function renderTimeline() {
    const d = state.detail;
    const box = $("#timeline");
    if (!d) { box.innerHTML = ""; return; }
    const spansByRef = {};
    (d.evidence || []).forEach((ev) => {
      if (ev.message_ref && ev.span) { (spansByRef[ev.message_ref] = spansByRef[ev.message_ref] || []).push(ev); }
    });
    const outboxByDraft = {};
    (d.outbox || []).forEach((o) => { outboxByDraft[o.draft_id] = o; });
    const msgs = d.timeline || [];
    if (!msgs.length) { box.innerHTML = '<div class="empty-state">暂无消息</div>'; return; }
    const html = msgs.map((m) => {
      if (m.direction === "inbound") {
        return `<div class="msg inbound" id="msg-${esc(m.id)}">
          <div class="msg-meta"><span class="msg-ref">${esc(m.ref || "")}</span> 客户来信 · 发生 ${esc(shortTime(m.occurred_at))} · 接收 ${esc(shortTime(m.received_at))} · ${esc(m.language)}</div>
          <div class="msg-body">${highlightBody(m.body, spansByRef[m.ref])}</div></div>`;
      }
      if (m.direction === "outbound") {
        const st = m.delivery_status || "";
        return `<div class="msg outbound" id="msg-${esc(m.id)}">
          <div class="msg-meta">外发 · ${esc(m.summary || "")} · 投递状态 <span class="status status-${esc(st === "delivered" ? "SENT" : st)}">${esc(st === "delivered" ? "已投递" : st)}</span> · ${esc(shortTime(m.occurred_at))}</div>
          <div class="msg-body">${esc(m.body)}</div></div>`;
      }
      return `<div class="msg internal_note" id="msg-${esc(m.id)}">
        <div class="msg-meta">内部摘要（仅内部，不会外发） · ${esc(shortTime(m.created_at))}</div>
        <div class="msg-body">${esc(m.body)}</div></div>`;
    }).join("");
    box.innerHTML = html;
    if (spansByRef && window._scrollEvidenceRef) {
      const el = document.getElementById("msg-" + window._scrollEvidenceRef);
      if (el) { el.scrollIntoView({ behavior: "smooth", block: "center" }); window._scrollEvidenceRef = null; }
    }
    box.scrollTop = box.scrollHeight;
  }

  /* ---------------------------------------------------------------- panel */
  function statusBadge(s) { return `<span class="badge badge-${esc(s)}">${esc(s)}</span>`; }

  function renderPanel() {
    const d = state.detail;
    const box = $("#panel-content");
    if (!d) { box.innerHTML = '<div class="empty-state">右侧将展示商机交接卡、需求证据、报价、确认与草稿。</div>'; return; }
    const parts = [];
    const me = state.me || {};
    const role = me.role || "";
    const staff = role === "salesperson" || role === "manager";

    // notices
    if ((d.notices || []).length) {
      parts.push(`<div class="card"><h3>内部提醒 <span class="hint">仅业务员可见</span></h3>
        ${d.notices.map((n) => `<div class="notice-item"><b>${esc(n.kind)}</b>：${esc(n.body)}<div class="muted small">${esc(shortTime(n.created_at))}</div></div>`).join("")}</div>`);
    }

    // handoff
    const h = d.handoff;
    if (h) {
      const ev = (h.evidence || []).map((e) => `<a href="#" data-action="locate" data-msg="${esc(e.message_id)}" class="small">${esc(e.ref || "")}</a>`).join(" ");
      parts.push(`<div class="card"><h3>交接卡 ${statusBadge(h.status)} <span class="hint">${esc(h.priority)} · 负责人 ${esc((h.owner && h.owner.alias) || "未分配")}</span></h3>
        <div class="small" style="margin-bottom:6px">原因：${(h.reasons || []).map((r) => `<span class="tag">${esc(r)}</span>`).join(" ")} · 截止 ${esc(shortTime(h.due_at))}</div>
        <div style="font-size:13px">${esc(h.summary)}</div>
        ${(h.pending || []).length ? `<ul class="blocker-list">${h.pending.map((p) => `<li>${esc(p.label || p.code)}</li>`).join("")}</ul>` : ""}
        ${(h.suggestions || []).length ? `<div class="small muted">建议：${h.suggestions.map(esc).join("；")}</div>` : ""}
        <div class="btn-row">
          ${h.status === "OPEN" ? `<button class="btn btn-sm btn-primary" data-action="takeover">接手（人工接管）</button>
          <button class="btn btn-sm btn-ok" data-action="close-handoff" data-resolution="won">标记赢单并关闭</button>
          <button class="btn btn-sm btn-danger" data-action="close-handoff" data-resolution="lost">标记输单并关闭</button>
          <button class="btn btn-sm" data-action="close-handoff" data-resolution="closed">关闭交接</button>` : ""}
          ${d.control_mode === "HUMAN" ? `<button class="btn btn-sm" data-action="release">解除接管并重算</button>` : ""}
          ${d.control_mode === "HUMAN" && h.status !== "OPEN" ? `<button class="btn btn-sm" data-action="release">解除接管并重算</button>` : ""}
        </div>
        ${h.status === "OPEN" && d.control_mode !== "HUMAN" && (ev ? `<div class="small muted" style="margin-top:4px">证据消息：${ev}</div>` : "")}
      </div>`);
    } else if (d.control_mode === "HUMAN" || (d.stage === "QUOTED" || d.stage === "NEGOTIATING")) {
      parts.push(`<div class="card"><h3>接管与跟进 <span class="hint">负责人 ${esc((d.owner && d.owner.alias) || "未分配")}</span></h3>
        <div class="btn-row">
          ${d.control_mode !== "HUMAN" ? '<button class="btn btn-sm" data-action="takeover">接手（人工接管）</button>' : '<button class="btn btn-sm" data-action="release">解除接管并重算</button>'}
        </div>
        <div class="small muted" style="margin-top:6px">人工接管后停止自动对话与旧计划；解除接管会重算并生成全新草稿，不恢复旧草稿。</div></div>`);
    }

    // requirements
    const req = d.requirement || {};
    const fields = req.fields || {};
    const preview = d.quote_preview || {};
    const activeEv = {};
    (d.evidence || []).forEach((ev) => { if (!ev.field.startsWith("signal:")) activeEv[ev.field] = ev; });
    const fieldRows = Object.keys(fields).filter((k) => !["quantity_candidates"].includes(k) || (fields[k] || []).length)
      .filter((k) => fields[k] !== null && !(Array.isArray(fields[k]) && !fields[k].length))
      .map((k) => {
        const ev = activeEv[k];
        const missing = (req.missing || []).includes(k);
        let val = fields[k];
        if (k === "packaging") val = PACKAGING_LABEL[val] || val;
        return `<div class="field-row"><div><div class="field-name">${esc(FIELD_LABEL[k] || k)}：${esc(val)} ${ev && ev.locked ? '<span class="locked-tag">[人工锁]</span>' : ""}</div>
          ${ev ? `<div class="evidence">来源 ${ev.message_ref ? `<a href="#" data-action="locate" data-msg="${esc(ev.message_id)}">${esc(ev.message_ref)}</a>` : "人工更正"} · 原文 “<code>${esc(ev.span || ev.raw_value || "")}</code>” · ${esc(ev.status)}${ev.op === "correct" ? " · 更正" : ""}${ev.reason ? " · " + esc(ev.reason) : ""}</div>` : ""}</div>
          ${missing ? '<span class="tag tag-med">缺</span>' : ""}</div>`;
      }).join("");
    const sigs = Object.entries(req.signals || {}).map(([k, v]) => `<span class="tag">${esc(FIELD_LABEL["signal:" + k] || k)}: ${esc(v && v.value !== undefined ? v.value : v)}</span>`).join(" ");
    const conflicts = (req.conflicts || []).map((c) => `<li>${esc(c.type)} · ${esc(c.field || "")} ${c.values ? JSON.stringify(c.values) : ""} ${c.incoming !== undefined ? "客户提出 " + esc(c.incoming) + " / 现有 " + esc(c.existing) : ""}</li>`).join("");
    const missingTxt = (req.missing || []).length ? `<div class="small" style="margin-top:6px">缺项：${req.missing.map((m) => `<span class="tag tag-med">${esc(FIELD_LABEL[m] || m)}</span>`).join(" ")}</div>` : '<div class="small" style="margin-top:6px"><span class="tag tag-ok">必填字段齐全</span></div>';
    parts.push(`<div class="card"><h3>需求卡 <span class="hint">rev ${req.revision || 0} · 来源可追溯</span></h3>
      ${fieldRows || '<div class="muted small">尚未提取到字段</div>'}
      ${sigs ? `<div class="small" style="margin-top:6px">有效信号：${sigs}</div>` : ""}
      ${conflicts ? `<ul class="blocker-list">${conflicts}</ul>` : ""}
      ${missingTxt}
      ${staff ? `<details style="margin-top:8px"><summary class="small muted">人工更正（会锁定字段并作废受影响报价/确认/草稿）</summary>
        <div class="form-grid">
          <label>字段<select id="corr-field">${["sku", "capacity_ml", "color", "quantity", "quantity_candidates", "packaging", "destination_country", "requested_date_text", "discount_requested_bps", "cartons"].map((f) => `<option value="${f}">${esc(FIELD_LABEL[f] || f)}</option>`).join("")}</select></label>
          <label>新值<input id="corr-value" placeholder="如 1000 / black / standard_box / DE"></label>
          <label class="full">理由（必填）<input id="corr-reason" placeholder="例如：客户电话确认数量 1000 只"></label>
        </div>
        <button class="btn btn-sm btn-primary" style="margin-top:6px" data-action="correct-req">保存人工更正</button>
      </details>` : ""}
    </div>`);

    // quote card
    const pol = preview.policy || {};
    const tiers = (pol.tiers || []).map((t) => `<span class="tag">${t.min_qty}–${t.max_qty === null ? "∞" : t.max_qty} 只：${money(t.unit_price_minor, pol.currency)}/只</span>`).join(" ");
    const blockers = preview.blockers || [];
    const totals = preview.totals;
    const scoreItems = ((preview.score || {}).items || []).map((i) => `<span class="tag ${i.hit ? "tag-ok" : ""}">${i.hit ? "✓" : "✗"} ${esc(i.label)} +${i.points}</span>`).join(" ");
    const allowCreate = preview.decision === "quote" && blockers.length === 0 && req.revision > 0;
    const createReason = !req.revision ? "尚无需求版本" : (blockers.length ? "存在阻断项：" + blockers.map((b) => BLOCKER_LABEL[b] || b).join("；") : "");
    const quotes = d.quotes || [];
    const latestQuote = quotes.length ? quotes[quotes.length - 1] : null;
    const quotesHtml = quotes.map((q) => `<div class="quote-item">
        <div class="conv-top"><b>${esc(q.short_no_display)}</b> <span>${statusBadge(q.status)}</span></div>
        <div class="small">${esc(q.sku)} × ${q.quantity} 只 · ${esc(PACKAGING_LABEL[q.packaging] || q.packaging)}${q.cartons ? "（" + q.cartons + " 箱）" : ""} · ${esc(q.destination_country || "")}</div>
        <div class="small">单价 ${esc(q.unit_price)} · 小计 ${esc(q.subtotal)} · 折扣 ${(q.discount_bps / 100).toFixed(2)}% (-${esc(q.discount)}) · <b>总额 ${esc(q.currency)} ${esc(q.total)}</b></div>
        <div class="small muted">政策 ${esc(q.policy_version)} · 批准 ${esc((q.approved_by && q.approved_by) || "—")} · 签发 ${esc(shortTime(q.issued_at))} · 到期 ${esc(shortTime(q.expires_at))}${q.expired ? " (已过期)" : ""}</div>
        <div class="btn-row">
          ${q.status === "PREVIEW" && staff ? `<button class="btn btn-sm btn-primary" data-action="approve-quote" data-id="${esc(q.id)}" data-hash="${esc(q.commercial_hash)}" data-version="${q.version}">批准报价</button>` : ""}
          ${q.status === "APPROVED" && staff ? `<button class="btn btn-sm btn-primary" data-action="issue-quote" data-id="${esc(q.id)}" data-version="${q.version}">签发并生成外发草稿</button>` : ""}
          ${q.body_text ? `<details style="width:100%"><summary class="small">查看不可变报价正文</summary><div class="quote-body" style="margin-top:6px">${esc(q.body_text)}</div></details>` : ""}
        </div></div>`).join("");
    parts.push(`<div class="card"><h3>报价卡 <span class="hint">${esc(pol.version || "无有效价格表")} · ${esc(pol.incoterm || "FOB")} ${esc(pol.incoterm_place || "Ningbo")} · 有效期 ${esc(pol.validity_days || 7)}×24h</span></h3>
      <div class="small">阶梯价：${tiers || "—"}</div>
      <div class="small muted" style="margin-top:4px">生效：${esc(shortTime(pol.effective_from))} ~ ${esc(shortTime(pol.effective_to))} · 排除运费/保险/目的地税费</div>
      ${blockers.length ? `<ul class="blocker-list">${blockers.map((b) => `<li class="${["MISSING_FIELDS", "BELOW_MOQ", "NOT_FULL_CARTON", "TERMS_NOT_SUPPORTED", "DISCOUNT_EXCEEDED", "PRICE_BOOK_EXPIRED", "PRICE_BOOK_INVALID", "PRICE_TIER_MISSING", "MULTI_SKU", "CUSTOM_PACKAGING", "LOCK_CONFLICT", "QUANTITY_AMBIGUOUS", "QUANTITY_UNCERTAIN", "COUNTRY_AMBIGUOUS", "PRODUCT_NOT_UNIQUE"].includes(b) ? "hard" : ""}">${esc(BLOCKER_LABEL[b] || b)} <span class="mono">${esc(b)}</span></li>`).join("")}</ul>` : '<div class="tag tag-ok" style="margin-top:6px;display:inline-block">无阻断项，可创建报价</div>'}
      ${totals ? `<div class="amount-grid">
        <span>数量 / 箱数</span><span>${esc(fields.quantity || "—")} 只${preview.cartons ? " / " + preview.cartons + " 箱" : ""}</span>
        <span>原价小计（${esc(totals.currency)}）</span><span>${esc(totals.subtotal)}</span>
        <span>折扣（${(totals.discount_bps / 100).toFixed(2)}%，${totals.discount_approved ? "已获批" : (totals.discount_bps ? "未获批/待批" : "无")}）</span><span>-${esc(totals.discount)}</span>
        <span class="total">${preview.public_price_allowed ? "对外可报总额" : "内部试算总额（不可对外）"}</span><span class="total">${esc(totals.currency)} ${esc(totals.total)}</span>
      </div>` : '<div class="muted small" style="margin-top:6px">暂无可计算金额</div>'}
      ${(preview.notes || []).length ? `<div class="small" style="color:var(--warn)">${preview.notes.map(esc).join("；")}</div>` : ""}
      <div class="small" style="margin-top:6px">${preview.next_step || ""}</div>
      <div class="small muted" style="margin-top:4px">评分：${scoreItems}</div>
      <div class="btn-row">
        <button class="btn btn-sm btn-primary" data-action="create-quote" ${allowCreate && staff ? "" : "disabled"} title="${esc(createReason || "创建报价候选")}">创建报价候选（rev ${req.revision || 0}）</button>
        ${!allowCreate && createReason ? `<span class="small muted" style="align-self:center">不可创建原因：${esc(createReason)}</span>` : ""}
      </div>
      ${quotesHtml}
    </div>`);

    // confirmations
    const confs = d.confirmations || [];
    const confHtml = confs.length ? confs.map((c) => `<div class="conf-item">
        <div class="conv-top"><b>${esc(c.type)}</b> ${statusBadge(c.status)}</div>
        <div class="small">内容：<span class="mono">${esc(JSON.stringify(c.content))}</span></div>
        <div class="small">证据：${esc(c.evidence)} · 有效至 ${esc(shortTime(c.valid_until))} · 申请 ${esc((c.requested_by || "").slice(0, 6))} · 决定 ${esc((c.decided_by || "—").slice(0, 6))}</div>
        ${c.decision_reason ? `<div class="small muted">意见：${esc(c.decision_reason)}</div>` : ""}
        ${c.status === "PENDING" && staff ? `<div class="btn-row">
          <button class="btn btn-sm btn-primary" data-action="decide-conf" data-id="${esc(c.id)}" data-decision="approve">批准</button>
          <button class="btn btn-sm btn-danger" data-action="decide-conf" data-id="${esc(c.id)}" data-decision="reject">拒绝</button>
          ${c.type === "discount" && role !== "manager" ? '<span class="small muted" style="align-self:center">折扣需销售经理批准</span>' : ""}
        </div>` : ""}
      </div>`).join("") : '<div class="muted small">暂无确认记录</div>';
    const expires48 = state.clockNow ? new Date(new Date(state.clockNow).getTime() + 48 * 3600 * 1000).toISOString().replace(/\.\d+Z$/, "Z") : "2026-01-07T09:00:00Z";
    parts.push(`<div class="card"><h3>敏感确认 <span class="hint">折扣 / 库存 / 交期，均由企业侧带证据确认</span></h3>
      ${confHtml}
      ${staff ? `<details style="margin-top:8px"><summary class="small muted">提交确认凭据（有效至 ${esc(expires48)}）</summary>
        <div class="form-grid">
          <label>折扣基点 bps（3% = 300）<input id="disc-bps" type="number" value="300" min="1" max="10000"></label>
          <label>折扣证据<input id="disc-ev" value="客户来信要求 3% 折扣；业务员提交特例审批"></label>
          <div class="full"><button class="btn btn-sm" data-action="create-discount">提交折扣审批（需经理批准，不可自批）</button></div>
          <label>仓库<input id="st-wh" value="NB-01"></label>
          <label>库存状态<select id="st-status"><option value="available">available 可用</option><option value="out_of_stock">out_of_stock 缺货</option></select></label>
          <label class="full">库存证据<input id="st-ev" value="WMS 快照 #NB-20260105-001（示例）"></label>
          <div class="full"><button class="btn btn-sm" data-action="create-stock">提交库存确认（需库存权限）</button></div>
          <label>交期含义<select id="del-sem"><option value="ship">ship 发货</option><option value="arrive">arrive 送达</option></select></label>
          <label>绝对日期<input id="del-date" type="date" value="2026-01-09"></label>
          <label>支撑记录<input id="del-ref" value="SF-EXP-2026-0109"></label>
          <label>交期证据<input id="del-ev" value="客户原文 ship by Friday；业务员确认指 2026-01-09 发货"></label>
          <div class="full"><button class="btn btn-sm" data-action="create-delivery">提交交期确认（需库存权限）</button></div>
        </div>
      </details>` : ""}
    </div>`);

    // drafts
    const drafts = d.drafts || [];
    const draftsHtml = drafts.length ? drafts.map((dr) => {
      const edited = state.draftEdits[dr.id];
      const text = edited !== undefined ? edited : dr.content;
      const ob = dr.outbox;
      const isFollow = dr.purpose === "followup_1" || dr.purpose === "followup_2";
      let dispatchReason = "";
      if (d.do_not_contact) dispatchReason = "联系人已拒联，禁止外联";
      else if (d.control_mode === "BLOCKED") dispatchReason = "会话处于阻断状态";
      else if (isFollow && d.control_mode === "HUMAN") dispatchReason = "人工接管模式下不自动跟进";
      const canDispatch = staff && dr.status === "APPROVED" && !dispatchReason;
      return `<div class="draft-item">
        <div class="conv-top"><b>${esc(PURPOSE_LABEL[dr.purpose] || dr.purpose)}</b> ${statusBadge(dr.status)}</div>
        <div class="small muted">v${dr.version} · ${esc(dr.language)} · hash ${esc((dr.content_hash || "").slice(0, 10))} · ${dr.quote_id ? "绑定报价 " + esc(dr.quote_id.slice(0, 6)) : "无报价依赖"}${dr.cancel_reason ? " · " + esc(dr.cancel_reason) : ""}</div>
        <textarea data-draft-id="${esc(dr.id)}" ${dr.can_edit ? "" : "disabled"} rows="4">${esc(text)}</textarea>
        ${dr.status === "PENDING_APPROVAL" ? '<div class="small muted">未批准：不会进入发件箱。</div>' : ""}
        ${dispatchReason ? `<div class="small" style="color:var(--danger)">不可投递：${esc(dispatchReason)}</div>` : ""}
        <div class="btn-row">
          ${dr.can_edit && staff ? `<button class="btn btn-sm" data-action="draft-save" data-id="${esc(dr.id)}">保存修改（撤销旧批准）</button>` : ""}
          ${dr.status === "PENDING_APPROVAL" && staff ? `<button class="btn btn-sm btn-primary" data-action="draft-approve" data-id="${esc(dr.id)}">批准草稿</button>` : ""}
          ${dr.status === "APPROVED" && staff ? `<button class="btn btn-sm btn-primary" data-action="draft-dispatch" data-id="${esc(dr.id)}" ${canDispatch ? "" : "disabled"} title="${esc(dispatchReason || "投递到模拟发件箱")}">投递到模拟箱</button>` : ""}
          ${ob && ob.status === "UNKNOWN" ? `<button class="btn btn-sm" data-action="reconcile" data-id="${esc(ob.id)}">对账查询回执</button>` : ""}
          ${dr.status === "CANCELLED" ? `<span class="small muted" style="align-self:center">已取消，不会投递</span>` : ""}
        </div>
        ${ob ? `<div class="small muted" style="margin-top:4px">发件箱：${statusBadge(ob.status)} · 尝试 ${ob.attempts} · ${ob.delivered_at ? "送达 " + esc(shortTime(ob.delivered_at)) : ""}${ob.unknown_reason ? " · " + esc(ob.unknown_reason) : ""}${ob.blocked_reason ? " · " + esc(ob.blocked_reason) : ""} · key <span class="mono">${esc(ob.idempotency_key.slice(-18))}</span></div>` : ""}
      </div>`;
    }).join("") : '<div class="muted small">暂无草稿</div>';
    parts.push(`<div class="card"><h3>外发草稿与发件箱 <span class="hint">金额/条款由服务端模板写入</span></h3>${draftsHtml}</div>`);

    // observability
    const decs = d.decisions || [];
    if (decs.length) {
      parts.push(`<details class="card"><summary style="cursor:pointer;font-weight:600">观测与复盘（最近 ${decs.length} 条决策）</summary>
        ${decs.map((x) => `<div class="small" style="padding:6px 0;border-bottom:1px dashed #eef1f5">
          <div>${esc(shortTime(x.created_at))} · <b>${esc(ACTION_LABEL[x.final_action] || x.final_action)}</b> · 模型 ${esc(x.model_mode)}/${esc(x.model_name || "")} · trace <span class="mono">${esc((x.trace_id || "").slice(-8))}</span></div>
          <div class="muted">原因码：${esc((x.reason_codes || []).join(", "))}</div>
          ${((x.validation || {}).rejected || []).length ? `<div style="color:var(--warn)">被拒候选：${esc(JSON.stringify(x.validation.rejected))}</div>` : ""}
          ${(x.feedback || []).length ? `<div class="muted">反馈：${x.feedback.map((f) => esc(f.label)).join(", ")}</div>` : ""}
        </div>`).join("")}
      </details>`);
    }

    // knowledge & playbooks (compact)
    if (staff || role === "knowledge_editor") {
      const kb = state.knowledge || [];
      const pbs = state.playbooks || [];
      parts.push(`<details class="card"><summary style="cursor:pointer;font-weight:600">知识与经验（${kb.length} 篇知识 / ${pbs.length} 条经验）</summary>
        ${kb.map((k) => `<div class="small" style="padding:5px 0;border-bottom:1px dashed #eef1f5">
          <b>${esc(k.doc_key)}</b> ${esc(k.title)} ${statusBadge(k.status)} <span class="tag">${esc(k.disclosure_level)}</span> <span class="muted">v${k.version} 有效至 ${esc(k.effective_to || "长期")}</span>
          ${role === "manager" && k.status !== "PUBLISHED" ? `<button class="btn btn-sm" data-action="kb-publish" data-id="${esc(k.id)}">发布</button>` : ""}
          ${role === "manager" && k.status === "PUBLISHED" ? `<button class="btn btn-sm" data-action="kb-retire" data-id="${esc(k.id)}">撤回</button>` : ""}
          <div class="muted">${esc((k.body || "").slice(0, 120))}</div></div>`).join("")}
        ${pbs.map((p) => `<div class="small" style="padding:5px 0;border-bottom:1px dashed #eef1f5">
          <b>${esc(p.title)}</b> ${statusBadge(p.status)} <span class="muted">v${p.version} · ${esc(p.language)}</span>
          ${role === "manager" && p.status !== "PUBLISHED" ? `<button class="btn btn-sm" data-action="pb-publish" data-id="${esc(p.id)}">发布</button>` : ""}
          ${role === "manager" && p.status === "PUBLISHED" ? `<button class="btn btn-sm" data-action="pb-withdraw" data-id="${esc(p.id)}">撤回</button>` : ""}
          <div class="muted">${esc(p.suggested_reply || "")}</div></div>`).join("")}
      </details>`);
    }

    box.innerHTML = parts.join("");
  }

  async function loadKnowledge() {
    try {
      const [k, p] = await Promise.all([api("GET", "/knowledge"), api("GET", "/playbooks")]);
      state.knowledge = k.items || [];
      state.playbooks = p.items || [];
    } catch (e) { state.knowledge = []; state.playbooks = []; }
  }

  function findDraft(id) { return ((state.detail || {}).drafts || []).find((d) => d.id === id); }
  function findQuote(id) { return ((state.detail || {}).quotes || []).find((q) => q.id === id); }

  /* ---------------------------------------------------------------- actions */
  async function panelAction(el) {
    const action = el.dataset.action;
    const d = state.detail;
    if (!d) return;
    const convId = d.id;
    try {
      if (action === "locate") {
        el.preventDefault();
        window._scrollEvidenceRef = el.dataset.msg;
        const m = document.getElementById("msg-" + el.dataset.msg);
        if (m) m.scrollIntoView({ behavior: "smooth", block: "center" });
        return;
      }
      if (state.busy) return;
      state.busy = true;
      if (action === "takeover") {
        const reason = prompt("接管原因（必填）", "客户需求变更，人工跟进");
        if (!reason) return;
        await api("POST", "/conversations/" + convId + "/takeover", { reason, expected_version: d.version });
        toast("已接管：自动对话与旧计划已停止", "ok");
      } else if (action === "release") {
        const reason = prompt("解除接管原因（必填）", "已与客户沟通完毕，交回系统重算");
        if (!reason) return;
        const res = await api("POST", "/conversations/" + convId + "/release", { reason, expected_version: d.version });
        if (res.control_mode === "BLOCKED") toast("该联系人已拒联：拒联持续生效，无法恢复自动外联", "error");
        else { toast("已解除接管，正在重算（不恢复旧草稿）", "ok"); if (res.reevaluate_job_id) await waitJob(res.reevaluate_job_id); }
      } else if (action === "close-handoff") {
        const resolution = el.dataset.resolution;
        const reason = prompt("关闭原因（必填）", resolution === "won" ? "客户确认订单" : resolution === "lost" ? "客户选择其他供应商" : "已人工处理");
        if (!reason) return;
        await api("POST", "/handoffs/" + d.handoff.id + "/close", { resolution, reason });
        toast("交接卡已关闭", "ok");
      } else if (action === "correct-req") {
        const field = $("#corr-field").value;
        const raw = $("#corr-value").value.trim();
        const reason = $("#corr-reason").value.trim();
        if (!reason) { toast("请填写更正理由", "error"); return; }
        let value = raw;
        if (["quantity", "capacity_ml", "cartons", "discount_requested_bps"].includes(field)) value = raw === "" ? null : Number(raw.replace(/,/g, ""));
        if (field === "quantity_candidates") value = raw.split(/[,\s]+/).filter(Boolean).map(Number);
        if (raw === "" && !["quantity", "discount_requested_bps"].includes(field)) value = null;
        const res = await api("PATCH", "/conversations/" + convId + "/requirements", { field, value, reason, expected_version: d.version });
        toast("已更正并生成 rev " + res.revision + "；作废报价 " + res.invalidated_quotes.length + " 个、确认 " + res.invalidated_confirmations.length + " 条", "ok");
      } else if (action === "create-quote") {
        const res = await api("POST", "/conversations/" + convId + "/quotes", { revision: d.requirements_revision, policy_version: d.quote_preview.policy.version });
        toast("已创建报价候选 " + res.quote.short_no_display + "（PREVIEW）", "ok");
      } else if (action === "approve-quote") {
        await api("POST", "/quotes/" + el.dataset.id + "/approve", { content_hash: el.dataset.hash, expected_version: Number(el.dataset.version) });
        toast("报价已批准", "ok");
      } else if (action === "issue-quote") {
        const res = await api("POST", "/quotes/" + el.dataset.id + "/issue", { expected_version: Number(el.dataset.version) });
        toast("已签发 " + res.quote.short_no_display + " 并生成不可变正文草稿", "ok");
      } else if (action === "create-discount") {
        const bps = Number($("#disc-bps").value);
        await api("POST", "/conversations/" + convId + "/confirmations", {
          type: "discount", content: { discount_bps: bps }, evidence: $("#disc-ev").value || "折扣审批申请",
          valid_until: new Date(new Date(state.clockNow).getTime() + 48 * 3600 * 1000).toISOString().replace(/\.\d+Z$/, "Z"),
        });
        toast("折扣确认已提交待审（需经理批准，业务员不可自批）", "ok");
      } else if (action === "create-stock") {
        await api("POST", "/conversations/" + convId + "/confirmations", {
          type: "stock", content: { warehouse: $("#st-wh").value, status: $("#st-status").value },
          evidence: $("#st-ev").value || "库存核实记录",
          valid_until: new Date(new Date(state.clockNow).getTime() + 48 * 3600 * 1000).toISOString().replace(/\.\d+Z$/, "Z"),
        });
        toast("库存确认已提交", "ok");
      } else if (action === "create-delivery") {
        await api("POST", "/conversations/" + convId + "/confirmations", {
          type: "delivery", content: { semantics: $("#del-sem").value, date: $("#del-date").value, support_ref: $("#del-ref").value },
          evidence: $("#del-ev").value || "交期核实记录",
          valid_until: new Date(new Date(state.clockNow).getTime() + 48 * 3600 * 1000).toISOString().replace(/\.\d+Z$/, "Z"),
        });
        toast("交期确认已提交", "ok");
      } else if (action === "decide-conf") {
        const decision = el.dataset.decision;
        let reason = "";
        if (decision === "reject") { reason = prompt("拒绝原因（必填）", "不符合政策"); if (reason === null) return; }
        else reason = prompt("审批意见（可选）", "") || "";
        await api("POST", "/confirmations/" + el.dataset.id + "/decide", { decision, reason });
        toast(decision === "approve" ? "确认已批准" : "确认已拒绝", "ok");
      } else if (action === "draft-save") {
        const dr = findDraft(el.dataset.id);
        const ta = document.querySelector('textarea[data-draft-id="' + el.dataset.id + '"]');
        const content = ta ? ta.value : dr.content;
        const res = await api("PATCH", "/drafts/" + dr.id, { content, expected_version: dr.version, reason: "workbench edit" });
        delete state.draftEdits[dr.id];
        toast("草稿已保存为 v" + res.version + "，旧批准已撤销，需重新审批", "ok");
      } else if (action === "draft-approve") {
        const dr = findDraft(el.dataset.id);
        await api("POST", "/drafts/" + dr.id + "/approve", { content_hash: dr.content_hash, expected_version: dr.version, reason: "reviewed in workbench" });
        toast("草稿已批准（尚未投递）", "ok");
      } else if (action === "draft-dispatch") {
        const dr = findDraft(el.dataset.id);
        const simulate = $("#sink-mode").value;
        const res = await api("POST", "/drafts/" + dr.id + "/dispatch", { content_hash: dr.content_hash, expected_version: dr.version, simulate });
        if (res.duplicate) toast("重复点击：已返回既有发件事件（未重复发送）", "ok");
        else toast("已进入发件箱，等待 worker 投递…", "ok");
        state.busy = false;
        await afterJob(res.job_id, "投递任务已处理");
        return;
      } else if (action === "reconcile") {
        const reason = prompt("对账原因（必填）", "核对未知回执");
        if (!reason) return;
        const res = await api("POST", "/outbox/" + el.dataset.id + "/reconcile", { reason });
        toast(res.result.reconciled ? "对账完成：" + res.result.status : (res.result.note || "仍无回执，保持 UNKNOWN"), res.result.reconciled ? "ok" : "error");
      } else if (action === "kb-publish" || action === "kb-retire" || action === "pb-publish" || action === "pb-withdraw") {
        const id = el.dataset.id;
        const map = {
          "kb-publish": ["/knowledge/" + id + "/publish", "知识已发布"],
          "kb-retire": ["/knowledge/" + id + "/retire", "知识已撤回"],
          "pb-publish": ["/playbooks/" + id + "/publish", "经验已发布"],
          "pb-withdraw": ["/playbooks/" + id + "/withdraw", "经验已撤回（下一轮检索立即失效）"],
        };
        await api("POST", map[action][0], { note: "workbench review" });
        toast(map[action][1], "ok");
      }
      await refreshAll();
    } catch (e) {
      toast(errText(e), "error");
    } finally {
      state.busy = false;
    }
  }

  /* ---------------------------------------------------------------- static events */
  function setView(name) {
    const layout = document.querySelector(".layout");
    layout.dataset.view = name;
    $$(".mobile-tabs button").forEach((b) => b.classList.toggle("active", b.dataset.mobile === name));
  }

  function bindStaticEvents() {
    $("#identity-select").addEventListener("change", async (e) => {
      const alias = e.target.value;
      if (alias === (state.me && state.me.user.alias)) return;
      localStorage.removeItem("td_draft_edits");
      state.currentId = null; state.detail = null; state.draftEdits = {};
      await login(alias);
      toast("已切换为 " + alias, "ok");
    });
    $("#conv-filter").addEventListener("change", async (e) => { state.filter = e.target.value; await loadConversations(); });
    $("#btn-new-case").addEventListener("click", () => {
      state.threadId = newId("thread_");
      state.contactId = newId("buyer_");
      $("#new-thread-id").value = state.threadId;
      toast("已创建新案例标识，发送来信即生成独立会话（联系人 " + state.contactId + "）", "ok");
    });
    $("#simulate-preset").addEventListener("change", (e) => {
      if (e.target.value !== "custom") $("#inbound-body").value = e.target.value;
    });
    $("#btn-send-inbound").addEventListener("click", () => sendInbound());
    $("#btn-advance-1h").addEventListener("click", () => advanceClock(3600));
    $("#btn-advance-24h").addEventListener("click", () => advanceClock(86400));
    $("#sink-mode").addEventListener("change", async (e) => { if (e.target.dataset.noKeep) return; });
    $("#stock-mode").addEventListener("change", async (e) => {
      try { await api("POST", "/demo/adapters/stock-mode", { mode: e.target.value }); toast("库存适配器模式：" + e.target.value, "ok"); }
      catch (err) { toast(errText(err), "error"); }
    });
    $("#panel-content").addEventListener("click", (e) => {
      const el = e.target.closest("[data-action]");
      if (el) panelAction(el);
    });
    $("#panel-content").addEventListener("input", (e) => {
      const ta = e.target.closest("textarea[data-draft-id]");
      if (ta) state.draftEdits[ta.dataset.draftId] = ta.value;
    });
    $$(".mobile-tabs button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.mobile)));
  }

  async function sendInbound() {
    if (state.busy) return;
    const body = $("#inbound-body").value.trim();
    if (!body) { toast("请输入客户来信正文", "error"); return; }
    if (!state.threadId) {
      state.threadId = newId("thread_");
      $("#new-thread-id").value = state.threadId;
    }
    state.busy = true;
    const btn = $("#btn-send-inbound"); btn.disabled = true;
    try {
      const res = await api("POST", "/inbound", {
        channel_account: state.me.tenant.slug === "tenant-b" ? "demo_mail_b" : "demo_mail_a",
        external_thread_id: state.threadId, external_message_id: newId("m_"),
        external_contact_id: $("#new-thread-id").value.startsWith("thread_") ? (state.contactId || "buyer_" + state.threadId.slice(-6)) : "buyer_001",
        occurred_at: state.clockNow, body,
        contact_name: "Hans Mueller", contact_email: "hans.mueller@buyers.example", timezone: "Europe/Berlin",
      }, { "Idempotency-Key": newId("in-") });
      state.currentId = res.conversation_id;
      state.busy = false;
      btn.disabled = true;
      const job = await waitJob(res.job_id);
      if (job && job.state === "FAILED") toast("处理任务失败：" + (job.last_error || ""), "error");
      else toast("来信已受理并处理完成（v" + res.conversation_version + "）", "ok");
      $("#inbound-body").value = "";
      await refreshAll();
      await loadKnowledge();
      if (window.innerWidth <= 900) setView("chat");
    } catch (e) {
      toast(errText(e), "error");
    } finally {
      state.busy = false; btn.disabled = false;
    }
  }

  async function advanceClock(seconds) {
    if (state.busy) return;
    state.busy = true;
    try {
      const res = await api("POST", "/demo/clock/advance", { seconds });
      toast("演示时钟已推进至 " + res.clock.now + "，等待到期任务…", "ok");
      await sleep(900);
      await refreshAll();
      await sleep(900);
      await refreshAll(true);
    } catch (e) { toast(errText(e), "error"); }
    finally { state.busy = false; }
  }

  // patch loadDetail to also fetch knowledge for staff
  const _origLoadDetail = loadDetail;
  loadDetail = async function (background) {
    await _origLoadDetail(background);
    if (state.me && ["salesperson", "manager", "knowledge_editor"].includes(state.me.role)) {
      await loadKnowledge();
      if (state.detail) renderPanel();
    }
  };

  window.addEventListener("DOMContentLoaded", init);
  // expose small surface for automated UI checks
  window.__tradeDesk = { state, api, toast };
})();
