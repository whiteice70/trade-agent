"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

type Any = any;

const EVENT_TYPES = [
  "conversation.updated", "delivery.queued", "delivery.accepted", "delivery.sent", "delivery.unknown",
  "delivery.blocked", "delivery.bounced", "channel.synced", "outbound.paused", "outbound.resumed",
  "membership.disabled", "resync",
];

function money(minor: number | null | undefined, currency = "USD") {
  if (minor === null || minor === undefined) return "—";
  const sign = minor < 0 ? "-" : "";
  const abs = Math.abs(minor);
  return `${sign}${currency} ${Math.floor(abs / 100).toLocaleString("en-US")}.${String(abs % 100).padStart(2, "0")}`;
}

function statusClass(status: string) {
  if (["SENT", "DELIVERED", "DONE", "APPROVED", "ISSUED", "PUBLISHED", "AUTO", "QUALIFIED", "QUOTED"].includes(status)) return "ok";
  if (["ACCEPTED", "QUEUED", "PENDING", "PENDING_APPROVAL", "WAITING_HUMAN", "DISCOVERY", "REVIEW_REQUIRED", "UNKNOWN"].includes(status)) return "warn";
  if (["BLOCKED", "FAILED", "CANCELLED", "BOUNCED", "LOST", "EXPIRED", "REJECTED", "STALE_APPROVAL"].includes(status)) return "err";
  return "";
}

