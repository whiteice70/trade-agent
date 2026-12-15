"""Draft editing, approval and dispatch into the transactional outbox."""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..adapters.channel import SINK_MODES
from ..domain import quote_policy
from ..errors import AppError, ConflictError, NotFoundError, PreconditionError, StaleVersionError
from ..models import Approval, Contact, Conversation, Draft, Outbox, Quote
from ..utils import iso, jhash
from .audit import audit
from .jobs import enqueue_job

EDITABLE_STATUSES = {"PENDING_APPROVAL", "APPROVED", "FAILED", "DRAFT"}
FOLLOWUP_PURPOSES = {"followup_1", "followup_2"}


def _normalize_sink_mode(ctx, sink_mode: str | None) -> str:
    if not sink_mode:
        return "success"
    if not ctx.settings.is_demo:
        return "success"
    alias = {"unknown": "accept_then_timeout", "fail": "explicit_fail", "ok": "success"}.get(sink_mode, sink_mode)
    return alias if alias in SINK_MODES else "success"


def _check_protected_facts(draft: Draft, new_content: str, quote: Quote | None) -> None:
    if draft.purpose != "quote_delivery" or quote is None:
        return
    from ..utils import money_str

    # user-visible protected facts only: quote number, SKU, formatted amounts, currency, validity timestamp.
    # (integer minor units are an internal representation and never appear in the rendered body)
    required = [f"Q{quote.short_no}", quote.sku, quote.currency, money_str(quote.total_minor),
                money_str(quote.subtotal_minor)]
    if quote.expires_at:
        required.append(iso(quote.expires_at))
    missing = [r for r in required if r and r not in new_content]
    if missing:
        raise PreconditionError(
            "报价正文不得删改受保护事实（金额、条款、有效期、报价单号）",
            code="PROTECTED_FACTS_MODIFIED", next_action="restore_quote_template",
            details={"missing": missing},
        )


def patch_draft(ctx, db: Session, draft: Draft, *, content: str, expected_version: int, actor_id: str,
                reason: str | None, trace_id: str | None = None) -> Draft:
    if draft.status not in EDITABLE_STATUSES:
        raise ConflictError("草稿当前状态不可编辑", code="DRAFT_NOT_EDITABLE", next_action="reload_draft")
    if expected_version != draft.version:
        raise StaleVersionError("草稿已被修改，请比较新版本后再提交。")
    if not content or not content.strip():
        raise AppError("草稿内容不能为空", code="EMPTY_CONTENT", status=400)
    if content == draft.content:
        return draft
    quote = db.get(Quote, draft.quote_id) if draft.quote_id else None
    _check_protected_facts(draft, content, quote)
    before = {"version": draft.version, "status": draft.status, "content": draft.content,
              "approved_hash": draft.approved_hash}
    draft.content = content
    draft.version = draft.version + 1
    draft.content_hash = jhash({"text": content})
    draft.status = "PENDING_APPROVAL"
    draft.approved_by = None
    draft.approved_at = None
    draft.approved_hash = None
    draft.cancel_reason = None
    db.add(Approval(tenant_id=draft.tenant_id, draft_id=draft.id, actor_id=actor_id, decision="revoked",
                    content_hash=draft.content_hash, reason=reason or "draft edited"))
    audit(db, draft.tenant_id, actor_id, "draft.edited", "draft", draft.id, reason=reason,
          before={"version": before["version"], "status": before["status"], "content": before["content"]},
          after={"version": draft.version, "status": draft.status, "content": content,
                 "content_hash": draft.content_hash}, trace_id=trace_id)
    db.flush()
    return draft


