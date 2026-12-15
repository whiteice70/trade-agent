"""Production delivery state machine on top of the v1 outbox.

States: QUEUED -> SUBMITTING -> ACCEPTED -> SENT -> DELIVERED, with UNKNOWN / BOUNCED / FAILED / CANCELLED.

Rules enforced here:
  * the external POST happens only after a SUBMITTING attempt row is committed;
  * a non-idempotent channel is never POSTed twice for the same operation key; unresolved attempts are
    rebuilt as RECONCILE jobs only;
  * ACCEPTED (HTTP 202) never implies delivered and never starts follow-up reminders;
  * only a unique sent copy (Sent Items, matching the per-operation header) or a channel "sent" event marks
    SENT; +24h/+72h candidate reminders are scheduled from the verified SENT time (or DELIVERED when configured);
  * bounces cancel pending reminders; late old events never downgrade a confirmed SENT.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from ..errors import AppError
from ..models import (
    Approval,
    ChannelAccount,
    Contact,
    Conversation,
    DeliveryAttempt,
    Draft,
    Job,
    Membership,
    Message,
    Outbox,
    Quote,
    ReleaseFlag,
)
from ..services import followups
from ..services.audit import audit
from ..services.common import add_notice, cancel_conversation_plans, next_order_no
from ..services.jobs import enqueue_job, mark_job_done
from ..utils import iso, parse_iso, utcnow
from .graph_mail import OPERATION_HEADER, GraphError, GraphMailClient

FOLLOWUP_PURPOSES = {"followup_1", "followup_2"}
ACTIVE_ATTEMPT_STATES = ("SUBMITTING", "UNKNOWN", "ACCEPTED")
RECONCILE_MAX_ROUNDS = 3


def build_mail_client(ctx, mailbox: str | None = None) -> GraphMailClient:
    s = ctx.settings
    if not s.graph_mail_base_url or not s.graph_mail_token:
        raise AppError("邮件渠道尚未配置（GRAPH_MAIL_BASE_URL / GRAPH_MAIL_TOKEN）", code="GRAPH_NOT_CONFIGURED",
                       status=503, next_action="configure_channel")
    return GraphMailClient(s.graph_mail_base_url, s.graph_mail_token, mailbox or s.graph_mail_mailbox or "sales@demo.example",
                           timeout=10.0, page_size=s.graph_delta_page_size)


def account_for_conversation(db: Session, tenant_id: str, account_key: str) -> ChannelAccount | None:
    return (db.query(ChannelAccount)
            .filter(ChannelAccount.tenant_id == tenant_id, ChannelAccount.account_key == account_key).first())


def _mailbox_for(account: ChannelAccount | None, ctx) -> str:
    if account is not None and account.channel != "simulated_mail":
        return account.account_key
    return ctx.settings.graph_mail_mailbox or "sales@demo.example"


def enrich_dispatch_fields(ctx, db: Session, draft: Draft, ob: Outbox, conv: Conversation, contact: Contact, actor_id: str) -> None:
    """Freeze recipient/identity/approval snapshot at dispatch time (called inside dispatch_draft transaction)."""
    account = account_for_conversation(db, ob.tenant_id, conv.channel_account)
    payload = ob.payload or {}
    ob.channel_account_id = account.id if account else None
    ob.operation_key = ob.operation_key or ob.idempotency_key
    ob.delivery_status = ob.delivery_status or "QUEUED"
    ob.authorized_by = ob.authorized_by or actor_id
    ob.approval_digest = ob.approval_digest or ob.payload_hash
    ob.recipient_snapshot = ob.recipient_snapshot or {
        "to": payload.get("to"), "cc": payload.get("cc") or [], "subject": payload.get("subject"),
        "draft_version": payload.get("draft_version"), "from_mailbox": _mailbox_for(account, ctx),
        "contact_email": contact.email, "tenant_id": ob.tenant_id,
    }


def _tenant_outbound_enabled(ctx, db: Session, tenant_id: str) -> bool:
    flag = db.query(ReleaseFlag).filter(ReleaseFlag.scope == "tenant", ReleaseFlag.tenant_id == tenant_id).first()
    if flag is not None and not flag.outbound_enabled:
        return False
    if ctx.settings.outbound_mode == "graph" and not ctx.settings.outbound_enabled and not ctx.settings.is_demo:
        return False
    return True


def final_authorize(ctx, db: Session, ob: Outbox, draft: Draft | None, quote: Quote | None, conv: Conversation,
                    contact: Contact, now) -> tuple[bool, str | None]:
    """Fixed-order final checks right before any external submit. Never raises."""
    s = ctx.settings
    if ob.status != "QUEUED" or (ob.delivery_status or "QUEUED") not in ("QUEUED", None):
        return False, "NOT_QUEUED"
    if not _tenant_outbound_enabled(ctx, db, ob.tenant_id):
        return False, "TENANT_OUTBOUND_PAUSED"
    if not s.require_human_approval:
        return False, "HUMAN_APPROVAL_DISABLED"
    # authorizer / approver must still be an enabled member with responding permission
    authorizer_id = ob.authorized_by or ob.dispatched_by
    if not authorizer_id:
        return False, "AUTHORIZER_MISSING"
    member = (db.query(Membership).filter(Membership.tenant_id == ob.tenant_id, Membership.user_id == authorizer_id).first())
    if member is None or not member.enabled or member.role not in ("salesperson", "manager"):
        return False, "AUTHORIZER_DISABLED"
    if draft is None or draft.status != "QUEUED":
        return False, "DRAFT_NOT_QUEUED"
    if draft.approved_hash != ob.payload_hash or draft.content_hash != ob.payload_hash:
        return False, "APPROVAL_INVALID"
    approval = (db.query(Approval).filter(Approval.draft_id == draft.id, Approval.decision == "approved",
                                          Approval.content_hash == ob.payload_hash).order_by(Approval.created_at.desc()).first())
    if approval is None:
        return False, "APPROVAL_MISSING"
    approver = db.query(Membership).filter(Membership.tenant_id == ob.tenant_id, Membership.user_id == approval.actor_id).first()
    if approver is None or not approver.enabled:
        return False, "APPROVER_DISABLED"
    if contact.do_not_contact:
        return False, "CONTACT_BLOCKED"
    if conv.control_mode == "BLOCKED":
        return False, "CONTROL_BLOCKED"
    if conv.control_mode == "HUMAN" or conv.control_mode == "REVIEW_REQUIRED":
        return False, "CONVERSATION_NOT_AUTO"
    if conv.last_inbound_seq > ob.base_inbound_seq:
        return False, "CONVERSATION_CHANGED"
    to_addr = str(((ob.recipient_snapshot or {}).get("to") or (ob.payload or {}).get("to") or "")).strip().lower()
    if "@" not in to_addr:
        return False, "RECIPIENT_INVALID"
    allow = s.allowlist
    if allow:
        if to_addr not in allow and to_addr.split("@")[-1] not in allow:
            return False, "RECIPIENT_NOT_ALLOWLISTED"
    elif not s.is_demo:
        return False, "ALLOWLIST_NOT_CONFIGURED"
    if quote is not None and ob.purpose in ({"quote_delivery"} | FOLLOWUP_PURPOSES):
        if quote.expires_at and now >= quote.expires_at:
            return False, "QUOTE_EXPIRED"
        if ob.purpose == "quote_delivery" and quote.status != "ISSUED":
            return False, "QUOTE_NOT_ISSUED"
        if ob.purpose in FOLLOWUP_PURPOSES and quote.status != "SENT":
            return False, "QUOTE_NOT_SENT"
    if ob.purpose in FOLLOWUP_PURPOSES:
        tz = contact.timezone
        if not tz:
            return False, "TIMEZONE_UNKNOWN"
        ok, nxt = followups.allowed_send_time(now, tz)
        if not ok:
            return False, "RESCHEDULE_WINDOW"
    return True, None


def _block_before_submit(ctx, db: Session, ob: Outbox, draft: Draft | None, conv: Conversation, reason: str,
                         trace_id: str | None, now) -> None:
    ob.status = "BLOCKED" if reason not in ("TENANT_OUTBOUND_PAUSED", "CONTACT_BLOCKED", "CONVERSATION_CHANGED",
                                             "QUOTE_EXPIRED", "AUTHORIZER_DISABLED", "APPROVER_DISABLED") else "CANCELLED"
    ob.delivery_status = "CANCELLED"
    ob.blocked_reason = reason
    if draft is not None and draft.status in ("QUEUED", "APPROVED"):
        draft.status = "CANCELLED"
        draft.cancel_reason = reason
    audit(db, ob.tenant_id, "system", "delivery.blocked", "outbox", ob.id, reason=reason,
          after={"status": ob.status, "delivery_status": "CANCELLED", "blocked_reason": reason}, trace_id=trace_id)
    from ..v2.events import publish_event

    publish_event(db, ob.tenant_id, "delivery.blocked", "outbox", ob.id, payload={"status": "blocked"})


def ensure_reconcile_job(db: Session, ob: Outbox, *, round_no: int = 1, due_at=None, reason: str = "verify") -> Job:
    due = due_at or utcnow()
    return enqueue_job(db, tenant_id=ob.tenant_id, kind="RECONCILE", dedupe_key=f"reconcile:{ob.id}:v2:{round_no}",
                       due_at=due, conversation_id=ob.conversation_id,
                       payload={"outbox_id": ob.id, "round": round_no, "mode": "delivery"})


def _mark_sent_from_evidence(ctx, db: Session, att: DeliveryAttempt, ob: Outbox, *, sent_at, provider_ref: str | None,
                             source: str, trace_id: str | None, now) -> None:
    draft = db.get(Draft, ob.draft_id)
    quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
    conv = db.get(Conversation, ob.conversation_id)
    if ob.delivery_status == "SENT":
        return
    if ob.delivery_status in ("BOUNCED", "FAILED", "CANCELLED", "DELIVERED"):
        return  # never downgrade a terminal/confirmed state from a late event
    att.status = "SENT"
    att.sent_at = sent_at
    att.result_source = source
    if provider_ref:
        att.provider_ref = provider_ref
    ob.delivery_status = "SENT"
    ob.sent_at = sent_at
    ob.status = "SENT"
    ob.receipt_status = "sent_verified"
    ob.unknown_reason = None
    if draft is not None:
        draft.status = "SENT"
    payload = ob.payload or {}
    provider_msg_id = f"out:{ob.idempotency_key}"
    exists = db.query(Message).filter(Message.tenant_id == ob.tenant_id, Message.channel_account == conv.channel_account,
                                      Message.provider_message_id == provider_msg_id).first()
    if exists is None:
        db.add(Message(
            tenant_id=ob.tenant_id, conversation_id=conv.id, channel_account=conv.channel_account,
            provider_message_id=provider_msg_id, direction="outbound", body=payload.get("body", ""),
            body_hash=ob.payload_hash, language=(draft.language if draft else "en"), received_at=now,
            occurred_at=sent_at, seq=conv.last_inbound_seq, order_no=next_order_no(db, conv.id),
            delivery_status="sent", summary=payload.get("subject"),
        ))
    conv.version = conv.version + 1
    conv.last_activity_at = now
    if ob.purpose == "quote_delivery" and quote is not None:
        if quote.status == "ISSUED":
            quote.status = "SENT"
            quote.sent_at = sent_at
            if conv.stage not in ("WON", "LOST"):
                conv.stage = "QUOTED"
            conv.next_action = "await_reply_or_followup"
            audit(db, ob.tenant_id, "system", "quote.sent", "quote", quote.id,
                  after={"sent_at": iso(sent_at), "outbox_id": ob.id, "stage": conv.stage, "source": source,
                         "delivery_status": "SENT"}, trace_id=trace_id)
            anchor = "delivered" if ctx.settings.followup_anchor == "delivered" else "sent"
            if conv.control_mode == "HUMAN":
                add_notice(db, ob.tenant_id, conv.id, conv.owner_id, "manual_reminder",
                           f"报价 Q{quote.short_no} 已核实发出（{iso(sent_at)}）；当前为人工接管模式，不自动创建跟进。",
                           f"human_quote_sent:{quote.id}", now)
            elif conv.control_mode == "AUTO" and quote.expires_at:
                if anchor == "sent":
                    followups.schedule_after_delivery(db, quote, sent_at, ctx)
                else:
                    add_notice(db, ob.tenant_id, conv.id, conv.owner_id, "manual_reminder",
                               f"报价 Q{quote.short_no} 已发出但尚未收到送达回执；按企业配置仅在送达后跟进，请人工安排。",
                               f"followup_await_delivered:{quote.id}", now)
    elif ob.purpose == "followup_1":
        audit(db, ob.tenant_id, "system", "followup.sent", "quote", ob.quote_id,
              after={"step": 1, "sent_at": iso(sent_at), "source": source}, trace_id=trace_id)
        if quote is not None and quote.status == "SENT":
            followups.ensure_second_followup_job(db, quote, ob, sent_at)
    elif ob.purpose == "followup_2":
        audit(db, ob.tenant_id, "system", "followup.sent", "quote", ob.quote_id,
              after={"step": 2, "sent_at": iso(sent_at), "sequence_complete": True, "source": source}, trace_id=trace_id)
    elif ob.purpose == "clarification" and conv.next_action == "review_clarification":
        conv.next_action = "await_reply"
    elif ob.purpose == "knowledge_answer" and conv.next_action == "review_knowledge_answer":
        conv.next_action = "await_reply"
    from ..v2.events import publish_event

    publish_event(db, ob.tenant_id, "delivery.sent", "outbox", ob.id, version=conv.version,
                  payload={"delivery_status": "SENT", "stage": conv.stage})


def _send_snapshot(ob: Outbox) -> dict:
    payload = ob.payload or {}
    snap = ob.recipient_snapshot or {}
    to = snap.get("to") or payload.get("to")
    return {"to": [to] if isinstance(to, str) else list(to or []), "cc": list(snap.get("cc") or []),
            "subject": snap.get("subject") or payload.get("subject") or "", "body": payload.get("body") or "",
            "operation_key": ob.operation_key or ob.idempotency_key}


def process_delivery_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    """DELIVER job in Graph mode: commit SUBMITTING attempt -> single send -> record ACCEPTED."""
    outbox_id = job["payload"].get("outbox_id")
    tenant_id = job["tenant_id"]
    now = utcnow()
    with ctx.db.tx(tenant_id=tenant_id) as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        if ob is None:
            if j is not None:
                mark_job_done(db, j)
            return {"result": "outbox_missing"}
        prev = (db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob.id)
                .order_by(DeliveryAttempt.attempt_no.desc()).first())
        if prev is not None and prev.status in ACTIVE_ATTEMPT_STATES:
            # crash recovery / retried notify: NEVER POST again. Rebuild as reconcile only.
            if prev.status == "SUBMITTING":
                prev.status = "UNKNOWN"
                prev.error = "submission outcome not recorded before recovery"
                ob.delivery_status = "UNKNOWN"
                ob.unknown_reason = "SUBMISSION_OUTCOME_NOT_RECORDED"
            ensure_reconcile_job(db, ob, round_no=1, due_at=ctx.clock.now(db), reason="recovery")
            audit(db, ob.tenant_id, "system", "delivery.reconcile_only", "outbox", ob.id,
                  reason="unresolved attempt exists; rebuilt as RECONCILE, no second send", trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "reconcile_only", "outbox_id": ob.id, "attempt_status": prev.status}
        if ob.status not in ("QUEUED",) or (ob.delivery_status or "QUEUED") not in ("QUEUED", None):
            if j is not None:
                mark_job_done(db, j)
            return {"result": f"skip_{ob.status.lower()}"}
        draft = db.get(Draft, ob.draft_id)
        quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
        conv = db.get(Conversation, ob.conversation_id)
        contact = db.get(Contact, conv.contact_id)
        clock_now = ctx.clock.now(db)
        allowed, reason = final_authorize(ctx, db, ob, draft, quote, conv, contact, clock_now)
        if not allowed:
            if reason == "RESCHEDULE_WINDOW":
                tz = contact.timezone
                _ok, nxt = followups.allowed_send_time(clock_now, tz)
                if j is not None and nxt is not None:
                    j.state = "PENDING"
                    j.due_at = nxt
                    j.owner_token = None
                    j.lease_until = None
                    j.attempt = max(0, j.attempt - 1)
                    j.last_error = "rescheduled to local window"
                return {"result": "rescheduled_window", "next_due": iso(nxt) if nxt else None}
            _block_before_submit(ctx, db, ob, draft, conv, reason, trace_id, clock_now)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "blocked", "reason": reason}
        att_no = db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob.id).count() + 1
        op_key = ob.operation_key or ob.idempotency_key
        att = DeliveryAttempt(tenant_id=ob.tenant_id, outbox_id=ob.id, attempt_no=att_no, operation_key=op_key,
                              status="SUBMITTING", request_hash=ob.payload_hash, provider_response={})
        db.add(att)
        db.flush()
        ob.delivery_status = "SUBMITTING"
        ob.attempts = (ob.attempts or 0) + 1
        ob.authorized_by = ob.authorized_by or ob.dispatched_by
        snap = _send_snapshot(ob)
        account = account_for_conversation(db, ob.tenant_id, conv.channel_account)
        mailbox = _mailbox_for(account, ctx)
        conversation_id = conv.id
        att_id = att.id
        host = ctx.settings
    # ---- external calls OUTSIDE any DB transaction ----
    client = build_mail_client(ctx, mailbox)
    stage = "prepare"
    accepted = False
    provider_ref = None
    internet_message_id = None
    submit_error: GraphError | None = None
    prep_error: GraphError | None = None
    try:
        draft_ref = client.prepare_draft(to=snap["to"], cc=snap["cc"], subject=snap["subject"],
                                         body_text=snap["body"], operation_key=snap["operation_key"])
        stage = "submit"
        internet_message_id = draft_ref.get("internet_message_id")
        res = client.submit(draft_ref["draft_id"])
        accepted = bool(res.get("accepted"))
        provider_ref = res.get("provider_ref")
    except GraphError as exc:
        if stage == "prepare":
            prep_error = exc
        else:
            submit_error = exc
    if accepted and ctx.settings.fault_inject_after_send:
        # test hook: the provider accepted the send, then the process "crashes" before recording the result
        raise RuntimeError("SIMULATED_CRASH_AFTER_SEND")
    # ---- write back the attempt result ----
    with ctx.db.tx(tenant_id=tenant_id) as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        att = db.get(DeliveryAttempt, att_id)
        draft = db.get(Draft, ob.draft_id)
        quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
        conv = db.get(Conversation, ob.conversation_id)
        clock_now = ctx.clock.now(db)
        if accepted:
            att.status = "ACCEPTED"
            att.accepted_at = clock_now
            att.provider_ref = provider_ref
            att.internet_message_id = internet_message_id
            att.result_source = "provider_202"
            att.provider_response = {"http_status": 202}
            ob.delivery_status = "ACCEPTED"
            ob.accepted_at = clock_now
            ensure_reconcile_job(db, ob, round_no=1, due_at=clock_now, reason="verify sent copy")
            audit(db, ob.tenant_id, "system", "delivery.accepted", "outbox", ob.id,
                  after={"provider_ref": provider_ref, "delivery_status": "ACCEPTED", "attempt_id": att.id,
                         "note": "202 accepted is not delivery; sent copy not yet verified"}, trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            from ..v2.events import publish_event

            publish_event(db, ob.tenant_id, "delivery.accepted", "outbox", ob.id, payload={"delivery_status": "ACCEPTED"})
            return {"result": "accepted", "outbox_id": ob.id, "attempt_id": att.id}
        if prep_error is not None:
            att.status = "FAILED"
            att.result_source = "prepare_failed"
            att.error = f"{prep_error.kind}: {prep_error}"[:300]
            ob.delivery_status = "FAILED"
            ob.status = "FAILED"
            ob.failed_at = clock_now
            if draft is not None:
                draft.status = "FAILED"
                draft.cancel_reason = "DRAFT_PREPARE_FAILED"
            add_notice(db, ob.tenant_id, conv.id, conv.owner_id, "delivery_failed",
                       "邮件草稿创建失败（消息未发出）：请检查渠道配置或稍后重新审批，系统不会自动重发。",
                       f"prep_failed:{ob.id}", clock_now)
            audit(db, ob.tenant_id, "system", "delivery.failed", "outbox", ob.id, reason=att.error, trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "failed", "phase": "prepare", "reason": att.error}
        # submit error
        kind = submit_error.kind if submit_error else "uncertain"
        if kind == "rejected":
            att.status = "FAILED"
            att.result_source = "provider_rejected"
            att.error = f"rejected: {submit_error}"[:300]
            ob.delivery_status = "FAILED"
            ob.status = "FAILED"
            ob.failed_at = clock_now
            if draft is not None:
                draft.status = "FAILED"
                draft.cancel_reason = "DELIVERY_REJECTED"
            add_notice(db, ob.tenant_id, conv.id, conv.owner_id, "delivery_failed",
                       f"渠道明确拒绝发送（{submit_error}）：请核对收件人与草稿后重新审批，系统不会自动重试。",
                       f"delivery_failed:{ob.id}", clock_now)
            audit(db, ob.tenant_id, "system", "delivery.failed", "outbox", ob.id, reason=att.error, trace_id=trace_id)
            if j is not None:
                mark_job_done(db, j)
            return {"result": "failed", "phase": "submit", "reason": att.error}
        # uncertain: timeout / 5xx / 429 after submit attempt -> UNKNOWN, reconcile first, NEVER resend
        att.status = "UNKNOWN"
        att.result_source = "submit_uncertain"
        att.error = f"{kind}: {submit_error}"[:300] if submit_error else "uncertain"
        ob.delivery_status = "UNKNOWN"
        ob.unknown_reason = "SUBMIT_OUTCOME_UNKNOWN"
        if draft is not None:
            draft.status = "UNKNOWN"
        ensure_reconcile_job(db, ob, round_no=1, due_at=clock_now, reason="verify uncertain submit")
        audit(db, ob.tenant_id, "system", "delivery.unknown", "outbox", ob.id,
              reason=att.error, after={"delivery_status": "UNKNOWN", "attempt_id": att.id}, trace_id=trace_id)
        if j is not None:
            mark_job_done(db, j)
        from ..v2.events import publish_event

        publish_event(db, ob.tenant_id, "delivery.unknown", "outbox", ob.id, payload={"delivery_status": "UNKNOWN"})
        return {"result": "unknown", "outbox_id": ob.id, "reason": att.error}


def _apply_reconcile_result(ctx, db: Session, ob: Outbox, att: DeliveryAttempt | None, result: dict, *,
                            now, trace_id: str | None, trigger: str, round_no: int, job: Job | None) -> dict:
    status = result.get("status")
    if status == "sent_unique":
        draft = db.get(Draft, ob.draft_id)
        quote = db.get(Quote, ob.quote_id) if ob.quote_id else None
        conv = db.get(Conversation, ob.conversation_id)
        sent_at = parse_iso(result["sent_at"]) if result.get("sent_at") else now
        if att is not None:
            att.provider_response = {**(att.provider_response or {}), "reconcile": result}
            _mark_sent_from_evidence(ctx, db, att, ob, sent_at=sent_at, provider_ref=result.get("provider_ref"),
                                     source=f"reconcile_sent_copy_{trigger}", trace_id=trace_id, now=now)
        audit(db, ob.tenant_id, "system", "delivery.reconciled_sent", "outbox", ob.id,
              after={"sent_at": iso(sent_at), "trigger": trigger, "source": "unique_sent_copy"}, trace_id=trace_id)
        if job is not None:
            mark_job_done(db, job)
        return {"result": "sent_verified", "outbox_id": ob.id, "sent_at": iso(sent_at)}
    if status == "ambiguous":
        att_status = att.status if att else "UNKNOWN"
        ob.delivery_status = "UNKNOWN"
        ob.unknown_reason = "AMBIGUOUS_SENT_COPY"
        add_notice(db, ob.tenant_id, ob.conversation_id, None, "unknown_delivery",
                   "在已发送副本中找到多封匹配邮件，无法确认归属：请人工核对渠道记录，系统不会重发。",
                   f"ambiguous_sent:{ob.id}", now)
        audit(db, ob.tenant_id, "system", "delivery.reconcile_ambiguous", "outbox", ob.id,
              reason="multiple sent copies matched operation key", trace_id=trace_id)
        if job is not None:
            mark_job_done(db, job)
        return {"result": "ambiguous", "outbox_id": ob.id}
    # not found (or provider error reported as not_found_unavailable)
    if round_no < RECONCILE_MAX_ROUNDS:
        if job is not None:
            job.state = "PENDING"
            job.owner_token = None
            job.lease_until = None
            job.attempt = 0
            job.due_at = now + timedelta(seconds=60 * round_no)
            job.next_retry_at = None
            job.payload = {**(job.payload or {}), "round": round_no + 1, "mode": "delivery"}
            job.last_error = f"sent copy not found yet (round {round_no})"
        if att is not None:
            att.provider_response = {**(att.provider_response or {}), "reconcile_not_found_round": round_no}
        return {"result": "not_found_yet", "round": round_no + 1}
    # exhausted: remain UNKNOWN, require human, never resend
    if att is not None and att.status in ("ACCEPTED", "SUBMITTING"):
        att.status = "UNKNOWN"
        att.result_source = "reconcile_exhausted"
    ob.delivery_status = "UNKNOWN"
    ob.status = "UNKNOWN" if ob.status not in ("SENT",) else ob.status
    ob.unknown_reason = ob.unknown_reason or "SENT_COPY_NOT_VERIFIED"
    draft = db.get(Draft, ob.draft_id)
    if draft is not None and draft.status in ("QUEUED",):
        draft.status = "UNKNOWN"
    add_notice(db, ob.tenant_id, ob.conversation_id, None, "unknown_delivery",
               "投递未获得可核实的已发送证据：已暂停自动处理，请人工核对渠道记录后再决定下一步，系统不会自动重发。",
               f"unknown_delivery_v2:{ob.id}", now)
    audit(db, ob.tenant_id, "system", "delivery.reconcile_exhausted", "outbox", ob.id,
          reason=f"no sent copy after {RECONCILE_MAX_ROUNDS} rounds; kept UNKNOWN", trace_id=trace_id)
    if job is not None:
        mark_job_done(db, job)
    return {"result": "still_unknown", "outbox_id": ob.id}


def process_reconcile_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    """Verify an existing delivery attempt via sent copy. NEVER sends."""
    outbox_id = job["payload"].get("outbox_id")
    tenant_id = job["tenant_id"]
    round_no = int(job["payload"].get("round", 1) or 1)
    with ctx.db.tx(tenant_id=tenant_id) as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        if ob is None:
            if j is not None:
                mark_job_done(db, j)
            return {"result": "outbox_missing"}
        if ob.delivery_status in ("SENT", "DELIVERED", "BOUNCED", "FAILED", "CANCELLED"):
            if j is not None:
                mark_job_done(db, j)
            return {"result": f"skip_{ob.delivery_status.lower()}"}
        att = (db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob.id)
               .order_by(DeliveryAttempt.attempt_no.desc()).first())
        if att is None:
            if j is not None:
                mark_job_done(db, j)
            return {"result": "no_attempt"}
        if att.status == "SUBMITTING":
            # outcome never recorded (crash): mark unknown, then verify via provider evidence
            att.status = "UNKNOWN"
            att.error = att.error or "outcome not recorded"
            ob.delivery_status = "UNKNOWN"
            ob.unknown_reason = "SUBMISSION_OUTCOME_NOT_RECORDED"
        conversation_id = ob.conversation_id
        conv = db.get(Conversation, conversation_id)
        account = account_for_conversation(db, ob.tenant_id, conv.channel_account) if conv else None
        mailbox = _mailbox_for(account, ctx)
        op_key = att.operation_key
    client = build_mail_client(ctx, mailbox)
    try:
        result = client.reconcile(op_key)
    except GraphError as exc:
        result = {"status": "not_found", "error": f"{exc.kind}: {exc}"}
    now = utcnow()
    with ctx.db.tx(tenant_id=tenant_id) as db:
        ob = db.get(Outbox, outbox_id)
        j = db.get(Job, job["id"])
        att = (db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob.id)
               .order_by(DeliveryAttempt.attempt_no.desc()).first())
        return _apply_reconcile_result(ctx, db, ob, att, result, now=ctx.clock.now(db), trace_id=trace_id,
                                       trigger="auto", round_no=round_no, job=j)


def reconcile_outbox(ctx, tenant_id: str, outbox_id: str, *, reason: str, actor_id: str | None,
                     trace_id: str | None = None, only_existing: bool = True) -> dict:
    """Manual reconcile endpoint: query existing evidence only, never sends."""
    with ctx.db.tx(tenant_id=tenant_id) as db:
        ob = db.get(Outbox, outbox_id)
        if ob is None or ob.tenant_id != tenant_id:
            raise AppError("投递记录不存在", code="NOT_FOUND", status=404)
        if ob.delivery_status in ("SENT", "DELIVERED", "BOUNCED", "FAILED", "CANCELLED"):
            return {"reconciled": False, "delivery_status": ob.delivery_status,
                    "note": "terminal state; no further action"}
        att = (db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob.id)
               .order_by(DeliveryAttempt.attempt_no.desc()).first())
        if att is None:
            from ..services import outbound as v1_outbound

            if ob.status == "UNKNOWN" and ctx.settings.outbound_mode != "graph":
                res = v1_outbound.manual_reconcile_outbox(ctx, db, ob, actor_id or "system", reason, trace_id)
                return res
            return {"reconciled": False, "delivery_status": ob.delivery_status or "QUEUED",
                    "note": "no delivery attempt exists (still queued before submit); nothing was sent"}
        if att.status == "SUBMITTING":
            att.status = "UNKNOWN"
            att.error = att.error or "outcome not recorded"
            ob.delivery_status = "UNKNOWN"
        conv = db.get(Conversation, ob.conversation_id)
        account = account_for_conversation(db, tenant_id, conv.channel_account) if conv else None
        mailbox = _mailbox_for(account, ctx)
        op_key = att.operation_key
        job = (db.query(Job).filter(Job.dedupe_key == f"reconcile:{ob.id}:v2:1").first())
    client = build_mail_client(ctx, mailbox)
    try:
        result = client.reconcile(op_key)
    except GraphError as exc:
        result = {"status": "not_found", "error": f"{exc.kind}: {exc}"}
    with ctx.db.tx(tenant_id=tenant_id) as db:
        ob = db.get(Outbox, outbox_id)
        att = (db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob.id)
               .order_by(DeliveryAttempt.attempt_no.desc()).first())
        now = ctx.clock.now(db)
        audit(db, tenant_id, actor_id or "system", "delivery.manual_reconcile", "outbox", ob.id, reason=reason,
              after={"reconcile_result": result.get("status")}, trace_id=trace_id)
        if result.get("status") == "sent_unique":
            out = _apply_reconcile_result(ctx, db, ob, att, result, now=now, trace_id=trace_id, trigger="manual",
                                          round_no=RECONCILE_MAX_ROUNDS, job=None)
            # auto reconcile job is now obsolete
            jj = db.query(Job).filter(Job.dedupe_key == f"reconcile:{ob.id}:v2:1").first()
            if jj is not None and jj.state in ("PENDING", "RUNNING"):
                mark_job_done(db, jj)
            return {"reconciled": True, "delivery_status": ob.delivery_status, "sent_at": iso(ob.sent_at),
                    "detail": out}
        return {"reconciled": False, "delivery_status": ob.delivery_status or "UNKNOWN",
                "note": "no unique sent copy found; kept current state, not re-sent", "detail": result}


def handle_sent_copy(ctx, tenant_id: str, msg: dict, *, trace_id: str | None = None) -> dict:
    """Called from mail sync when an own Sent Items copy (with our operation header) is ingested."""
    headers = {h.get("name", "").lower(): h.get("value") for h in (msg.get("internetMessageHeaders") or [])}
    op_key = headers.get(OPERATION_HEADER)
    if not op_key:
        return {"matched": False, "reason": "no_operation_header"}
    with ctx.db.tx(tenant_id=tenant_id) as db:
        att = db.query(DeliveryAttempt).filter(DeliveryAttempt.tenant_id == tenant_id,
                                               DeliveryAttempt.operation_key == op_key).first()
        if att is None:
            return {"matched": False, "reason": "unknown_operation"}
        ob = db.get(Outbox, att.outbox_id)
        if att.status == "SENT" or ob.delivery_status == "SENT":
            return {"matched": True, "already": True, "outbox_id": ob.id}
        sent_at = parse_iso(msg.get("sentDateTime") or msg.get("receivedDateTime"))
        att.provider_ref = att.provider_ref or msg.get("id")
        _mark_sent_from_evidence(ctx, db, att, ob, sent_at=sent_at, provider_ref=msg.get("id"),
                                 source="sent_copy_event", trace_id=trace_id, now=ctx.clock.now(db))
        audit(db, tenant_id, "system", "delivery.sent_copy_matched", "outbox", ob.id,
              after={"sent_at": iso(sent_at), "internet_message_id": msg.get("internetMessageId")}, trace_id=trace_id)
        jj = db.query(Job).filter(Job.dedupe_key == f"reconcile:{ob.id}:v2:1").first()
        if jj is not None and jj.state in ("PENDING", "RUNNING"):
            mark_job_done(db, jj)
        return {"matched": True, "outbox_id": ob.id, "sent_at": iso(sent_at)}


def handle_bounce(ctx, tenant_id: str, msg: dict, *, trace_id: str | None = None) -> dict:
    """A late NDR cancels pending reminders; never touches confirmed history other than marking BOUNCED."""
    headers = {h.get("name", "").lower(): h.get("value") or "" for h in (msg.get("internetMessageHeaders") or [])}
    body = ((msg.get("body") or {}).get("content") or "") if isinstance(msg.get("body"), dict) else ""
    op_key = headers.get(OPERATION_HEADER)
    if not op_key:
        import re

        m = re.search(r"draft:[0-9a-f]{24}:v\d+:[0-9a-f]{12}", body)
        op_key = m.group(0) if m else None
    with ctx.db.tx(tenant_id=tenant_id) as db:
        att = None
        if op_key:
            att = db.query(DeliveryAttempt).filter(DeliveryAttempt.tenant_id == tenant_id,
                                                   DeliveryAttempt.operation_key == op_key).first()
        if att is None:
            imid = headers.get("x-original-internet-message-id")
            if imid:
                att = db.query(DeliveryAttempt).filter(DeliveryAttempt.tenant_id == tenant_id,
                                                       DeliveryAttempt.internet_message_id == imid).first()
        if att is None:
            return {"matched": False, "reason": "no_delivery_match"}
        ob = db.get(Outbox, att.outbox_id)
        now = ctx.clock.now(db)
        if ob.delivery_status == "BOUNCED":
            return {"matched": True, "already": True, "outbox_id": ob.id}
        previous = ob.delivery_status
        att.status = "BOUNCED"
        att.error = "bounce notification received"[:300]
        ob.delivery_status = "BOUNCED"
        ob.status = "FAILED"
        ob.failed_at = now
        ob.unknown_reason = "BOUNCED"
        draft = db.get(Draft, ob.draft_id)
        if draft is not None:
            draft.status = "BLOCKED" if draft.status == "SENT" else "CANCELLED"
            draft.cancel_reason = "DELIVERY_BOUNCED"
        conv = db.get(Conversation, ob.conversation_id)
        if conv is not None:
            cancelled = cancel_conversation_plans(db, conv, "DELIVERY_BOUNCED", kinds={"FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"},
                                                  draft_purposes={"followup_1", "followup_2"})
            # also cancel any queued (not yet submitting) follow-up outbox rows so they can never be sent
            queued_fu = (db.query(Outbox).filter(Outbox.tenant_id == tenant_id, Outbox.conversation_id == conv.id,
                                                 Outbox.purpose.in_(tuple(FOLLOWUP_PURPOSES)), Outbox.id != ob.id,
                                                 Outbox.status == "QUEUED").all())
            for q in queued_fu:
                q.status = "CANCELLED"
                q.delivery_status = "CANCELLED"
                q.blocked_reason = "DELIVERY_BOUNCED"
            add_notice(db, tenant_id, conv.id, conv.owner_id, "delivery_bounced",
                       "收到退信通知：该投递判定为 BOUNCED，相关未发送的跟进提醒已取消，请核对收件地址后人工决定是否重新发送。",
                       f"bounced:{ob.id}", now)
        audit(db, tenant_id, "system", "delivery.bounced", "outbox", ob.id,
              reason="bounce notification", before={"delivery_status": previous},
              after={"delivery_status": "BOUNCED", "internet_message_id": msg.get("internetMessageId")}, trace_id=trace_id)
        from ..v2.events import publish_event

        publish_event(db, tenant_id, "delivery.bounced", "outbox", ob.id, payload={"delivery_status": "BOUNCED"})
        return {"matched": True, "outbox_id": ob.id, "delivery_status": "BOUNCED"}
