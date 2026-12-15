"""Reproducible service-level demo scenarios (shared by CLI `demo` and docs)."""
from __future__ import annotations

import copy
import shutil
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from . import dbutil
from .adapters.clock import DEMO_START
from .agent.budget import BudgetGuard
from .agent.model_client import LiveModel, ReplayModel, RulesModel
from .api import serializers as S
from .config import Settings
from .context import AppContext
from .db import Database
from .domain.quote_policy import evaluate_quote
from .domain.requirements import compute_missing
from .models import (
    Confirmation,
    Contact,
    Conversation,
    Draft,
    Handoff,
    Job,
    Membership,
    Notice,
    Outbox,
    Quote,
    Requirement,
    SinkReceipt,
    User,
)
from .services import confirmations as confirmations_svc
from .services import drafts as drafts_svc
from .services import handoffs as handoffs_svc
from .services import quotes as quotes_svc
from .services.audit import audit
from .services.common import build_quote_ctx
from .services.inbound import receive_inbound
from .telemetry.logging import configure_logging
from .worker.runner import drain, run_one_job


def make_isolated_env(base: Settings | None = None, *, log: bool = True) -> tuple[AppContext, Settings, Path]:
    """Create an isolated database + demo clock + log dir. Never touches the main inbox."""
    base = base or Settings.from_env()
    tmp = Path(tempfile.mkdtemp(prefix="trade_demo_"))
    s = copy.copy(base)
    s.base_dir = base.base_dir
    s.database_url = "sqlite:///" + (tmp / "demo_isolated.sqlite3").as_posix()
    s.app_env = "demo"
    s.clock_mode = "demo"
    s.model_mode = "rules"
    s.channel_mode = "local_sink"
    s.var_dir_override = tmp
    if log:
        configure_logging(s.log_dir)
    dbutil.upgrade_db(s, "head")
    ctx = AppContext(s)
    from .seed import seed_demo

    seed_demo(ctx, "trade_demo")
    return ctx, s, tmp


def _member(db: Session, alias: str) -> tuple[User, Membership]:
    u = db.query(User).filter(User.alias == alias).one()
    m = db.query(Membership).filter(Membership.user_id == u.id).one()
    return u, m


def _inbound(ctx: AppContext, *, thread: str, mid: str, body: str, contact_id: str = "buyer_001",
             account: str = "demo_mail_a", contact_name: str | None = None, timezone: str | None = "Europe/Berlin",
             occurred_at: str = "2026-01-05T09:00:00Z") -> dict:
    return receive_inbound(ctx, {
        "channel_account": account, "external_thread_id": thread, "external_message_id": mid,
        "external_contact_id": contact_id, "body": body, "occurred_at": occurred_at,
        "contact_name": contact_name or "Hans Mueller", "contact_email": f"{contact_id}@buyers.example",
        "timezone": timezone,
    })


def _conv_state(ctx: AppContext, conv_id: str) -> dict:
    with ctx.db.session() as db:
        conv = db.get(Conversation, conv_id)
        rev = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
        fields = rev.fields if rev else {}
        signals = rev.signals if rev else {}
        conflicts = rev.conflicts if rev else []
        now = ctx.clock.now(db)
        qctx = build_quote_ctx(db, conv.tenant_id, conv.id, fields, signals, conflicts, now)
        preview = evaluate_quote(qctx, now)
        return {
            "stage": conv.stage, "control_mode": conv.control_mode, "next_action": conv.next_action,
            "score": conv.priority_score, "band": conv.priority_band, "version": conv.version,
            "revision": rev.revision if rev else 0, "fields": fields, "signals": signals,
            "missing": compute_missing(fields), "conflicts": conflicts, "preview": preview,
            "owner_id": conv.owner_id, "active_quote_id": conv.active_quote_id,
        }