export default function WorkbenchPage() {
  const [me, setMe] = useState<Any | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [convs, setConvs] = useState<Any[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<Any | null>(null);
  const [stageFilter, setStageFilter] = useState("");
  const [search, setSearch] = useState("");
  const [tab, setTab] = useState<"conv" | "req" | "todo">("conv");
  const [sseState, setSseState] = useState("connecting");
  const [lastEventId, setLastEventId] = useState<string>("0");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [deliveryDetail, setDeliveryDetail] = useState<Any | null>(null);
  const [channels, setChannels] = useState<Any[]>([]);
  const [budget, setBudget] = useState<Any | null>(null);
  const [graphRun, setGraphRun] = useState<Any | null>(null);
  const [evidence, setEvidence] = useState<Any | null>(null);
  const [kq, setKq] = useState("");
  const [khits, setKhits] = useState<Any | null>(null);
  const [localEdit, setLocalEdit] = useState<{ id: string; text: string; version: number } | null>(null);
  const [conflict, setConflict] = useState<{ id: string; local: string; server: string } | null>(null);
  const refreshTimer = useRef<any>(null);
  const selectedRef = useRef<string | null>(null);
  selectedRef.current = selectedId;

  const toast = (msg: string) => { setNotice(msg); setError(""); window.setTimeout(() => setNotice((n) => (n === msg ? "" : n)), 3500); };

  const api = useCallback(async (path: string, opts: Any = {}) => {
    const method = (opts.method || "GET").toUpperCase();
    const headers: Any = { ...(opts.headers || {}) };
    if (opts.body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET" && me?.csrf_token) headers["X-CSRF-Token"] = me.csrf_token;
    if (opts.idem) headers["Idempotency-Key"] = opts.idem;
    const r = await fetch(path, {
      method, credentials: "include", headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    const text = await r.text();
    let data: Any = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = { raw: text }; }
    if (!r.ok) {
      if (r.status === 401) { setMe(null); }
      const err: Any = new Error(data?.message || `请求失败 (${r.status})`);
      err.status = r.status; err.data = data;
      throw err;
    }
    return data;
  }, [me?.csrf_token]);

  const loadMe = useCallback(async () => {
    try {
      const data = await fetch("/api/v2/me", { credentials: "include" });
      if (data.ok) setMe(await data.json()); else setMe(null);
    } catch { setMe(null); } finally { setAuthChecked(true); }
  }, []);

  const loadConvs = useCallback(async (preferId?: string | null) => {
    if (!me) return;
    const params = new URLSearchParams({ limit: "50" });
    if (stageFilter) params.set("stage", stageFilter);
    const data = await api(`/api/v2/conversations?${params.toString()}`);
    const items: Any[] = data.items || [];
    setConvs(items);
    const current = preferId || selectedRef.current;
    if (current && items.some((c) => c.id === current)) {
      // keep selection
    } else if (items.length > 0) {
      setSelectedId(items[0].id);
    } else {
      setSelectedId(null); setDetail(null);
    }
  }, [api, me, stageFilter]);

  const loadDetail = useCallback(async (id: string | null) => {
    if (!id || !me) { setDetail(null); return; }
    try {
      const data = await api(`/api/v2/conversations/${id}`);
      setDetail(data);
      setDeliveryDetail(null);
      setLocalEdit((cur) => {
        if (cur && cur.id !== id) return null;
        return cur;
      });
    } catch (e: Any) {
      if (e.status !== 401) setError(e.message);
    }
  }, [api, me]);

  const loadOps = useCallback(async () => {
    if (!me) return;
    const perms: string[] = me.permissions || [];
    try {
      if (perms.includes("channels:manage")) {
        const ch = await api("/api/v2/channels");
        setChannels(ch.items || []);
      }
      if (perms.includes("metrics:read")) {
        setBudget(await api("/api/v2/budget"));
      }
    } catch { /* panels degrade quietly */ }
  }, [api, me]);

  useEffect(() => { loadMe(); }, [loadMe]);
  useEffect(() => { if (me) { loadConvs(); loadOps(); loadDetail(selectedId); } }, [me, loadConvs, loadOps]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (me && selectedId) loadDetail(selectedId); }, [selectedId]); // eslint-disable-line react-hooks/exhaustive-deps

  // SSE with Last-Event-ID tracking + polling fallback. On reconnect the browser sends Last-Event-ID automatically;
  // an expired cursor yields a "resync" event and we refetch an authorized snapshot.
  useEffect(() => {
    if (!me) return;
    let es: EventSource | null = null;
    let closed = false;
    const refresh = () => {
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
      refreshTimer.current = setTimeout(() => {
        loadConvs(selectedRef.current); loadDetail(selectedRef.current); if (selectedRef.current) refreshDelivery(selectedRef.current);
      }, 250);
    };
    const connect = () => {
      if (closed) return;
      setSseState("connecting");
      es = new EventSource("/api/v2/events");
      es.onopen = () => setSseState("live");
      EVENT_TYPES.forEach((t) => {
        es!.addEventListener(t, (ev: any) => {
          if (ev.lastEventId) setLastEventId(ev.lastEventId);
          if (t === "resync") { loadConvs(selectedRef.current); loadDetail(selectedRef.current); return; }
          refresh(); loadOps();
        });
      });
      es.onerror = () => {
        setSseState("polling-fallback");
      };
    };
    connect();
    const poll = window.setInterval(() => {
      if (document.visibilityState === "visible") { loadConvs(selectedRef.current); loadDetail(selectedRef.current); refreshDelivery(selectedRef.current); }
    }, 8000);
    return () => { closed = true; if (es) es.close(); clearInterval(poll); if (refreshTimer.current) clearTimeout(refreshTimer.current); };
  }, [me, loadConvs, loadDetail, loadOps]); // eslint-disable-line react-hooks/exhaustive-deps

  const refreshDelivery = async (convId: string | null) => {
    if (!convId || !me) return;
    try {
      const d = await api(`/api/v2/conversations/${convId}`);
      setDetail(d);
      const latest = (d.deliveries || [])[0];
      if (latest) {
        try { setDeliveryDetail(await api(`/api/v2/deliveries/${latest.id}`)); } catch { /* ignore */ }
      }
    } catch { /* ignore */ }
  };

  async function run(label: string, fn: () => Promise<any>) {
    setBusy(label); setError("");
    try { const res = await fn(); return res; }
    catch (e: Any) {
      if (e.status === 409) {
        setError(`${e.data?.code || "CONFLICT"}：${e.message}（已保留本地编辑，请比较新版本）`);
      } else setError(`${e.data?.code ? e.data.code + "：" : ""}${e.message}`);
      return null;
    } finally { setBusy(""); }
  }

  async function afterMutate(id?: string | null) {
    await loadConvs(id || selectedRef.current);
    await loadDetail(id || selectedRef.current);
    await loadOps();
  }

  // ---------------- actions ----------------
  async function demoNewCase() {
    const ts = Date.now();
    const thread = `ui_${ts}`;
    const contact = `ui_buyer_${ts}`;
    const res = await run("新案例", async () => {
      const r = await api("/api/v1/inbound", {
        method: "POST", idem: `in-ui-${ts}-1`,
        body: { channel_account: "demo_mail_a", external_thread_id: thread, external_message_id: `${thread}__m1`,
          external_contact_id: contact, body: "Hi, could you quote 600 black 500 ml stainless bottles?",
          contact_name: "UI Buyer", contact_email: `${contact}@buyers.example`, timezone: "Europe/Berlin" },
      });
      return r;
    });
    if (res) { toast("已注入主线第 1 条消息，等待处理结果"); await loadConvs(res.conversation_id); setSelectedId(res.conversation_id); }
  }

  async function demoInject(kind: string) {
    if (!detail) return;
    const ts = Date.now();
    const texts: Any = {
      boxes: "Standard individual boxes, shipping to Germany. Please send a formal quote.",
      change: "Actually, make it 1,200, not 600.",
      stop: "Please stop contacting me.",
    };
    const res = await run("注入消息", async () => api("/api/v1/inbound", {
      method: "POST", idem: `in-ui-${ts}-${kind}`,
      body: { channel_account: detail.channel_account, external_thread_id: detail.external_thread_id,
        external_message_id: `${detail.external_thread_id}__ui_${kind}_${ts}`, external_contact_id: detail.contact?.external_contact_id || "ui_buyer",
        body: texts[kind] || texts.boxes, contact_name: detail.contact?.name || "UI Buyer",
        contact_email: detail.contact?.email || "ui_buyer@buyers.example", timezone: detail.contact?.timezone || "Europe/Berlin" },
    }));
    if (res) { toast("消息已提交，SSE/轮询将刷新处理结果"); await afterMutate(); }
  }

  async function advanceClock(seconds: number) {
    const res = await run("推进时钟", async () => api("/api/v1/demo/clock/advance", { method: "POST", body: { seconds } }));
    if (res) { toast(`演示时钟已推进 ${seconds}s`); await loadMe(); await afterMutate(); }
  }

  async function createQuote() {
    if (!detail) return;
    const res = await run("生成报价", async () => api(`/api/v1/conversations/${detail.id}/quotes`, {
      method: "POST", body: { revision: detail.requirements_revision, policy_version: detail.quote_preview?.policy?.version },
    }));
    if (res) { toast(`报价 Q${res.quote?.short_no} 已生成（草稿，待批准）`); await afterMutate(); }
  }

  async function approveQuote(q: Any) {
    const res = await run("批准报价", async () => api(`/api/v1/quotes/${q.id}/approve`, {
      method: "POST", body: { content_hash: q.commercial_hash, expected_version: q.version },
    }));
    if (res) { toast("报价已批准"); await afterMutate(); }
  }

  async function issueQuote(q: Any) {
    const res = await run("签发报价", async () => api(`/api/v1/quotes/${q.id}/issue`, {
      method: "POST", body: { expected_version: q.version },
    }));
    if (res) { toast("报价已签发，生成待审草稿"); await afterMutate(); }
  }

  async function approveDraft(d: Any) {
    const res = await run("批准草稿", async () => api(`/api/v1/drafts/${d.id}/approve`, {
      method: "POST", body: { content_hash: d.content_hash, expected_version: d.version, reason: "工作台人工批准" },
    }));
    if (res) { toast("草稿已批准（尚未投递）"); await afterMutate(); }
  }

  async function dispatchDraft(d: Any) {
    const res = await run("投递草稿", async () => api(`/api/v1/drafts/${d.id}/dispatch`, {
      method: "POST", idem: `ui-dispatch-${d.id}-${d.version}`,
      body: { content_hash: d.content_hash, expected_version: d.version },
    }));
    if (res) { toast("已进入投递队列，请核对渠道状态与回执"); await afterMutate(); }
  }

  async function startGraph(d: Any) {
    if (!detail) return;
    const res = await run("提交 Graph 审批", async () => api(`/api/v2/conversations/${detail.id}/graph-runs`, {
      method: "POST", body: { draft_id: d.id },
    }));
    if (res) { setGraphRun(res); toast(res.status === "WAITING_HUMAN" ? "Graph 已在人工审批点暂停" : `Graph 状态：${res.status}`); }
  }

  async function approveGraph(runId: string) {
    const res = await run("Graph 批准", async () => api(`/api/v2/graph-runs/${runId}/approve`, {
      method: "POST", body: { reason: "工作台人工批准" },
    }));
    if (res) { setGraphRun(res); toast(res.status === "DONE" ? "Graph 审批完成" : `Graph：${res.status} ${res.exit_reason || ""}`); await afterMutate(); }
  }

  async function saveDraft(d: Any) {
    if (!localEdit || localEdit.id !== d.id) return;
    try {
      setBusy("保存草稿"); setError("");
      const res = await api(`/api/v1/drafts/${d.id}`, {
        method: "PATCH", body: { content: localEdit.text, expected_version: localEdit.version },
      });
      setLocalEdit(null); setConflict(null);
      toast("草稿已保存为新版本（旧批准已清空，需要重新批准）");
      await afterMutate();
    } catch (e: Any) {
      if (e.status === 409) {
        // keep the user's unsaved local text; show the newer server version for comparison
        let serverText = d.content;
        try { const fresh = await api(`/api/v2/conversations/${detail.id}`); const freshDraft = (fresh.drafts || []).find((x: Any) => x.id === d.id); if (freshDraft) serverText = freshDraft.content; setDetail(fresh); } catch { /* ignore */ }
        setConflict({ id: d.id, local: localEdit.text, server: serverText });
        setError(`${e.data?.code || "STALE_VERSION"}：草稿已被他人更新，已保留你的本地文本，请比较新版本后再保存`);
      } else setError(e.message);
    } finally { setBusy(""); }
  }

  async function reconcileDelivery(id: string) {
    const res = await run("对账", async () => api(`/api/v2/deliveries/${id}/reconcile`, { method: "POST", body: { reason: "工作台人工对账（只核实，不重发）" } }));
    if (res) { toast(res.reconciled ? "已核实发出（SENT）" : `对账结果：${res.delivery_status}（不会重发）`); await afterMutate(); }
  }

  async function syncChannel(id: string) {
    const res = await run("同步邮箱", async () => api(`/api/v2/channels/${id}/sync`, { method: "POST", body: {} }));
    if (res) { toast(`同步完成：新事件 ${res.events_new}，重复 ${res.events_duplicate}，归档历史 ${res.archived_history}`); await loadOps(); await loadConvs(selectedRef.current); }
  }

  async function pauseOutbound() {
    const reason = window.prompt("停发原因（至少 4 个字符）", "工作台紧急停发演练");
    if (!reason) return;
    const res = await run("停发外发", async () => api("/api/v2/tenants/current/pause-outbound", { method: "POST", body: { reason } }));
    if (res) { toast(`已停发：取消排队 ${res.cancelled_queued} 条，在途邮件需对账`); await loadOps(); await afterMutate(); }
  }

  async function resumeOutbound() {
    const reason = window.prompt("恢复原因", "演练结束，经负责人确认恢复");
    if (!reason) return;
    const res = await run("恢复外发", async () => api("/api/v2/tenants/current/resume-outbound", { method: "POST", body: { reason, confirm: true } }));
    if (res) { toast(`已恢复外发；历史积压不会自动重发（未决 ${res.unresolved_deliveries} 条）`); await loadOps(); }
  }

  async function runEvidence() {
    const dec = detail?.decisions?.[0];
    if (!dec?.trace_id) { setError("暂无处理追踪"); return; }
    const res = await run("查看证据", async () => api(`/api/v2/conversations/${detail.id}/evidence/trace/${dec.trace_id}`));
    if (res) setEvidence(res);
  }

  async function searchKnowledge() {
    if (!kq.trim()) return;
    const res = await run("知识检索", async () => api(`/api/v2/knowledge/search?q=${encodeURIComponent(kq)}&sku=${encodeURIComponent(detail?.requirement?.fields?.sku || "")}`));
    if (res) setKhits(res);
  }

  async function logout() {
    try { await api("/auth/logout", { method: "POST", body: {} }); } catch { /* cookie may already be gone */ }
    window.location.href = "/login";
  }

  const filteredConvs = useMemo(() => convs.filter((c) => {
    if (!search.trim()) return true;
    const q = search.toLowerCase();
    return (c.contact?.name || "").toLowerCase().includes(q) || c.id.includes(q) || (c.stage || "").toLowerCase().includes(q);
  }), [convs, search]);

  if (!authChecked) return <main className="login-wrap"><div className="card">正在检查登录状态…</div></main>;
  if (!me) {
    return (
      <main className="login-wrap">
        <section className="login-card">
          <div className="brand">TradeDesk <span>Agent</span></div>
          <h1>需要登录</h1>
          <p className="muted">会话未建立或已失效。企业环境请使用单点登录；隔离演示环境可使用演示身份。</p>
          <a className="btn primary block" href="/auth/login?next=/workbench">企业单点登录（OIDC）</a>
          <a className="btn block" href="/login">前往登录页（含演示身份）</a>
        </section>
      </main>
    );
  }

  const perms: string[] = me.permissions || [];
  const canRespond = perms.includes("conversations:respond") || perms.includes("conversations:read");
  const f = me.features || {};
  const fields = detail?.requirement?.fields || {};
  const fieldOrder = ["sku", "capacity_ml", "color", "packaging", "destination_country", "quantity", "discount_bps", "date_text"];
  const labels: Any = { sku: "SKU/型号", capacity_ml: "容量(mL)", color: "颜色", packaging: "包装", destination_country: "目的国", quantity: "数量", discount_bps: "折扣(bp)", date_text: "日期原文" };

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">TradeDesk <span>Agent</span></div>
        <div className="top-meta">
          <span className="pill">{me.tenant?.name} · {me.role}</span>
          <span className="pill">{me.user?.name} ({me.user?.alias})</span>
          <span className="pill">{me.auth_method === "oidc" ? "OIDC 会话" : "演示会话"}</span>
          <span className="pill">模型：{f.model_mode}</span>
          <span className={"pill " + (f.outbound_mode === "graph" ? "warn" : "")}>外发：{f.outbound_mode} {f.outbound_enabled ? "开" : "关"}</span>
          {f.demo_clock && <span className="pill demo" data-testid="clock">演示时钟 {me.clock}</span>}
          <span className={"pill " + (sseState === "live" ? "ok" : "warn")} data-testid="sse-state">通知：{sseState === "live" ? "SSE 已连接" : "SSE 重连/轮询"}</span>
          <button className="btn small" onClick={logout}>退出</button>
        </div>
      </header>

      <div className="tabs">
        {(["conv", "req", "todo"] as const).map((t) => (
          <button key={t} data-testid={`tab-${t}`} className={"btn small " + (tab === t ? "active" : "")} onClick={() => setTab(t)}>
            {t === "conv" ? "对话" : t === "req" ? "需求与报价" : "待办与投递"}
          </button>
        ))}
      </div>

      {error && <div className="banner error" data-testid="error-banner">{error}</div>}
      {notice && <div className="banner ok" data-testid="notice-banner">{notice}</div>}

      <main className="workbench">
        {/* ---------------- inbox ---------------- */}
        <section className={"col " + (tab !== "conv" ? "mobile-hidden" : "")}>
          <div className="card">
            <h3>收件箱 <span className="tag">{filteredConvs.length}</span></h3>
            <div className="inbox-filters">
              <select value={stageFilter} onChange={(e) => { setStageFilter(e.target.value); }} aria-label="阶段筛选">
                <option value="">全部阶段</option>
                {["NEW", "DISCOVERY", "QUALIFIED", "QUOTED", "NEGOTIATING", "WON", "LOST"].map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
              <input placeholder="搜索姓名/阶段" value={search} onChange={(e) => setSearch(e.target.value)} />
              <button className="btn small" onClick={() => loadConvs(selectedRef.current)}>刷新</button>
            </div>
            <div className="stack">
              {filteredConvs.length === 0 && <div className="empty">暂无可处理的会话。{f.demo_routes ? "点击下方“新案例（主线第 1 条）”开始。" : "等待邮箱同步。"}</div>}
              {filteredConvs.map((c) => (
                <button key={c.id} data-testid={`conv-${c.id}`} className={"conv-item " + (c.id === selectedId ? "active" : "")} onClick={() => { setSelectedId(c.id); setLocalEdit(null); setConflict(null); setGraphRun(null); setEvidence(null); setTab("conv"); }}>
                  <div className="row between">
                    <span className="name">{c.contact?.name || "未命名联系人"} {c.contact?.do_not_contact && <span className="tag err">已拒联</span>}</span>
                    <span className={"tag " + statusClass(c.stage)}>{c.stage}</span>
                  </div>
                  <div className="sub">下一步：{c.next_action} · 优先级 {c.priority_score}</div>
                  <div className="row small muted"><span>控制：{c.control_mode}</span><span>来信序号：{c.last_inbound_seq}</span><span>{c.last_inbound_at || ""}</span></div>
                </button>
              ))}
            </div>
          </div>

          {f.demo_routes && (
            <div className="card" data-testid="demo-controls">
              <h3>演示控制 <span className="tag">仅隔离演示环境</span></h3>
              <div className="row">
                <button className="btn small primary" data-testid="demo-new-case" disabled={!!busy} onClick={demoNewCase}>新案例（主线第 1 条）</button>
                <button className="btn small" data-testid="demo-inject-boxes" disabled={!detail || !!busy} onClick={() => demoInject("boxes")}>主线第 2 条（包装/德国/正式报价）</button>
                <button className="btn small" data-testid="demo-inject-change" disabled={!detail || !!busy} onClick={() => demoInject("change")}>客户改口：1,200</button>
                <button className="btn small danger" data-testid="demo-inject-stop" disabled={!detail || !!busy} onClick={() => demoInject("stop")}>客户拒联</button>
              </div>
              <div className="row" style={{ marginTop: 6 }}>
                <button className="btn small" disabled={!!busy} onClick={() => advanceClock(3600)}>推进时钟 +1h</button>
                <button className="btn small" disabled={!!busy} onClick={() => advanceClock(86400)}>+24h（候选跟进）</button>
                <button className="btn small" disabled={!!busy} onClick={() => advanceClock(172800)}>+48h</button>
              </div>
              <p className="small muted" style={{ margin: "6px 0 0" }}>所有演示按钮都调用真实 API；不会把预制结果直接塞进前端。</p>
            </div>
          )}

          <div className="card">
            <h3>身份与能力</h3>
            <dl className="kv">
              <dt>租户</dt><dd>{me.tenant?.name} ({me.tenant?.slug})</dd>
              <dt>角色</dt><dd>{me.role}</dd>
              <dt>权限</dt><dd className="small">{perms.join(", ") || "—"}</dd>
              <dt>图版本</dt><dd>{f.graph_version}</dd>
              <dt>向量检索</dt><dd>{String(f.vector_search)}</dd>
              <dt>只读 MCP</dt><dd>{String(f.mcp_readonly)}</dd>
            </dl>
          </div>
        </section>

        {/* ---------------- conversation / requirement ---------------- */}
        <section className={"col " + (tab === "todo" ? "mobile-hidden" : "")}>
          {!detail && <div className="card"><div className="empty">选择左侧会话，或创建新案例。</div></div>}
          {detail && (
            <>
              <div className="card" data-testid="conv-header">
                <div className="row between">
                  <div>
                    <h3 style={{ marginBottom: 4 }}>会话 · {detail.contact?.name} <span className={"tag " + statusClass(detail.stage)}>{detail.stage}</span></h3>
                    <div className="small muted">{detail.contact?.email} · 线程 {detail.external_thread_id} · 渠道 {detail.channel_account}</div>
                  </div>
                  <div className="row">
                    <span className="tag">控制 {detail.control_mode}</span>
                    <span className="tag">修订 r{detail.requirements_revision}</span>
                    <span className={"tag " + (detail.priority_band === "high" ? "warn" : "")}>评分 {detail.priority_score}</span>
                  </div>
                </div>
                <div className="row small" style={{ marginTop: 6 }}>
                  <span>下一步：<strong data-testid="next-action">{detail.next_action}</strong></span>
                  {detail.contact?.do_not_contact && <span className="tag err">已拒联（任何释放都不能解除）</span>}
                  {detail.active_quote_id && <span className="tag info">活动报价 {detail.active_quote_id.slice(0, 6)}</span>}
                </div>
                {(detail.notices || []).slice(0, 3).map((n: Any) => (
                  <div key={n.id} className="banner warn" style={{ marginTop: 6 }}>{n.body}</div>
                ))}
              </div>

              <div className={"card " + (tab === "conv" ? "" : "")} style={tab === "req" ? { display: "none" } : undefined}>
                <h3>消息时间线 <span className="tag">{detail.timeline?.length || 0} 条</span></h3>
                <div className="stack scroll-box" data-testid="timeline">
                  {(detail.timeline || []).map((m: Any) => (
                    <div key={m.id} className={"msg " + (m.direction === "inbound" ? "customer" : m.direction === "internal_note" ? "internal" : "outbound")}>
                      <div className="meta">
                        <span>{m.direction === "inbound" ? "客户来信" : m.direction === "internal_note" ? "内部中文摘要/备注（绝不外发）" : "我方外发"} · M{m.seq}</span>
                        <span>{m.created_at}</span>
                      </div>
                      <div className="body">{m.body}</div>
                      {m.delivery_status && <div className="small muted">投递：{m.delivery_status}</div>}
                    </div>
                  ))}
                  {(detail.timeline || []).length === 0 && <div className="empty">暂无消息</div>}
                </div>
              </div>

              <div className="card" data-testid="requirement-card" style={(tab === "todo") ? { display: "none" } : undefined}>
                <h3>需求卡 <span className="tag">原始值 → 规范化值 · 来源证据</span></h3>
                {fieldOrder.map((k) => {
                  const v = fields[k];
                  const ev = (detail.evidence || []).filter((e: Any) => e.field === k && e.status === "confirmed").slice(-1)[0];
                  return (
                    <div className="field-line" key={k}>
                      <span className="muted">{labels[k]}</span>
                      <span style={{ textAlign: "right", maxWidth: "70%" }}>
                        <strong>{v === null || v === undefined || v === "" ? "—" : String(v)}</strong>
                        {ev?.span && <span className="evidence" style={{ display: "block", marginTop: 2 }}>“{ev.span}” ← {ev.message_ref || ev.message_id?.slice(0, 6)} · {ev.op} / {ev.confidence}</span>}
                      </span>
                    </div>
                  );
                })}
                <div className="row small" style={{ marginTop: 6 }}>
                  <span className="muted">缺项：</span>
                  {(detail.missing || []).length === 0 ? <span className="tag ok">无</span> : detail.missing.map((m: string) => <span key={m} className="tag warn">{m}</span>)}
                </div>
                {(detail.requirement?.conflicts || []).length > 0 && (
                  <div className="banner warn">冲突：{detail.requirement.conflicts.map((c: Any, i: number) => <span key={i} className="tag warn">{c.type || c.field}:{c.field}</span>)}</div>
                )}
                <div className="row" style={{ marginTop: 8 }}>
                  <button className="btn small primary" data-testid="create-quote" disabled={!!busy || !canRespond} onClick={createQuote}>按当前需求生成报价</button>
                  <button className="btn small" data-testid="view-evidence" disabled={!detail.decisions?.length} onClick={runEvidence}>查看本轮证据/工具/费用</button>
                </div>
                {evidence && (
                  <div className="evidence" data-testid="evidence-box" style={{ marginTop: 8, maxHeight: 180, overflow: "auto" }}>
                    <div>trace_id: {evidence.trace_id}</div>
                    {(evidence.decisions || []).map((d: Any, i: number) => (
                      <div key={i}>决策#{d.id?.slice(0, 6)} 模型={d.model_mode}/{d.model_name} 动作={d.final_action} 原因={(d.reason_codes || []).join(",")}{d.validation?.rejected?.length ? ` · 拒绝变更 ${d.validation.rejected.length} 条` : ""}</div>
                    ))}
                    {(evidence.runs || []).map((r: Any) => <div key={r.id}>run：{r.model_name} {r.status} 费用 {r.cost_micros ?? "—"}µs（{r.cost_source}）耗时 {r.duration_ms}ms</div>)}
                  </div>
                )}
              </div>

              {tab !== "todo" && (
                <div className="card" data-testid="quote-card">
                  <h3>报价规则与试算 <span className="tag">策略 {detail.quote_preview?.policy?.version || "—"}</span></h3>
                  <div className="row small">
                    {(detail.quote_preview?.policy?.tiers || []).map((t: Any, i: number) => (
                      <span key={i} className="tag">{t.min_qty}{t.max_qty ? `–${t.max_qty}` : "+"} 只：{money(t.unit_price_minor, detail.quote_preview?.policy?.currency)}/只</span>
                    ))}
                  </div>
                  <dl className="kv" style={{ marginTop: 6 }}>
                    <dt>产品/数量</dt><dd>{detail.quote_preview?.product?.sku || "—"} × {fields.quantity ?? "—"} 只 {detail.quote_preview?.product?.name ? `（${detail.quote_preview.product.name}）` : ""}</dd>
                    <dt>箱数</dt><dd>{detail.quote_preview?.cartons ?? "—"} 箱</dd>
                    <dt>原价/总额</dt><dd>{detail.quote_preview?.totals ? <><span className="quote-total">{money(detail.quote_preview.totals.total_minor, detail.quote_preview.totals.currency)}</span> <span className="small muted">原价 {money(detail.quote_preview.totals.subtotal_minor, detail.quote_preview.totals.currency)} · {detail.quote_preview.totals.incoterm}</span></> : "—（待补齐/核实）"}</dd>
                    <dt>对外可报</dt><dd>{detail.quote_preview?.public_price_allowed ? <span className="tag ok">允许（仍需批准）</span> : <span className="tag err">禁止对外</span>}</dd>
                  </dl>
                  {(detail.quote_preview?.blockers || []).length > 0 && (
                    <div className="row" style={{ marginTop: 6 }}>
                      {detail.quote_preview.blockers.map((b: string) => <span key={b} className="tag err">{b}</span>)}
                    </div>
                  )}
                  <div className="divider" />
                  <div className="stack">
                    {(detail.quotes || []).length === 0 && <div className="empty">尚无报价。补齐需求后点击“生成报价”。</div>}
                    {(detail.quotes || []).map((q: Any) => (
                      <div className="quote-card" key={q.id} data-testid={`quote-${q.id}`}>
                        <div className="row between">
                          <strong>{q.short_no_display} · {q.sku} × {q.quantity} 只</strong>
                          <span className={"tag " + statusClass(q.status)}>{q.status}</span>
                        </div>
                        <div className="row small">
                          <span>单价 {money(q.unit_price_minor, q.currency)}</span>
                          <span>折扣 {(q.discount_bps / 100).toFixed(2)}%</span>
                          <span>总额 <strong>{money(q.total_minor, q.currency)}</strong></span>
                          <span>{q.incoterm} {q.incoterm_place}</span>
                        </div>
                        <div className="small muted">政策 {q.policy_version} · 有效期至 {q.expires_at || "—"} · 商业哈希 {q.commercial_hash?.slice(0, 10)}</div>
                        {(q.blockers || []).length > 0 && <div className="blocker">阻断：{q.blockers.join(", ")}</div>}
                        <div className="row" style={{ marginTop: 6 }}>
                          {q.status === "PREVIEW" && <button className="btn small primary" disabled={!!busy} onClick={() => approveQuote(q)}>批准报价（核验总额）</button>}
                          {q.status === "APPROVED" && <button className="btn small primary" disabled={!!busy} onClick={() => issueQuote(q)}>签发并生成待审草稿</button>}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}
        </section>

        {/* ---------------- right: drafts/deliveries/ops ---------------- */}
        <section className={"col " + (tab === "conv" ? "mobile-hidden" : "")}>
          {detail && (
            <>
              {tab !== "req" && (
                <>
                  <div className="card" data-testid="draft-card">
                    <h3>草稿与人工审核 <span className="tag">未批准不得外发</span></h3>
                    {(detail.drafts || []).length === 0 && <div className="empty">暂无草稿。澄清/报价签发后生成待审草稿。</div>}
                    {(detail.drafts || []).map((d: Any) => (
                      <div key={d.id} className="quote-card" style={{ marginBottom: 8 }} data-testid={`draft-${d.id}`}>
                        <div className="row between">
                          <strong>{d.purpose}</strong>
                          <span className={"tag " + statusClass(d.status)}>{d.status}</span>
                        </div>
                        <div className="small muted">v{d.version} · 哈希 {d.content_hash?.slice(0, 10)} · {d.approved_by ? `批准人 ${d.approved_by}` : "未批准"}</div>
                        {localEdit?.id === d.id ? (
                          <>
                            <textarea className="draft-text" data-testid="draft-editor" value={localEdit!.text} onChange={(e) => setLocalEdit({ ...localEdit!, text: e.target.value })} />
                            <div className="row" style={{ marginTop: 6 }}>
                              <button className="btn small primary" disabled={!!busy} onClick={() => saveDraft(d)}>保存草稿</button>
                              <button className="btn small" onClick={() => { setLocalEdit(null); setConflict(null); }}>放弃本地修改</button>
                            </div>
                            {conflict && conflict.id === d.id && (
                              <div className="banner warn" data-testid="draft-conflict">
                                检测到新版本（409）。你的本地文本已保留，未覆盖。以下为服务器最新版本，请比较后再决定：
                                <div className="evidence" style={{ marginTop: 4 }}>{conflict.server}</div>
                                <div className="row" style={{ marginTop: 4 }}>
                                  <button className="btn small" onClick={() => { setConflict(null); setDetail(detail); }}>知道了，继续编辑本地文本</button>
                                  <button className="btn small danger" onClick={() => { setLocalEdit({ id: d.id, text: conflict.server, version: d.version }); setConflict(null); }}>采用服务器版本</button>
                                </div>
                              </div>
                            )}
                          </>
                        ) : (
                          <>
                            <div className="evidence" style={{ marginTop: 4 }} data-testid={`draft-content-${d.id}`}>{d.content}</div>
                            {d.cancel_reason && <div className="small" style={{ color: "var(--err)" }}>取消原因：{d.cancel_reason}</div>}
                            <div className="row" style={{ marginTop: 6 }}>
                              {d.can_edit && canRespond && <button className="btn small" data-testid={`edit-draft-${d.id}`} onClick={() => setLocalEdit({ id: d.id, text: d.content, version: d.version })}>编辑</button>}
                              {d.status === "PENDING_APPROVAL" && <button className="btn small primary" data-testid={`approve-draft-${d.id}`} disabled={!!busy} onClick={() => approveDraft(d)}>批准草稿</button>}
                              {d.status === "PENDING_APPROVAL" && <button className="btn small" data-testid={`graph-draft-${d.id}`} disabled={!!busy} onClick={() => startGraph(d)}>提交 Graph 人工审批</button>}
                              {d.status === "APPROVED" && <button className="btn small primary" data-testid={`dispatch-draft-${d.id}`} disabled={!!busy} onClick={() => dispatchDraft(d)}>批准投递（受控渠道）</button>}
                            </div>
                          </>
                        )}
                      </div>
                    ))}
                    {graphRun && (
                      <div className="banner info" data-testid="graph-panel">
                        Graph {graphRun.graph_version}：<strong>{graphRun.status}</strong>{graphRun.exit_reason ? ` · ${graphRun.exit_reason}` : ""}
                        <div className="small">等待动作：{graphRun.pending_action || "—"} · 输入修订 r{graphRun.input_revision} · 来信序号 {graphRun.inbound_seq}</div>
                        {graphRun.status === "WAITING_HUMAN" && <button className="btn small primary" data-testid="graph-approve" disabled={!!busy} onClick={() => approveGraph(graphRun.run_id)}>按所见内容批准并恢复 Graph</button>}
                        {graphRun.status === "BLOCKED" && <div className="small" style={{ color: "var(--err)" }}>旧批准已失效：{graphRun.refusals?.[0]?.detail || graphRun.exit_reason}</div>}
                      </div>
                    )}
                  </div>
                </>
              )}

              <div className="card" data-testid="delivery-card">
                <h3>投递与回执 <span className="tag">ACCEPTED ≠ 送达；只有核实 SENT 才起算跟进</span></h3>
                {(detail.deliveries || []).length === 0 && <div className="empty">暂无投递记录</div>}
                <div className="stack">
                  {(detail.deliveries || []).map((o: Any) => (
                    <div className="delivery-card" key={o.id} data-testid={`delivery-${o.id}`}>
                      <div className="row between">
                        <span className="small"><strong>{o.purpose}</strong> · {o.id.slice(0, 6)}</span>
                        <span className={"tag " + statusClass(o.delivery_status || o.status)}>{o.delivery_status || o.status}</span>
                      </div>
                      <div className="small muted">尝试 {o.attempts} 次 · 投递键 {String(o.idempotency_key || "").slice(0, 24)}…</div>
                      {(o.blocked_reason || o.unknown_reason) && <div className="small" style={{ color: "var(--err)" }}>原因：{o.blocked_reason || o.unknown_reason}</div>}
                      <div className="row" style={{ marginTop: 4 }}>
                        <button className="btn small" onClick={async () => { try { setDeliveryDetail(await api(`/api/v2/deliveries/${o.id}`)); } catch (e: Any) { setError(e.message); } }}>查看回执证据</button>
                        {["deliveries:reconcile", "audit:read"].some((p) => perms.includes(p)) && (
                          <button className="btn small" data-testid={`reconcile-${o.id}`} disabled={!!busy} onClick={() => reconcileDelivery(o.id)}>对账（只核实，不重发）</button>
                        )}
                      </div>
                      {deliveryDetail?.id === o.id && (
                        <div className="evidence" style={{ marginTop: 6 }} data-testid="delivery-detail">
                          <div>状态：{deliveryDetail.delivery_status} · 受理 {deliveryDetail.accepted_at || "—"} · 发出 {deliveryDetail.sent_at || "—"} · 送达 {deliveryDetail.delivered_at || "—"}</div>
                          {(deliveryDetail.attempts || []).map((a: Any) => (
                            <div key={a.id}>尝试#{a.attempt_no} {a.status} · 来源 {a.result_source || "—"} · 受理 {a.accepted_at || "—"} · 发出 {a.sent_at || "—"} {a.provider_ref ? `· ref ${String(a.provider_ref).slice(0, 12)}` : ""}</div>
                          ))}
                          {(deliveryDetail.timeline || []).map((t: Any, i: number) => <div key={i}><span className="timeline-dot" />{t.at} · {t.event} · {t.status}</div>)}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>

              <div className="card">
                <h3>知识检索 <span className="tag">只返回已发布公开文档</span></h3>
                <div className="row">
                  <input style={{ flex: 1, padding: "6px 8px", border: "1px solid var(--line)", borderRadius: 8 }} placeholder="例如 dishwasher safe / 容量" value={kq} onChange={(e) => setKq(e.target.value)} />
                  <button className="btn small primary" disabled={!!busy} onClick={searchKnowledge}>检索</button>
                </div>
                {khits && (
                  <div className="stack" style={{ marginTop: 6 }}>
                    {(khits.citations || []).length === 0 && <div className="empty">没有可用依据：应转人工核实，不得拼凑承诺。{khits.debug?.degraded ? `（${khits.debug.degraded}）` : ""}</div>}
                    {(khits.citations || []).map((c: Any, i: number) => (
                      <div key={i} className="evidence"><strong>{c.doc_key} v{c.doc_version} · {c.title}</strong><div>{c.excerpt}</div><span className="muted">来源 {c.source}</span></div>
                    ))}
                    {khits.debug?.degraded && <div className="small muted">降级：{khits.debug.degraded}（FTS {khits.debug.fts_hits} / 向量 {khits.debug.vector_hits}）</div>}
                  </div>
                )}
              </div>
            </>
          )}

          {/* ops panels (always right column) */}
          {perms.includes("channels:manage") && (
            <div className="card" data-testid="channels-card">
              <h3>渠道健康 <span className="tag">{channels.length} 个账号</span></h3>
              {channels.map((a: Any) => (
                <div key={a.id} className="delivery-card" style={{ marginBottom: 6 }}>
                  <div className="row between">
                    <strong className="small">{a.account_key}</strong>
                    <span className={"tag " + (a.health?.state === "connected" ? "ok" : "warn")}>{a.health?.state}</span>
                  </div>
                  <div className="small muted">{a.channel} · 上次同步 {a.health?.last_sync_at || "从未"} · 待处理来信 {a.health?.pending_inbound_jobs} · 需分流 {a.health?.inbound_failed_or_triaged}</div>
                  {(a.health?.recent_failures || []).map((x: Any, i: number) => <div key={i} className="small" style={{ color: "var(--err)" }}>{x.folder}: {x.error}</div>)}
                  {a.channel !== "simulated_mail" && <button className="btn small" style={{ marginTop: 4 }} disabled={!!busy} onClick={() => syncChannel(a.id)}>唤醒增量同步</button>}
                  {a.channel === "simulated_mail" && <div className="small muted">本地模拟渠道：未接通真实邮箱，仅隔离测试。</div>}
                </div>
              ))}
              <div className="row" style={{ marginTop: 4 }}>
                <button className="btn small danger" data-testid="pause-outbound" disabled={!!busy} onClick={pauseOutbound}>租户停发外发</button>
                <button className="btn small" data-testid="resume-outbound" disabled={!!busy} onClick={resumeOutbound}>恢复外发</button>
              </div>
            </div>
          )}

          {budget && (
            <div className="card" data-testid="budget-card">
              <h3>模型预算 <span className="tag">{budget.billing_day}</span></h3>
              <dl className="kv">
                <dt>限额</dt><dd>{money(budget.limit_micros ? budget.limit_micros / 10000 : 0, "USD")}（µ$ {budget.limit_micros}）</dd>
                <dt>已用</dt><dd>{budget.used_pct}%（预留 {budget.reserved_micros} · 已结算 {budget.settled_micros} · 未知 {budget.unknown_micros}）</dd>
                <dt>告警</dt><dd>{budget.alert || "正常"} {budget.exhausted && <span className="tag err">已耗尽</span>}</dd>
              </dl>
            </div>
          )}
        </section>
      </main>
    </div>
  );
}