def approve_draft(ctx, db: Session, draft: Draft, *, content_hash: str, actor_id: str, reason: str | None,
                  trace_id: str | None = None, expected_version: int | None = None) -> Draft:
    if expected_version is not None and expected_version != draft.version:
        raise StaleVersionError("草稿版本已变化，请刷新后重新确认。")
    if draft.status == "APPROVED" and draft.approved_hash == draft.content_hash and content_hash == draft.content_hash:
        return draft  # idempotent re-approve
    if draft.status != "PENDING_APPROVAL":
        raise ConflictError(f"草稿状态为 {draft.status}，不可批准", code="DRAFT_NOT_PENDING", next_action="reload_draft")
    if content_hash != draft.content_hash:
        raise ConflictError("草稿内容或摘要已变化，请刷新后重新审阅。", code="CONTENT_HASH_MISMATCH",
                            next_action="reload_draft")
    conv = db.get(Conversation, draft.conversation_id)
    contact = db.get(Contact, conv.contact_id) if conv else None
    if contact and contact.do_not_contact:
        raise PreconditionError("联系人已拒联，禁止批准对外草稿", code="CONTACT_BLOCKED", next_action="none")
    if conv and conv.control_mode == "BLOCKED":
        raise PreconditionError("会话处于阻断状态，禁止批准对外草稿", code="CONTROL_BLOCKED", next_action="none")
    if draft.purpose in FOLLOWUP_PURPOSES and conv and conv.control_mode == "HUMAN":
        raise PreconditionError("人工接管模式下不自动跟进，请由接管人人工处理", code="HUMAN_MODE_NO_AUTO_FOLLOWUP",
                                next_action="manual_followup")
    # quote-dependent drafts: verify dependency hash still matches issued body
    if draft.quote_id:
        quote = db.get(Quote, draft.quote_id)
        if quote is None:
            raise PreconditionError("关联报价不存在", code="QUOTE_MISSING")
        if draft.purpose == "quote_delivery":
            if quote.status != "ISSUED":
                raise PreconditionError("关联报价未处于已签发状态", code="QUOTE_NOT_ISSUED", next_action="reload_quote",
                                        details={"quote_status": quote.status})
            if draft.depends_hash != quote.body_hash:
                raise PreconditionError("报价正文已变化，原草稿依赖失效，请重新签发。", code="QUOTE_DEPENDENCY_CHANGED",
                                        next_action="reissue_quote")
        elif draft.purpose in FOLLOWUP_PURPOSES:
            if quote.status != "SENT":
                raise PreconditionError("原报价未成功送达，不能批准跟进草稿。", code="QUOTE_NOT_SENT",
                                        next_action="reload_quote", details={"quote_status": quote.status})
        now = ctx.clock.now(db)
        if draft.purpose in ({"quote_delivery"} | FOLLOWUP_PURPOSES) and quote.expires_at and now >= quote.expires_at:
            quote.status = "EXPIRED"
            raise PreconditionError("报价已过期，禁止批准投递。", code="QUOTE_EXPIRED", next_action="requote")
    draft.status = "APPROVED"
    draft.approved_by = actor_id
    draft.approved_at = ctx.clock.now(db)
    draft.approved_hash = draft.content_hash
    db.add(Approval(tenant_id=draft.tenant_id, draft_id=draft.id, actor_id=actor_id, decision="approved",
                    content_hash=draft.content_hash, reason=reason))
    audit(db, draft.tenant_id, actor_id, "draft.approved", "draft", draft.id, reason=reason,
          before={"status": "PENDING_APPROVAL"}, after={"status": "APPROVED", "content_hash": draft.content_hash},
          trace_id=trace_id)
    db.flush()
    return draft


def outbox_idempotency_key(draft: Draft) -> str:
    return f"draft:{draft.id}:v{draft.version}:{draft.content_hash[:12]}"