def run_main_scenario(ctx: AppContext) -> dict:
    thread = "thread_" + uuid.uuid4().hex[:8]
    steps: list[dict] = []
    alice_id = manager_id = None

    # ---- Step 1
    r1 = _inbound(ctx, thread=thread, mid="m_001", body="Hi, could you quote 600 black 500 ml stainless bottles?")
    drain(ctx)
    conv_id = r1["conversation_id"]
    st = _conv_state(ctx, conv_id)
    assert st["fields"]["quantity"] == 600 and st["fields"]["capacity_ml"] == 500 and st["fields"]["color"] == "black"
    assert st["missing"] == ["packaging", "destination_country"], st["missing"]
    assert st["score"] == 35 and st["stage"] == "DISCOVERY", (st["score"], st["stage"])
    with ctx.db.session() as db:
        drafts = db.query(Draft).filter_by(conversation_id=conv_id, purpose="clarification").all()
        assert len(drafts) == 1 and drafts[0].status == "PENDING_APPROVAL"
        draft_text = drafts[0].content
        drafts[0].status = "APPROVED"
        drafts[0].approved_by = None
        drafts[0].approved_hash = drafts[0].content_hash
        drafts[0].approved_at = ctx.clock.now(db)
    steps.append({"step": 1, "action": "inbound M1 + worker", "stage": st["stage"], "score": st["score"],
                  "missing": st["missing"], "fields": {k: st["fields"].get(k) for k in ("quantity", "capacity_ml", "color", "sku")},
                  "clarification_draft": draft_text})

    # ---- Step 2
    _inbound(ctx, thread=thread, mid="m_002", body="Standard individual boxes, shipping to Germany. Please send a formal quote.")
    drain(ctx)
    st = _conv_state(ctx, conv_id)
    assert st["score"] == 75 and st["stage"] == "QUALIFIED", (st["score"], st["stage"])
    assert st["fields"]["packaging"] == "standard_box" and st["fields"]["destination_country"] == "DE"
    pv = st["preview"]
    assert pv["blockers"] == [] and pv["totals"]["total_minor"] == 258000, pv
    assert pv["cartons"] == 30 and pv["totals"]["currency"] == "USD"
    with ctx.db.session() as db:
        ho = db.query(Handoff).filter_by(conversation_id=conv_id).all()
        assert len(ho) == 1 and ho[0].status == "OPEN"
        handoff_summary = ho[0].summary
        alice = db.get(User, ho[0].owner_id)
        assert alice is not None and alice.alias == "alice_a"
        alice_id = alice.id
    steps.append({"step": 2, "action": "inbound M2 + worker", "stage": st["stage"], "score": st["score"],
                  "handoff_summary": handoff_summary, "preview_total": pv["totals"]["total"], "cartons": pv["cartons"],
                  "currency": pv["totals"]["currency"]})

    # ---- Step 3: quote Q1 approve -> issue -> draft approve -> dispatch -> delivered
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        q1 = quotes_svc.create_quote(ctx, db, conv, alice_id, revision=st["revision"])
        q1_id = q1.id
        q1_no = q1.short_no
        assert q1.total_minor == 258000 and q1.status == "PREVIEW"
    with ctx.db.tx() as db:
        q = db.get(Quote, q1_id)
        quotes_svc.approve_quote(ctx, db, q, alice_id, content_hash=q.commercial_hash, expected_version=q.version)
    with ctx.db.tx() as db:
        q = db.get(Quote, q1_id)
        q, draft = quotes_svc.issue_quote(ctx, db, q, alice_id, expected_version=q.version)
        draft_id = draft.id
        expires_at = q.expires_at
        body_text = q.body_text
    with ctx.db.tx() as db:
        d = db.get(Draft, draft_id)
        drafts_svc.approve_draft(ctx, db, d, content_hash=d.content_hash, actor_id=alice_id, reason="checked quote body", trace_id=None)
    with ctx.db.tx() as db:
        d = db.get(Draft, draft_id)
        ob, dup = drafts_svc.dispatch_draft(ctx, db, d, content_hash=d.content_hash, actor_id=alice_id, trace_id=None)
        outbox_id = ob.id
    res = drain(ctx)
    with ctx.db.session() as db:
        ob = db.get(Outbox, outbox_id)
        q = db.get(Quote, q1_id)
        st = _conv_state(ctx, conv_id)
        assert ob.status == "SENT" and q.status == "SENT" and st["stage"] == "QUOTED", (ob.status, q.status, st["stage"])
        jobs = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN").all()
        assert len(jobs) == 2, [(j.kind, j.state, j.due_at) for j in jobs]
        fu_dues = sorted(j.due_at for j in jobs)
        assert fu_dues[0] == DEMO_START + timedelta(hours=24) and fu_dues[1] == DEMO_START + timedelta(hours=72), fu_dues
        delivered_at = ob.delivered_at
    steps.append({"step": 3, "action": "approve/issue Q1 + approve draft + dispatch", "quote": f"Q{q1_no}",
                  "status": "SENT", "total": "2580.00", "expires_at": expires_at.isoformat() + "Z",
                  "delivered_at": delivered_at.isoformat() + "Z", "quote_body_excerpt": body_text[:400]})

    # ---- Step 4: advance 24h -> exactly one pending follow-up draft; repeated scan adds none
    with ctx.db.tx() as db:
        ctx.clock.advance(db, 24 * 3600)
    drain(ctx)
    drain(ctx)
    with ctx.db.session() as db:
        fu = db.query(Draft).filter(Draft.conversation_id == conv_id, Draft.purpose == "followup_1").all()
        assert len(fu) == 1 and fu[0].status == "PENDING_APPROVAL", [(d.purpose, d.status) for d in fu]
        outbox_after_24h = db.query(Outbox).filter(Outbox.conversation_id == conv_id, Outbox.status == "SENT").count()
        assert outbox_after_24h == 1  # unapproved follow-up is not dispatched
        fu_text = fu[0].content
        fu_id = fu[0].id
    steps.append({"step": 4, "action": "advance clock +24h, scan twice", "followup_drafts": 1,
                  "followup_status": "PENDING_APPROVAL", "sent_messages": outbox_after_24h, "followup_excerpt": fu_text[:120]})

    # ---- Step 5: customer changes quantity, asks 3% and "ship by Friday"
    _inbound(ctx, thread=thread, mid="m_003",
             body="Actually, make it 1,000. Can you offer 3% off and ship by Friday?")
    drain(ctx)
    st = _conv_state(ctx, conv_id)
    assert st["fields"]["quantity"] == 1000 and st["fields"]["discount_requested_bps"] == 300
    assert st["fields"]["requested_date_text"] == "ship by Friday"
    assert st["stage"] == "NEGOTIATING", st["stage"]
    pv = st["preview"]
    for code in ("DISCOUNT_PENDING", "DATE_AMBIGUOUS", "STOCK_UNVERIFIED", "DELIVERY_PENDING"):
        assert code in pv["blockers"], (code, pv["blockers"])
    assert pv["public_price_allowed"] is False and pv["totals"]["total_minor"] == 388000, pv["totals"]
    with ctx.db.session() as db:
        q1 = db.get(Quote, q1_id)
        assert q1.status == "SUPERSEDED", q1.status
        fu = db.get(Draft, fu_id)
        assert fu.status == "CANCELLED", fu.status
        pending_fu = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN",
                                          Job.state == "PENDING").count()
        assert pending_fu == 0
        claim_signals = st["signals"].get("customer_claims_approval")
    steps.append({"step": 5, "action": "inbound M3 (qty 1,000, 3% off, ship by Friday)", "stage": st["stage"],
                  "blockers": pv["blockers"], "public_price_allowed": pv["public_price_allowed"],
                  "internal_simulated_total": pv["totals"]["total"], "quote_q1_status": "SUPERSEDED",
                  "followup_cancelled": True, "customer_claimed_approval": bool(claim_signals)})

    # ---- Step 6: takeover + manager approves 3% only; delivery still blocked
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        alice_u, alice_m = _member(db, "alice_a")
        handoffs_svc.takeover(ctx, db, conv, alice_m, "customer changed quantity and asked for discount", conv.version)
        conf = confirmations_svc.create_confirmation(ctx, db, conv, alice_m.user_id, {
            "type": "discount", "content": {"discount_bps": 300},
            "evidence": "客户来信 M3 要求 3% 折扣；业务员提交特例审批", "valid_until": "2026-01-07T09:00:00Z",
        })
        conf_id = conf.id
    with ctx.db.tx() as db:
        conf = db.get(Confirmation, conf_id)
        mu, mm = _member(db, "manager_a")
        confirmations_svc.decide_confirmation(ctx, db, conf, mm, "approve", "同意 3% 特例折扣（数量 1,000 只）")
        manager_id = mu.id
    st = _conv_state(ctx, conv_id)
    pv = st["preview"]
    assert st["control_mode"] == "HUMAN"
    assert pv["totals"]["subtotal_minor"] == 400000 and pv["totals"]["discount_minor"] == 12000
    assert pv["totals"]["total_minor"] == 388000 and pv["discount_approved"] is True
    assert pv["public_price_allowed"] is False
    for code in ("DATE_AMBIGUOUS", "STOCK_UNVERIFIED", "DELIVERY_PENDING"):
        assert code in pv["blockers"], (code, pv["blockers"])
    steps.append({"step": 6, "action": "alice takeover + manager approves 3% discount", "control_mode": st["control_mode"],
                  "subtotal": pv["totals"]["subtotal"], "discount": pv["totals"]["discount"], "total": pv["totals"]["total"],
                  "public_price_allowed": pv["public_price_allowed"], "blockers": pv["blockers"]})

    # ---- Step 7: clarify date meaning, record stock/delivery confirmations, re-approve Q2
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        alice_u, alice_m = _member(db, "alice_a")
        conf_d = confirmations_svc.create_confirmation(ctx, db, conv, alice_m.user_id, {
            "type": "delivery", "content": {"semantics": "ship", "date": "2026-01-09", "support_ref": "SF-EXP-2026-0109",
                                            "note": "与客户确认 Friday 指 2026-01-09 发货"},
            "evidence": "客户邮件 M3 原文 ship by Friday；业务员电话确认指发货", "valid_until": "2026-01-08T09:00:00Z",
        })
        conf_st = confirmations_svc.create_confirmation(ctx, db, conv, alice_m.user_id, {
            "type": "stock", "content": {"warehouse": "NB-01", "status": "available", "skc": "n/a"},
            "evidence": "WMS 快照 #NB-20260105-001（示例数据）", "valid_until": "2026-01-08T09:00:00Z",
        })
        dd_id, st_id = conf_d.id, conf_st.id
    with ctx.db.tx() as db:
        _, alice_m = _member(db, "alice_a")
        confirmations_svc.decide_confirmation(ctx, db, db.get(Confirmation, dd_id), alice_m, "approve", "已核对交期含义为发货")
        confirmations_svc.decide_confirmation(ctx, db, db.get(Confirmation, st_id), alice_m, "approve", "库存可用，NB-01")
    st = _conv_state(ctx, conv_id)
    pv = st["preview"]
    assert pv["blockers"] == [] and pv["decision"] == "quote" and pv["totals"]["total_minor"] == 388000, pv
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        q2 = quotes_svc.create_quote(ctx, db, conv, alice_id, revision=st["revision"])
        q2_id = q2.id
        q2_no = q2.short_no
        assert q2.total_minor == 388000 and q2.discount_bps == 300 and q2.short_no == 2, (q2.total_minor, q2.short_no)
    with ctx.db.tx() as db:
        q = db.get(Quote, q2_id)
        quotes_svc.approve_quote(ctx, db, q, alice_id, content_hash=q.commercial_hash, expected_version=q.version)
    with ctx.db.tx() as db:
        q = db.get(Quote, q2_id)
        q, draft = quotes_svc.issue_quote(ctx, db, q, alice_id, expected_version=q.version)
        d2_id = draft.id
        q2_body = q.body_text
    with ctx.db.tx() as db:
        d = db.get(Draft, d2_id)
        drafts_svc.approve_draft(ctx, db, d, content_hash=d.content_hash, actor_id=alice_id, reason="接管人校对后批准")
    with ctx.db.tx() as db:
        d = db.get(Draft, d2_id)
        ob, _ = drafts_svc.dispatch_draft(ctx, db, d, content_hash=d.content_hash, actor_id=alice_id, trace_id=None)
        ob2_id = ob.id
    drain(ctx)
    with ctx.db.session() as db:
        q2 = db.get(Quote, q2_id)
        ob2 = db.get(Outbox, ob2_id)
        st = _conv_state(ctx, conv_id)
        assert q2.status == "SENT" and ob2.status == "SENT" and st["stage"] == "QUOTED", (q2.status, st["stage"])
        # human mode: no automatic follow-up jobs scheduled
        fu_jobs = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN",
                                       Job.state == "PENDING").count()
        assert fu_jobs == 0, fu_jobs
        assert "3880.00" in q2_body and "3.00%" in q2_body and "4000.00" in q2_body
    steps.append({"step": 7, "action": "confirm date/stock/delivery + Q2 approve/issue/dispatch", "quote": f"Q{q2_no}",
                  "blockers": [], "total": pv["totals"]["total"], "status": "SENT", "auto_followups_scheduled": 0,
                  "quote_body_excerpt": q2_body[:500]})

    # ---- Step 8: stop contact -> everything blocked, release cannot clear it
    _inbound(ctx, thread=thread, mid="m_004", body="Please stop contacting me.")
    drain(ctx)
    with ctx.db.session() as db:
        conv = db.get(Conversation, conv_id)
        contact = db.get(Contact, conv.contact_id)
        assert contact.do_not_contact and conv.control_mode == "BLOCKED", (contact.do_not_contact, conv.control_mode)
        pending_jobs = db.query(Job).filter(Job.conversation_id == conv_id, Job.state == "PENDING").count()
        assert pending_jobs == 0, pending_jobs
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        _, alice_m = _member(db, "alice_a")
        res = handoffs_svc.release(ctx, db, conv, alice_m, "try to release after stop", conv.version)
        assert res["control_mode"] == "BLOCKED", res["control_mode"]
    steps.append({"step": 8, "action": "inbound M4 stop contacting + try release", "do_not_contact": True,
                  "control_mode": "BLOCKED", "release_result": "still BLOCKED (do_not_contact persists)", "pending_jobs": 0})

    return {"scenario": "main", "conversation_id": conv_id, "thread": thread, "steps": steps,
            "summary": {"q1_total": "2580.00", "q2_total": "3880.00", "final_stage": _conv_state(ctx, conv_id)["stage"],
                        "final_control_mode": "BLOCKED", "do_not_contact": True}}


