"""Outbox delivery worker: send authorization, channel call, receipts, unknown/reconcile."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from ..adapters.channel import SinkConflict
from ..errors import AppError
from ..models import Contact, Conversation, DeliveryAttempt, Draft, Job, Message, Outbox, Quote, SinkReceipt
from ..utils import iso, parse_iso
from . import followups
from .audit import audit
from .common import add_notice, cancel_conversation_plans, next_order_no
from .jobs import enqueue_job, mark_job_done, retry_or_fail

FOLLOWUP_PURPOSES = {"followup_1", "followup_2"}


def _block_outbox(db: Session, outbox: Outbox, draft: Draft | None, conv: Conversation, reason: str,
                  trace_id: str | None, *, cancelled: bool = False) -> None:
    before = {"status": outbox.status}
    outbox.status = "CANCELLED" if cancelled else "BLOCKED"
    outbox.delivery_status = "CANCELLED" if cancelled else "BLOCKED"
    outbox.blocked_reason = reason
    if draft is not None and draft.status in ("QUEUED", "APPROVED", "PENDING_APPROVAL"):
        draft.status = "CANCELLED"
        draft.cancel_reason = reason
    audit(db, outbox.tenant_id, "system", "outbox.blocked", "outbox", outbox.id, reason=reason,
          before=before, after={"status": outbox.status, "draft_id": outbox.draft_id}, trace_id=trace_id)


def _expire_quote(db: Session, quote: Quote, conv: Conversation, now, trace_id: str | None) -> None:
    quote.status = "EXPIRED"
    cancel_conversation_plans(db, conv, "QUOTE_EXPIRED", kinds={"FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"},
                              draft_purposes={"followup_1", "followup_2"})
    add_notice(db, quote.tenant_id, conv.id, conv.owner_id, "requote",
               f"报价 Q{quote.short_no} 已过期（有效期至 {iso(quote.expires_at)}），旧提醒与待审跟进已取消；"
               f"如需继续，请重新核价并生成新报价。",
               f"quote_expired:{quote.id}", now)
    audit(db, quote.tenant_id, "system", "quote.expired", "quote", quote.id, reason="validity boundary reached",
          before={"status": "SENT"}, after={"status": "EXPIRED"}, trace_id=trace_id)


def _authorize_send(db: Session, ctx, outbox: Outbox, draft: Draft, quote: Quote | None, conv: Conversation,
                    contact: Contact, now, trace_id: str | None) -> tuple[bool, str | None]:
    """Re-check everything right before an outbound send. Returns (allowed, block_reason)."""
    if outbox.status != "QUEUED":
        return False, "NOT_QUEUED"
    if contact.do_not_contact:
        _block_outbox(db, outbox, draft, conv, "CONTACT_BLOCKED", trace_id, cancelled=True)
        return False, "CONTACT_BLOCKED"
    if conv.control_mode == "BLOCKED":
        _block_outbox(db, outbox, draft, conv, "CONTROL_BLOCKED", trace_id, cancelled=True)
        return False, "CONTROL_BLOCKED"
    if draft.status != "QUEUED":
        _block_outbox(db, outbox, draft, conv, "DRAFT_NOT_QUEUED", trace_id, cancelled=True)
        return False, "DRAFT_NOT_QUEUED"
    if draft.approved_hash != outbox.payload_hash or draft.content_hash != outbox.payload_hash:
        _block_outbox(db, outbox, draft, conv, "APPROVAL_INVALID", trace_id)
        return False, "APPROVAL_INVALID"
    # new inbound arrived before send authorization -> conversation changed, block old message
    if conv.last_inbound_seq > outbox.base_inbound_seq:
        _block_outbox(db, outbox, draft, conv, "CONVERSATION_CHANGED", trace_id, cancelled=False)
        return False, "CONVERSATION_CHANGED"
    if outbox.purpose in FOLLOWUP_PURPOSES:
        if conv.control_mode == "HUMAN":
            _block_outbox(db, outbox, draft, conv, "HUMAN_MODE_NO_AUTO_FOLLOWUP", trace_id, cancelled=True)
            return False, "HUMAN_MODE_NO_AUTO_FOLLOWUP"
        if conv.stage in ("WON", "LOST", "NEGOTIATING", "DISCOVERY", "NEW"):
            if conv.stage in ("WON", "LOST"):
                _block_outbox(db, outbox, draft, conv, f"STAGE_{conv.stage}", trace_id, cancelled=True)
                return False, f"STAGE_{conv.stage}"
    if quote is not None and outbox.purpose in ("quote_delivery", "followup_1", "followup_2"):
        if quote.expires_at and now >= quote.expires_at:
            _expire_quote(db, quote, conv, now, trace_id)
            _block_outbox(db, outbox, draft, conv, "QUOTE_EXPIRED", trace_id, cancelled=True)
            return False, "QUOTE_EXPIRED"
    if outbox.purpose in FOLLOWUP_PURPOSES and quote is not None:
        if quote.status != "SENT":
            _block_outbox(db, outbox, draft, conv, "QUOTE_NOT_SENT", trace_id, cancelled=True)
            return False, "QUOTE_NOT_SENT"
        tz = contact.timezone
        ok, nxt = followups.allowed_send_time(now, tz) if tz else (False, None)
        if not tz:
            _block_outbox(db, outbox, draft, conv, "TIMEZONE_UNKNOWN", trace_id, cancelled=True)
            return False, "TIMEZONE_UNKNOWN"
        if not ok:
            # move the job to the next allowed local window; keep outbox queued
            return False, "RESCHEDULE_WINDOW"
    return True, None


def _mark_delivered(db: Session, ctx, outbox: Outbox, draft: Draft, conv: Conversation, quote: Quote | None,
                    delivered_at, trace_id: str | None) -> None:
    outbox.status = "SENT"
    outbox.delivery_status = "SENT"
    outbox.delivered_at = delivered_at
    outbox.sent_at = delivered_at
    outbox.accepted_at = outbox.accepted_at or delivered_at
    outbox.receipt_status = "delivered"
    outbox.unknown_reason = None
    # simulated-channel success maps to SENT only inside local tests/demo; keep an explicit attempt row for the UI
    if db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == outbox.id).count() == 0:
        db.add(DeliveryAttempt(
            tenant_id=outbox.tenant_id, outbox_id=outbox.id, attempt_no=1,
            operation_key=outbox.operation_key or outbox.idempotency_key, status="SENT",
            result_source="simulated_sink_receipt", request_hash=outbox.payload_hash,
            accepted_at=outbox.accepted_at, sent_at=delivered_at, delivered_at=delivered_at,
            provider_response={"channel": "local_sink", "simulated": True},
        ))
    draft.status = "SENT"
    payload = outbox.payload or {}
    exists = db.query(Message).filter(
        Message.tenant_id == outbox.tenant_id, Message.channel_account == conv.channel_account,
        Message.provider_message_id == f"out:{outbox.idempotency_key}",
    ).first()
    now = ctx.clock.now(db)
    if exists is None:
        db.add(Message(
            tenant_id=outbox.tenant_id, conversation_id=conv.id, channel_account=conv.channel_account,
            provider_message_id=f"out:{outbox.idempotency_key}", direction="outbound",
            body=payload.get("body", ""), body_hash=outbox.payload_hash, language=draft.language,
            received_at=now, occurred_at=delivered_at, seq=conv.last_inbound_seq,
            order_no=next_order_no(db, conv.id), delivery_status="delivered",
            summary=payload.get("subject"),
        ))
    conv.version = conv.version + 1
    conv.last_activity_at = now

    if outbox.purpose == "quote_delivery" and quote is not None:
        if quote.status == "ISSUED":
            quote.status = "SENT"
            quote.sent_at = delivered_at
            if conv.stage not in ("WON", "LOST"):
                conv.stage = "QUOTED"
            conv.next_action = "await_reply_or_followup"
            audit(db, outbox.tenant_id, "system", "quote.sent", "quote", quote.id,
                  after={"sent_at": iso(delivered_at), "outbox_id": outbox.id, "stage": conv.stage},
                  trace_id=trace_id)
            if conv.control_mode == "HUMAN":
                add_notice(db, outbox.tenant_id, conv.id, conv.owner_id, "manual_reminder",
                           f"报价 Q{quote.short_no} 已送达；当前为人工接管模式，不自动创建跟进。",
                           f"human_quote_sent:{quote.id}", now)
            elif conv.control_mode == "AUTO" and not quote.expires_at:
                pass
            elif conv.control_mode == "AUTO":
                followups.schedule_after_delivery(db, quote, delivered_at, ctx)
        else:
            add_notice(db, outbox.tenant_id, conv.id, conv.owner_id, "manual_reminder",
                       f"报价 Q{quote.short_no} 的投递已送达，但报价状态为 {quote.status}，未自动安排跟进，请人工核对。",
                       f"quote_sent_state:{quote.id}:{outbox.id}", now)
    elif outbox.purpose == "clarification":
        if conv.next_action in ("review_clarification",):
            conv.next_action = "await_reply"
    elif outbox.purpose == "knowledge_answer":
        if conv.next_action == "review_knowledge_answer":
            conv.next_action = "await_reply"
    elif outbox.purpose == "followup_1":
        audit(db, outbox.tenant_id, "system", "followup.delivered", "quote", outbox.quote_id,
              after={"step": 1, "delivered_at": iso(delivered_at)}, trace_id=trace_id)
        if quote is not None:
            followups.ensure_second_followup_job(db, quote, outbox, delivered_at)
    elif outbox.purpose == "followup_2":
        audit(db, outbox.tenant_id, "system", "followup.delivered", "quote", outbox.quote_id,
              after={"step": 2, "delivered_at": iso(delivered_at), "sequence_complete": True}, trace_id=trace_id)
    try:
        from ..v2.events import publish_event

        publish_event(db, outbox.tenant_id, "delivery.sent", "outbox", outbox.id, version=conv.version,
                      payload={"delivery_status": outbox.delivery_status or "SENT", "stage": conv.stage})
    except Exception:  # noqa: BLE001
        pass
    # inbound arrived while message was in flight: keep delivery fact, warn human
    if conv.last_inbound_seq > outbox.base_inbound_seq:
        add_notice(db, outbox.tenant_id, conv.id, conv.owner_id, "manual_reminder",
                   "该消息在送达过程中客户已有新来信，请人工核对上下文，旧自动计划不会恢复。",
                   f"inflight_inbound:{outbox.id}", now)


def process_deliver_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    outbox_id = job["payload"].get("outbox_id")
    # ---------- 1) authorization snapshot (short tx)
    with ctx.db.tx() as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        if ob is None:
            if j is not None:
                mark_job_done(db, j)
            return {"result": "outbox_missing"}
        if ob.status != "QUEUED":
            if j is not None:
                mark_job_done(db, j)
            return {"result": f"skip_{ob.status.lower()}"}
        draft = db.get(Draft, ob.draft_id)
        quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
        conv = db.get(Conversation, ob.conversation_id)
        contact = db.get(Contact, conv.contact_id)
        now = ctx.clock.now(db)
        allowed, reason = _authorize_send(db, ctx, ob, draft, quote, conv, contact, now, trace_id)
        if not allowed:
            if reason == "RESCHEDULE_WINDOW":
                tz = contact.timezone
                _ok, nxt = followups.allowed_send_time(now, tz)
                if j is not None and nxt is not None:
                    j.state = "PENDING"
                    j.due_at = nxt
                    j.owner_token = None
                    j.lease_until = None
                    j.attempt = max(0, j.attempt - 1)
                    j.last_error = "rescheduled to local window"
                db.flush()
                return {"result": "rescheduled_window", "next_due": iso(nxt) if nxt else None}
            if j is not None:
                mark_job_done(db, j)
            db.flush()
            return {"result": "blocked", "reason": reason}
        # snapshot for the external call (committed read; no write lock held during channel call)
        tenant_id = ob.tenant_id
        key = ob.idempotency_key
        payload_hash = ob.payload_hash
        payload = dict(ob.payload or {})
        mode = ob.sink_mode
        now = ctx.clock.now(db)

    # ---------- 2) simulated channel call OUTSIDE any business transaction
    call_error = None
    result = None
    try:
        with ctx.db.tx() as s2:
            result = ctx.channel.send(
                s2, delivery_key=key, tenant_id=tenant_id, payload_hash=payload_hash, payload=payload,
                mode=mode, now=now,
            )
    except SinkConflict as exc:
        call_error = f"SINK_CONFLICT: {exc}"
    except Exception as exc:  # channel crash -> outcome unknown
        call_error = f"CHANNEL_ERROR: {exc}"

    # ---------- 3) finalize business state (short tx)
    with ctx.db.tx() as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        if ob is None:
            return {"result": "outbox_missing"}
        if ob.status != "QUEUED":
            if j is not None:
                mark_job_done(db, j)
            return {"result": f"skip_{ob.status.lower()}"}
        draft = db.get(Draft, ob.draft_id)
        quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
        conv = db.get(Conversation, ob.conversation_id)
        now2 = ctx.clock.now(db)
        ob.attempts = (ob.attempts or 0) + 1

        if call_error is not None:
            # cannot know whether the receiver accepted it: mark UNKNOWN, never blind-retry
            ob.status = "UNKNOWN"
            ob.delivery_status = "UNKNOWN"
            ob.unknown_reason = "CHANNEL_ERROR"
            ob.receipt_status = "unknown"
            if draft is not None:
                draft.status = "UNKNOWN"
            enqueue_job(db, tenant_id=ob.tenant_id, kind="RECONCILE", dedupe_key=f"reconcile:{ob.id}:r1",
                        due_at=now2, conversation_id=conv.id, payload={"outbox_id": ob.id, "round": 1})
            audit(db, ob.tenant_id, "system", "outbox.unknown", "outbox", ob.id,
                  reason=call_error[:200], trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "unknown", "reason": call_error}

        outcome = result["outcome"]
        receipt = result.get("receipt")
        if outcome in ("delivered", "duplicate"):
            delivered_at = parse_iso(receipt["received_at"]) if receipt and receipt.get("received_at") else now2
            _mark_delivered(db, ctx, ob, draft, conv, quote, delivered_at, trace_id)
            audit(db, ob.tenant_id, "system", "outbox.delivered", "outbox", ob.id,
                  after={"delivered_at": iso(delivered_at), "duplicate_receipt": outcome == "duplicate",
                         "attempts": ob.attempts}, trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "delivered", "outbox_id": ob.id, "delivered_at": iso(delivered_at)}
        if outcome == "failed":
            ob.status = "FAILED"
            ob.delivery_status = "FAILED"
            ob.failed_at = now2
            ob.receipt_status = "failed"
            ob.unknown_reason = "EXPLICIT_FAILURE"
            if draft is not None:
                draft.status = "FAILED"
                draft.cancel_reason = "DELIVERY_FAILED"
            add_notice(db, ob.tenant_id, conv.id, conv.owner_id, "delivery_failed",
                       "模拟渠道明确返回投递失败：请检查草稿后重新审批投递（不会自动重试）。",
                       f"delivery_failed:{ob.id}", now2)
            audit(db, ob.tenant_id, "system", "outbox.failed", "outbox", ob.id, reason="explicit failure",
                  trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "failed", "outbox_id": ob.id}
        # timeout: receiver may or may not have accepted
        ob.status = "UNKNOWN"
        ob.delivery_status = "UNKNOWN"
        ob.receipt_status = "unknown"
        ob.unknown_reason = "ACCEPT_THEN_TIMEOUT" if mode == "accept_then_timeout" else "NO_RECEIPT_TIMEOUT"
        if draft is not None:
            draft.status = "UNKNOWN"
        enqueue_job(db, tenant_id=ob.tenant_id, kind="RECONCILE", dedupe_key=f"reconcile:{ob.id}:r1",
                    due_at=now2, conversation_id=conv.id, payload={"outbox_id": ob.id, "round": 1})
        audit(db, ob.tenant_id, "system", "outbox.unknown", "outbox", ob.id, reason=ob.unknown_reason,
              trace_id=trace_id)
        if j is not None:
            mark_job_done(db, j)
        return {"result": "unknown", "outbox_id": ob.id, "unknown_reason": ob.unknown_reason}


def manual_reconcile_outbox(ctx, db: Session, ob: Outbox, actor_id: str, reason: str,
                            trace_id: str | None = None) -> dict:
    """Human-triggered reconcile: query existing receipt only, never sends."""
    if ob.status != "UNKNOWN":
        return {"reconciled": False, "status": ob.status, "note": "only UNKNOWN deliveries can be reconciled"}
    now = ctx.clock.now(db)
    receipt = ctx.channel.query(db, ob.idempotency_key)
    conv = db.get(Conversation, ob.conversation_id)
    draft = db.get(Draft, ob.draft_id)
    quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
    if receipt is not None and receipt["status"] == "delivered":
        delivered_at = parse_iso(receipt["received_at"])
        ob.receipt_status = "delivered"
        _mark_delivered(db, ctx, ob, draft, conv, quote, delivered_at, trace_id)
        audit(db, ob.tenant_id, actor_id, "outbox.reconciled", "outbox", ob.id, reason=reason,
              after={"status": "SENT", "delivered_at": iso(delivered_at), "trigger": "manual"}, trace_id=trace_id)
        return {"reconciled": True, "status": "SENT", "delivered_at": iso(delivered_at)}
    if receipt is not None and receipt["status"] == "failed":
        ob.status = "FAILED"
        ob.receipt_status = "failed"
        if draft is not None:
            draft.status = "FAILED"
            draft.cancel_reason = "DELIVERY_FAILED"
        audit(db, ob.tenant_id, actor_id, "outbox.reconciled", "outbox", ob.id, reason=reason,
              after={"status": "FAILED", "trigger": "manual"}, trace_id=trace_id)
        return {"reconciled": True, "status": "FAILED"}
    audit(db, ob.tenant_id, actor_id, "outbox.reconcile_no_receipt", "outbox", ob.id, reason=reason,
          after={"status": "UNKNOWN"}, trace_id=trace_id)
    return {"reconciled": False, "status": "UNKNOWN", "note": "no receipt found; kept UNKNOWN, not re-sent"}


def process_reconcile_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    """Reconcile UNKNOWN deliveries by querying the sink with the original delivery key. Never sends."""
    outbox_id = job["payload"].get("outbox_id")
    with ctx.db.tx() as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        if ob is None:
            if j is not None:
                mark_job_done(db, j)
            return {"result": "outbox_missing"}
        if ob.status != "UNKNOWN":
            if j is not None:
                mark_job_done(db, j)
            return {"result": f"skip_{ob.status.lower()}"}
        now = ctx.clock.now(db)
        receipt = ctx.channel.query(db, ob.idempotency_key)
        conv = db.get(Conversation, ob.conversation_id)
        draft = db.get(Draft, ob.draft_id)
        quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
        if receipt is not None and receipt["status"] == "delivered":
            delivered_at = parse_iso(receipt["received_at"])
            ob.receipt_status = "delivered"
            _mark_delivered(db, ctx, ob, draft, conv, quote, delivered_at, trace_id)
            audit(db, ob.tenant_id, "system", "outbox.reconciled", "outbox", ob.id,
                  reason="receipt found via original delivery key",
                  after={"status": "SENT", "delivered_at": iso(delivered_at)}, trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "reconciled_delivered", "delivered_at": iso(delivered_at)}
        if receipt is not None and receipt["status"] == "failed":
            ob.status = "FAILED"
            ob.receipt_status = "failed"
            if draft is not None:
                draft.status = "FAILED"
                draft.cancel_reason = "DELIVERY_FAILED"
            audit(db, ob.tenant_id, "system", "outbox.reconciled", "outbox", ob.id, reason="receipt= failed",
                  after={"status": "FAILED"}, trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "reconciled_failed"}
        # no receipt yet: bounded re-check, keep UNKNOWN, never resend
        rnd = int(job["payload"].get("round", 1))
        if rnd < 3 and j is not None:
            j.state = "PENDING"
            j.attempt = 0
            j.owner_token = None
            j.lease_until = None
            j.due_at = now + timedelta(seconds=60 * rnd)
            j.payload = {"outbox_id": ob.id, "round": rnd + 1}
            j.last_error = "no receipt yet, re-check scheduled"
            return {"result": "no_receipt_yet", "round": rnd + 1}
        add_notice(db, ob.tenant_id, conv.id, conv.owner_id, "unknown_delivery",
                   "投递状态仍为未知且对账未找到回执：请人工核对渠道记录后再决定是否补发，系统不会自动重发或开始跟进。",
                   f"unknown_delivery:{ob.id}", now)
        if j is not None:
            mark_job_done(db, j)
        audit(db, ob.tenant_id, "system", "outbox.reconcile_exhausted", "outbox", ob.id,
              reason="no receipt after bounded re-checks; kept UNKNOWN", trace_id=trace_id)
        return {"result": "still_unknown"}
