"""Quote lifecycle: PREVIEW -> APPROVED -> ISSUED (immutable body + delivery draft)."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from ..domain.quote_policy import evaluate_quote, render_quote_body
from ..errors import ConflictError, PreconditionError, StaleVersionError
from ..models import Confirmation, Contact, Conversation, Draft, Job, Outbox, Quote, Requirement
from ..utils import iso, jhash
from .audit import audit
from .common import (
    ACTIVE_QUOTE_STATUSES,
    FOLLOWUP_KINDS,
    build_quote_ctx,
    cancel_conversation_plans,
)
from .jobs import enqueue_job  # noqa: F401


def commercial_hash(q) -> str:
    def g(k):
        return q[k] if isinstance(q, dict) else getattr(q, k)

    return jhash({
        "sku": g("sku"), "quantity": g("quantity"), "packaging": g("packaging"),
        "destination_country": g("destination_country"), "unit_price_minor": g("unit_price_minor"),
        "discount_bps": g("discount_bps"), "subtotal_minor": g("subtotal_minor"),
        "discount_minor": g("discount_minor"), "total_minor": g("total_minor"), "currency": g("currency"),
        "incoterm": g("incoterm"), "incoterm_place": g("incoterm_place"), "validity_days": g("validity_days"),
        "policy_version": g("policy_version"), "requirements_fingerprint": g("requirements_fingerprint"),
    })


def _next_short_no(db: Session, conversation_id: str) -> int:
    q = db.query(Quote).filter(Quote.conversation_id == conversation_id).order_by(Quote.short_no.desc()).first()
    return (q.short_no if q else 0) + 1


def create_quote(ctx, db: Session, conv: Conversation, actor_id: str, *, revision: int | None = None,
                 policy_version: str | None = None, trace_id: str | None = None) -> Quote:
    now = ctx.clock.now(db)
    req = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
    if req is None:
        raise PreconditionError("会话尚无需求版本，无法创建报价", code="REQUIREMENTS_MISSING", next_action="process_inbound")
    if revision is not None and int(revision) != req.revision:
        raise StaleVersionError("需求已更新，请基于最新需求重新核价。", code="STALE_REQUIREMENTS",
                               details={"current_revision": req.revision})
    contact = db.get(Contact, conv.contact_id)
    qctx = build_quote_ctx(db, conv.tenant_id, conv.id, req.fields, req.signals, req.conflicts, now)
    preview = evaluate_quote(qctx, now)
    if policy_version and preview["policy_version"] != policy_version:
        raise ConflictError("价格政策版本已变化，请刷新后重新核价。", code="POLICY_VERSION_MISMATCH",
                            next_action="reload_quote_preview",
                            details={"current_policy_version": preview["policy_version"]})
    if preview["blockers"] or not preview.get("totals"):
        raise PreconditionError("存在未决阻断项，不能创建报价候选。", code="QUOTE_BLOCKED",
                                next_action=preview["next_action"], details={"blockers": preview["blockers"]})
    totals = preview["totals"]
    line = preview["lines"][0]

    # supersede open draft quotes (not yet issued); issued/sent ones are superseded at issue time
    olds = db.query(Quote).filter(Quote.tenant_id == conv.tenant_id, Quote.conversation_id == conv.id,
                                  Quote.status.in_(("PREVIEW", "APPROVED"))).all()
    for old in olds:
        old.status = "SUPERSEDED"
        for d in db.query(Draft).filter(Draft.quote_id == old.id, Draft.status.in_(("PENDING_APPROVAL", "APPROVED"))).all():
            d.status = "CANCELLED"
            d.cancel_reason = "NEW_QUOTE_CANDIDATE"

    sku = req.fields.get("sku")
    prod = qctx["product"]
    q = Quote(
        tenant_id=conv.tenant_id, conversation_id=conv.id, short_no=_next_short_no(db, conv.id),
        revision=req.revision, requirements_fingerprint=req.fingerprint,
        requirements_snapshot={"revision": req.revision, "fields": req.fields, "signals": req.signals,
                               "conflicts": req.conflicts, "missing": req.missing},
        sku=sku, product_name=prod["name"], quantity=int(req.fields["quantity"]), cartons=preview.get("cartons"),
        packaging=req.fields["packaging"], destination_country=req.fields.get("destination_country"),
        unit_price_minor=int(line["unit_price_minor"]), discount_bps=int(preview["discount_bps"]),
        subtotal_minor=int(totals["subtotal_minor"]), discount_minor=int(totals["discount_minor"]),
        total_minor=int(totals["total_minor"]), currency=totals["currency"], incoterm=preview["incoterm"],
        incoterm_place=preview["incoterm_place"], validity_days=int(preview["validity_days"]),
        policy_version=preview["policy_version"], price_book_id=qctx["price_book"]["id"],
        conditions={
            "exclusions": preview["exclusions"], "discount_approved": preview["discount_approved"],
            "confirmation_ids": preview["confirmation_ids"], "notes": preview["notes"],
            "policy_refs": preview["policy_refs"], "unit_price": line["unit_price"],
        },
        blockers=[], status="PREVIEW", version=1,
    )
    q.commercial_hash = commercial_hash(q)
    db.add(q)
    db.flush()
    conv.active_quote_id = q.id
    conv.version = conv.version + 1
    conv.last_activity_at = now
    audit(db, conv.tenant_id, actor_id, "quote.created", "quote", q.id,
          after={"short_no": q.short_no, "total_minor": q.total_minor, "discount_bps": q.discount_bps,
                 "status": q.status, "policy_version": q.policy_version,
                 "requirements_revision": q.revision}, trace_id=trace_id)
    return q


def revalidate_quote(ctx, db: Session, quote: Quote, now) -> dict:
    """Re-read policy, requirements, confirmations; raise if anything changed. Returns preview."""
    conv = db.get(Conversation, quote.conversation_id)
    req = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
    if req is None or req.fingerprint != quote.requirements_fingerprint or req.revision != quote.revision:
        raise ConflictError("客户需求已变化，原报价条件失效，请重新核价。", code="STALE_REQUIREMENTS",
                            next_action="reload_conversation")
    qctx = build_quote_ctx(db, conv.tenant_id, conv.id, req.fields, req.signals, req.conflicts, now)
    preview = evaluate_quote(qctx, now)
    if preview["blockers"] or not preview.get("totals"):
        raise PreconditionError("报价前置条件不再满足，请重新核对。", code="QUOTE_BLOCKED",
                                next_action=preview["next_action"], details={"blockers": preview["blockers"]})
    totals = preview["totals"]
    if (
        preview["policy_version"] != quote.policy_version
        or int(preview["lines"][0]["unit_price_minor"]) != quote.unit_price_minor
        or int(totals["total_minor"]) != quote.total_minor
        or int(totals["subtotal_minor"]) != quote.subtotal_minor
        or bool(preview["discount_approved"]) != bool((quote.conditions or {}).get("discount_approved"))
    ):
        raise ConflictError("价格政策或确认凭据已变化，报价金额需重新核对。", code="QUOTE_CHANGED",
                            next_action="reload_quote_preview")
    if commercial_hash(quote) != quote.commercial_hash:
        raise ConflictError("报价摘要不一致，请重新创建报价。", code="QUOTE_CHANGED", next_action="reload_quote_preview")
    return preview


def approve_quote(ctx, db: Session, quote: Quote, actor_id: str, *, content_hash: str | None,
                  expected_version: int | None, trace_id: str | None = None) -> Quote:
    now = ctx.clock.now(db)
    if expected_version is not None and expected_version != quote.version:
        raise StaleVersionError("报价版本已变化，请刷新后重新审批。")
    if quote.status != "PREVIEW":
        raise ConflictError(f"报价状态为 {quote.status}，不可批准", code="QUOTE_NOT_PREVIEW", next_action="reload_quote")
    if content_hash is not None and content_hash != quote.commercial_hash:
        raise ConflictError("报价商业条件已变化，请刷新预览后重新确认。", code="CONTENT_HASH_MISMATCH",
                            next_action="reload_quote_preview")
    revalidate_quote(ctx, db, quote, now)
    quote.status = "APPROVED"
    quote.approved_by = actor_id
    quote.approved_at = now
    quote.version = quote.version + 1
    audit(db, quote.tenant_id, actor_id, "quote.approved", "quote", quote.id,
          before={"status": "PREVIEW"}, after={"status": "APPROVED", "commercial_hash": quote.commercial_hash},
          trace_id=trace_id)
    db.flush()
    return quote


def issue_quote(ctx, db: Session, quote: Quote, actor_id: str, *, expected_version: int | None,
                trace_id: str | None = None) -> tuple[Quote, Draft]:
    now = ctx.clock.now(db)
    if expected_version is not None and expected_version != quote.version:
        raise StaleVersionError("报价版本已变化，请刷新后重新签发。")
    if quote.status != "APPROVED":
        raise ConflictError(f"报价状态为 {quote.status}，需先批准再签发", code="QUOTE_NOT_APPROVED",
                            next_action="approve_quote")
    revalidate_quote(ctx, db, quote, now)
    conv = db.get(Conversation, quote.conversation_id)
    contact = db.get(Contact, conv.contact_id)
    # supersede any earlier issued/sent quotes of this conversation
    others = db.query(Quote).filter(Quote.tenant_id == quote.tenant_id, Quote.conversation_id == conv.id,
                                    Quote.id != quote.id, Quote.status.in_(("APPROVED", "ISSUED", "SENT"))).all()
    for old in others:
        old.status = "SUPERSEDED"
        old.superseded_by = quote.id
        for d in db.query(Draft).filter(Draft.quote_id == old.id,
                                        Draft.status.in_(("PENDING_APPROVAL", "APPROVED"))).all():
            d.status = "CANCELLED"
            d.cancel_reason = "QUOTE_SUPERSEDED"
        for j in db.query(Job).filter(Job.tenant_id == quote.tenant_id, Job.conversation_id == conv.id,
                                      Job.state == "PENDING", Job.kind.in_(tuple(FOLLOWUP_KINDS))).all():
            j.state = "CANCELLED"
            j.last_error = "QUOTE_SUPERSEDED"
        for o in db.query(Outbox).filter(Outbox.quote_id == old.id, Outbox.status == "QUEUED").all():
            o.status = "CANCELLED"
            o.blocked_reason = "QUOTE_SUPERSEDED"
        audit(db, quote.tenant_id, actor_id, "quote.superseded", "quote", old.id, reason="new quote issued",
              before={"status": "SUPERSEDED_BY_NEW"}, after={"superseded_by": quote.id}, trace_id=trace_id)

    issued_at = now
    expires_at = issued_at + timedelta(days=int(quote.validity_days))
    body_dict = {
        "short_no": quote.short_no, "sku": quote.sku, "product_name": quote.product_name,
        "quantity": quote.quantity, "cartons": quote.cartons, "packaging": quote.packaging,
        "destination_country": quote.destination_country, "unit_price_minor": quote.unit_price_minor,
        "discount_bps": quote.discount_bps, "subtotal_minor": quote.subtotal_minor,
        "discount_minor": quote.discount_minor, "total_minor": quote.total_minor, "currency": quote.currency,
        "incoterm": quote.incoterm, "incoterm_place": quote.incoterm_place, "validity_days": quote.validity_days,
    }
    lang = (contact.language or "en") if contact else "en"
    body = render_quote_body(body_dict, language=lang, contact_name=contact.name if contact else None,
                             issued_at=issued_at, expires_at=expires_at)
    quote.issued_at = issued_at
    quote.expires_at = expires_at
    quote.body_text = body
    quote.body_hash = jhash({"text": body})
    quote.status = "ISSUED"
    quote.version = quote.version + 1
    draft = Draft(
        tenant_id=quote.tenant_id, conversation_id=conv.id, purpose="quote_delivery", status="PENDING_APPROVAL",
        content=body, language=lang, quote_id=quote.id, depends_hash=quote.body_hash,
        template_key="quote_delivery_v1", content_hash=jhash({"text": body}),
    )
    db.add(draft)
    db.flush()
    conv.active_quote_id = quote.id
    conv.next_action = "review_quote_draft"
    conv.version = conv.version + 1
    conv.last_activity_at = now
    audit(db, quote.tenant_id, actor_id, "quote.issued", "quote", quote.id,
          before={"status": "APPROVED"},
          after={"status": "ISSUED", "issued_at": iso(issued_at), "expires_at": iso(expires_at),
                 "body_hash": quote.body_hash, "draft_id": draft.id}, trace_id=trace_id)
    return quote, draft