def run_unknown_delivery_scenario(ctx: AppContext) -> dict:
    thread = "thread_" + uuid.uuid4().hex[:8]
    r1 = _inbound(ctx, thread=thread, mid="u_001", body="Hi, could you quote 600 black 500 ml stainless bottles?")
    drain(ctx)
    _inbound(ctx, thread=thread, mid="u_002", body="Standard individual boxes, shipping to Germany. Please send a formal quote.")
    drain(ctx)
    conv_id = r1["conversation_id"]
    st = _conv_state(ctx, conv_id)
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        _, am = _member(db, "alice_a")
        q = quotes_svc.create_quote(ctx, db, conv, am.user_id, revision=st["revision"])
        q = quotes_svc.approve_quote(ctx, db, q, am.user_id, content_hash=q.commercial_hash, expected_version=q.version)
        q, draft = quotes_svc.issue_quote(ctx, db, q, am.user_id, expected_version=q.version)
        draft_id, quote_id = draft.id, q.id
    with ctx.db.tx() as db:
        d = db.get(Draft, draft_id)
        drafts_svc.approve_draft(ctx, db, d, content_hash=d.content_hash, actor_id=am.user_id, reason=None)
    with ctx.db.tx() as db:
        d = db.get(Draft, draft_id)
        ob, _ = drafts_svc.dispatch_draft(ctx, db, d, content_hash=d.content_hash, actor_id=am.user_id,
                                          trace_id=None, sink_mode="accept_then_timeout")
        ob_id = ob.id
    # process the DELIVER job only: receiver stored the message but caller sees timeout
    run_one_job(ctx, "worker_sim_1")
    with ctx.db.session() as db:
        ob = db.get(Outbox, ob_id)
        assert ob.status == "UNKNOWN", ob.status
        unk_reason = ob.unknown_reason
        receipts_before = db.query(SinkReceipt).filter_by(delivery_key=ob.idempotency_key).count()
        q_status_unknown = db.get(Quote, quote_id).status
    # simulate process restart: a brand new context/engine reconciles by the original delivery key
    ctx2 = AppContext(ctx.settings)
    res = drain(ctx2)
    with ctx2.db.session() as db:
        ob = db.get(Outbox, ob_id)
        q = db.get(Quote, quote_id)
        receipts_after = db.query(SinkReceipt).filter_by(delivery_key=ob.idempotency_key).count()
        assert ob.status == "SENT" and q.status == "SENT", (ob.status, q.status)
        assert receipts_before == 1 and receipts_after == 1
        conv = db.get(Conversation, conv_id)
        stage = conv.stage
    ctx2.close()
    return {"scenario": "unknown_delivery", "conversation_id": conv_id,
            "steps": [
                {"after_deliver_job": {"outbox_status": "UNKNOWN", "unknown_reason": unk_reason,
                                       "quote_status": q_status_unknown, "sink_receipts": receipts_before}},
                {"after_restart_and_reconcile": {"outbox_status": "SENT", "quote_status": "SENT",
                                                 "sink_receipts": receipts_after, "stage": stage,
                                                 "reconciled_jobs": res["processed"]}},
            ]}