def dispatch_draft(ctx, db: Session, draft: Draft, *, content_hash: str | None, actor_id: str,
                   trace_id: str | None = None, sink_mode: str | None = None, expected_version: int | None = None) -> tuple[Outbox, bool]:
    """Approve->dispatch: creates exactly one outbox row + DELIVER job per approved draft version."""
    if expected_version is not None and expected_version != draft.version:
        raise StaleVersionError("草稿版本已变化，请刷新后重新确认。")
    if content_hash is not None and content_hash != draft.content_hash:
        raise ConflictError("草稿内容摘要不一致，请刷新后重新确认。", code="CONTENT_HASH_MISMATCH", next_action="reload_draft")
    # double-click: already queued -> return existing outbox
    if draft.status == "QUEUED":
        existing = db.query(Outbox).filter(Outbox.draft_id == draft.id, Outbox.idempotency_key == outbox_idempotency_key(draft)).first()
        if existing is not None:
            return existing, True
        raise ConflictError("草稿已进入投递队列", code="DRAFT_ALREADY_QUEUED", next_action="check_outbox")
    if draft.status != "APPROVED":
        raise PreconditionError("草稿尚未批准，不能投递", code="DRAFT_NOT_APPROVED", next_action="approve_draft",
                                details={"status": draft.status})
    if draft.approved_hash != draft.content_hash:
        raise PreconditionError("批准内容与当前正文不一致，请重新审批", code="APPROVAL_INVALID", next_action="reapprove")

    conv = db.get(Conversation, draft.conversation_id)
    contact = db.get(Contact, conv.contact_id)
    now = ctx.clock.now(db)
    if contact.do_not_contact:
        raise PreconditionError("联系人已拒联，禁止任何外联", code="CONTACT_BLOCKED", next_action="none")
    if conv.control_mode == "BLOCKED":
        raise PreconditionError("会话处于阻断状态，禁止投递", code="CONTROL_BLOCKED", next_action="none")
    is_followup = draft.purpose in FOLLOWUP_PURPOSES
    if is_followup and conv.control_mode == "HUMAN":
        raise PreconditionError("人工接管模式下不自动跟进", code="HUMAN_MODE_NO_AUTO_FOLLOWUP", next_action="manual_followup")

    quote = db.get(Quote, draft.quote_id) if draft.quote_id else None
    if draft.purpose == "quote_delivery":
        if quote is None or quote.status != "ISSUED":
            raise PreconditionError("报价未签发或状态已变化，不能投递", code="QUOTE_NOT_ISSUED", next_action="reload_quote")
        if draft.depends_hash != quote.body_hash:
            raise PreconditionError("报价正文已变化，请重新签发", code="QUOTE_DEPENDENCY_CHANGED", next_action="reissue_quote")
    if is_followup and quote is not None:
        if quote.status != "SENT":
            raise PreconditionError("原报价未成功送达，不能发送跟进", code="QUOTE_NOT_SENT", next_action="reload_quote")
        if quote.expires_at and now >= quote.expires_at:
            quote.status = "EXPIRED"
            draft.status = "CANCELLED"
            draft.cancel_reason = "QUOTE_EXPIRED"
            raise PreconditionError("报价已过期，原提醒取消，请重新核价。", code="QUOTE_EXPIRED", next_action="requote")

    key = outbox_idempotency_key(draft)
    existing = db.query(Outbox).filter(Outbox.idempotency_key == key).first()
    if existing is not None:
        return existing, True

    to_addr = contact.email or f"{contact.external_contact_id}@contacts.example"
    subject = {
        "clarification": f"Re: your inquiry ({conv.external_thread_id})",
        "knowledge_answer": f"Re: your product question ({conv.external_thread_id})",
        "quote_delivery": f"Quotation Q{quote.short_no} — {quote.sku}" if quote else "Quotation",
        "followup_1": f"Follow-up on Quotation Q{quote.short_no}" if quote else "Follow-up",
        "followup_2": f"Follow-up on Quotation Q{quote.short_no}" if quote else "Follow-up",
    }.get(draft.purpose, "Message")
    payload = {
        "channel": "simulated_mail",
        "to": to_addr,
        "subject": subject,
        "body": draft.content,
        "purpose": draft.purpose,
        "quote_id": draft.quote_id,
        "draft_version": draft.version,
        "language": draft.language,
    }
    ob = Outbox(
        tenant_id=draft.tenant_id,
        conversation_id=conv.id,
        draft_id=draft.id,
        quote_id=draft.quote_id,
        purpose=draft.purpose,
        idempotency_key=key,
        payload_hash=draft.content_hash,
        payload=payload,
        sink_mode=_normalize_sink_mode(ctx, sink_mode),
        status="QUEUED",
        base_inbound_seq=conv.last_inbound_seq,
        dispatched_by=actor_id,
    )
    db.add(ob)
    db.flush()
    draft.status = "QUEUED"
    enqueue_job(db, tenant_id=draft.tenant_id, kind="DELIVER", dedupe_key=f"deliver:{ob.id}", due_at=now,
                conversation_id=conv.id, payload={"outbox_id": ob.id})
    from ..integrations.delivery import enrich_dispatch_fields

    enrich_dispatch_fields(ctx, db, draft, ob, conv, contact, actor_id)
    audit(db, draft.tenant_id, actor_id, "outbox.queued", "outbox", ob.id,
          after={"draft_id": draft.id, "idempotency_key": key, "purpose": draft.purpose, "sink_mode": ob.sink_mode,
                 "base_inbound_seq": ob.base_inbound_seq, "delivery_status": ob.delivery_status,
                 "operation_key": ob.operation_key}, trace_id=trace_id)
    from ..v2.events import publish_event

    publish_event(db, draft.tenant_id, "delivery.queued", "outbox", ob.id,
                  payload={"status": "queued", "delivery_status": "QUEUED"})
    db.flush()
    return ob, False