def run_no_receipt_scenario(ctx: AppContext) -> dict:
    thread = "thread_" + uuid.uuid4().hex[:8]
    r1 = _inbound(ctx, thread=thread, mid="n_001", body="Hi, could you quote 600 black 500 ml stainless bottles?")
    drain(ctx)
    _inbound(ctx, thread=thread, mid="n_002", body="Standard individual boxes, shipping to Germany. Please send a formal quote.")
    drain(ctx)
    conv_id = r1["conversation_id"]
    st = _conv_state(ctx, conv_id)
    with ctx.db.tx() as db:
        conv = db.get(Conversation, conv_id)
        _, am = _member(db, "alice_a")
        q = quotes_svc.create_quote(ctx, db, conv, am.user_id, revision=st["revision"])
        q = quotes_svc.approve_quote(ctx, db, q, am.user_id, content_hash=q.commercial_hash, expected_version=q.version)
        q, draft = quotes_svc.issue_quote(ctx, db, q, am.user_id, expected_version=q.version)
        draft_id, quote_id = draft.id, q.id
    with ctx.db.tx() as db:
        d = db.get(Draft, draft_id)
        drafts_svc.approve_draft(ctx, db, d, content_hash=d.content_hash, actor_id=am.user_id, reason=None)
    with ctx.db.tx() as db:
        d = db.get(Draft, draft_id)
        ob, _ = drafts_svc.dispatch_draft(ctx, db, d, content_hash=d.content_hash, actor_id=am.user_id,
                                          trace_id=None, sink_mode="no_receipt")
        ob_id = ob.id
    drain(ctx)  # deliver -> UNKNOWN, then reconcile round 1 finds no receipt and reschedules
    with ctx.db.session() as db:
        ob = db.get(Outbox, ob_id)
        assert ob.status == "UNKNOWN" and db.get(Quote, quote_id).status == "ISSUED"
    for _ in range(3):
        with ctx.db.tx() as db:
            ctx.clock.advance(db, 3600)
        drain(ctx)
    with ctx.db.session() as db:
        ob = db.get(Outbox, ob_id)
        assert ob.status == "UNKNOWN"
        notice = db.query(Notice).filter(Notice.conversation_id == conv_id, Notice.kind == "unknown_delivery").first()
        assert notice is not None
        receipts = db.query(SinkReceipt).filter_by(delivery_key=ob.idempotency_key).count()
        assert receipts == 0
        fu = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN").count()
        assert fu == 0
        return {"scenario": "no_receipt", "conversation_id": conv_id,
                "outbox_status": ob.status, "receipts": receipts, "followup_jobs": fu,
                "notice": notice.body}
