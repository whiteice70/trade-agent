"""Shared service helpers: evidence lookup, quote context, plan cancellation, notices."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..domain.requirements import normalize_fields
from ..models import (
    Confirmation,
    Conversation,
    Draft,
    FieldEvidence,
    Handoff,
    Job,
    Notice,
    Outbox,
    PriceBook,
    PriceTier,
    Product,
    Quote,
)
from ..utils import iso

FOLLOWUP_KINDS = {"FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"}
PLAN_KINDS = {"FOLLOWUP_SCAN", "FOLLOWUP_DRAFT", "SLA_REMINDER"}
ACTIVE_QUOTE_STATUSES = {"PREVIEW", "APPROVED", "ISSUED", "SENT"}
CANCELLABLE_DRAFT_STATUSES = {"PENDING_APPROVAL", "APPROVED"}
QUOTE_AFFECTING_FIELDS = [
    "sku", "capacity_ml", "color", "quantity", "quantity_candidates", "packaging", "destination_country",
    "requested_incoterm", "requested_incoterm_place", "requested_date_text", "discount_requested_bps", "cartons",
]


def next_order_no(db: Session, conversation_id: str) -> int:
    row = db.execute(
        text("SELECT COALESCE(MAX(order_no), 0) FROM messages WHERE conversation_id = :c"),
        {"c": conversation_id},
    ).scalar()
    return int(row or 0) + 1


def load_active_evidence(db: Session, conversation_id: str) -> tuple[dict, dict]:
    """Return (active_by_field, last_evidence_by_field) using insertion order (sqlite rowid)."""
    # insertion order: SQLite uses rowid; PostgreSQL uses the BIGSERIAL column added by migration 0002
    order_col = text("insert_seq") if (db.bind is not None and db.bind.dialect.name == "postgresql") else text("rowid")
    rows = (
        db.query(FieldEvidence)
        .filter(FieldEvidence.conversation_id == conversation_id)
        .order_by(order_col)
        .all()
    )
    from ..models import Message

    msg_ids = {r.message_id for r in rows if r.message_id}
    occurred = {}
    if msg_ids:
        for m in db.query(Message).filter(Message.id.in_(tuple(msg_ids))).all():
            occurred[m.id] = iso(m.occurred_at)
    active: dict[str, dict] = {}
    for r in rows:
        active[r.field] = {
            "id": r.id,
            "locked": bool(r.locked),
            "locked_by": r.locked_by,
            "status": r.status,
            "normalized_value": r.normalized_value,
            "message_id": r.message_id,
            "span": r.span,
            "raw_value": r.raw_value,
            "occurred_at": occurred.get(r.message_id),
        }
    return active, {r.field: r for r in rows}


def get_product(db: Session, tenant_id: str, sku: str | None) -> dict | None:
    if not sku:
        return None
    p = db.query(Product).filter(Product.tenant_id == tenant_id, Product.sku == sku).first()
    if p is None:
        return None
    return {
        "id": p.id,
        "sku": p.sku,
        "name": p.name,
        "description": p.description,
        "spec": p.spec or {},
        "packaging": p.packaging or {},
        "moq": p.moq,
        "unit": p.unit,
        "currency": p.currency,
    }


def get_price_book_and_tiers(db: Session, tenant_id: str, sku: str | None, now: datetime) -> tuple[dict | None, list[dict]]:
    if not sku:
        return None, []
    books = (
        db.query(PriceBook)
        .filter(PriceBook.tenant_id == tenant_id, PriceBook.sku == sku)
        .order_by(PriceBook.created_at.desc())
        .all()
    )
    if not books:
        return None, []
    chosen = None
    for b in books:
        if b.status != "ACTIVE":
            continue
        if b.effective_from is not None and now < b.effective_from:
            continue
        if b.effective_to is not None and now >= b.effective_to:
            continue
        chosen = b
        break
    if chosen is None:
        # newest active book (even if out of effective window) so the engine can flag expiry
        active_books = [b for b in books if b.status == "ACTIVE"]
        chosen = active_books[0] if active_books else books[0]
    tiers = (
        db.query(PriceTier)
        .filter(PriceTier.price_book_id == chosen.id)
        .order_by(PriceTier.min_qty)
        .all()
    )
    pb = {
        "id": chosen.id,
        "version": chosen.version,
        "sku": chosen.sku,
        "currency": chosen.currency,
        "incoterm": chosen.incoterm,
        "incoterm_place": chosen.incoterm_place,
        "validity_days": chosen.validity_days,
        "effective_from": chosen.effective_from,
        "effective_to": chosen.effective_to,
        "status": chosen.status,
    }
    return pb, [{"min_qty": t.min_qty, "max_qty": t.max_qty, "unit_price_minor": t.unit_price_minor} for t in tiers]


def get_confirmations(db: Session, tenant_id: str, conversation_id: str) -> list[dict]:
    rows = (
        db.query(Confirmation)
        .filter(Confirmation.tenant_id == tenant_id, Confirmation.conversation_id == conversation_id)
        .order_by(Confirmation.created_at)
        .all()
    )
    return [
        {
            "id": c.id,
            "type": c.type,
            "status": c.status,
            "scope": c.scope,
            "scope_hash": c.scope_hash,
            "content": c.content,
            "evidence": c.evidence,
            "valid_until": c.valid_until,
            "revoked_at": c.revoked_at,
            "requested_by": c.requested_by,
            "decided_by": c.decided_by,
        }
        for c in rows
    ]


def build_quote_ctx(db: Session, tenant_id: str, conversation_id: str, fields: dict, signals: dict,
                    conflicts: list[dict], now: datetime) -> dict:
    f = normalize_fields(fields)
    product = get_product(db, tenant_id, f.get("sku"))
    pb, tiers = get_price_book_and_tiers(db, tenant_id, f.get("sku"), now)
    return {
        "fields": f,
        "signals": signals or {},
        "conflicts": conflicts or [],
        "product": product,
        "price_book": pb,
        "tiers": tiers,
        "confirmations": get_confirmations(db, tenant_id, conversation_id),
    }


def cancel_conversation_plans(db: Session, conv: Conversation, reason: str, *, kinds: set[str] | None = None,
                              cancel_draft_statuses: set[str] | None = None,
                              draft_purposes: set[str] | None = None) -> dict:
    """Cancel pending jobs/drafts for a conversation. Does not touch SENT history or queued outbox."""
    kinds = kinds or FOLLOWUP_KINDS
    jobs = (
        db.query(Job)
        .filter(Job.tenant_id == conv.tenant_id, Job.conversation_id == conv.id, Job.state == "PENDING",
                Job.kind.in_(tuple(kinds)))
        .all()
    )
    for j in jobs:
        j.state = "CANCELLED"
        j.last_error = reason
        j.owner_token = None
    statuses = cancel_draft_statuses or CANCELLABLE_DRAFT_STATUSES
    dq = db.query(Draft).filter(
        Draft.tenant_id == conv.tenant_id, Draft.conversation_id == conv.id, Draft.status.in_(tuple(statuses))
    )
    if draft_purposes is not None:
        dq = dq.filter(Draft.purpose.in_(tuple(draft_purposes)))
    drafts = dq.all()
    for d in drafts:
        d.status = "CANCELLED"
        d.cancel_reason = reason
    return {"jobs_cancelled": len(jobs), "drafts_cancelled": len(drafts)}


def add_notice(db: Session, tenant_id: str, conversation_id: str | None, owner_id: str | None, kind: str,
               body: str, dedupe_key: str, due_at: datetime | None = None) -> Notice | None:
    existing = db.query(Notice).filter(Notice.dedupe_key == dedupe_key).first()
    if existing is not None:
        return None
    n = Notice(tenant_id=tenant_id, conversation_id=conversation_id, owner_id=owner_id, kind=kind,
               body=body, dedupe_key=dedupe_key, due_at=due_at)
    db.add(n)
    return n


def supersede_quotes_for_conversation(db: Session, conv: Conversation, reason: str, trace_id: str | None = None) -> list[Quote]:
    """Mark active quotes superseded and cancel their pending drafts/follow-ups."""
    quotes = (
        db.query(Quote)
        .filter(Quote.tenant_id == conv.tenant_id, Quote.conversation_id == conv.id,
                Quote.status.in_(tuple(ACTIVE_QUOTE_STATUSES)))
        .all()
    )
    for q in quotes:
        q.status = "SUPERSEDED"
        dq = db.query(Draft).filter(
            Draft.tenant_id == conv.tenant_id, Draft.quote_id == q.id,
            Draft.status.in_(tuple(CANCELLABLE_DRAFT_STATUSES)),
        ).all()
        for d in dq:
            d.status = "CANCELLED"
            d.cancel_reason = reason
        jobs = (
            db.query(Job)
            .filter(Job.tenant_id == conv.tenant_id, Job.conversation_id == conv.id,
                    Job.state == "PENDING", Job.kind.in_(tuple(FOLLOWUP_KINDS)))
            .all()
        )
        for j in jobs:
            j.state = "CANCELLED"
            j.last_error = reason
        # queued follow-up deliveries for the old quote can no longer be sent
        oq = db.query(Outbox).filter(
            Outbox.tenant_id == conv.tenant_id, Outbox.quote_id == q.id,
            Outbox.status == "QUEUED", Outbox.purpose.in_(("quote_delivery", "followup_1", "followup_2")),
        ).all()
        for o in oq:
            o.status = "CANCELLED"
            o.blocked_reason = reason
    return quotes


def active_handoff(db: Session, tenant_id: str, conversation_id: str) -> Handoff | None:
    return (
        db.query(Handoff)
        .filter(Handoff.tenant_id == tenant_id, Handoff.conversation_id == conversation_id, Handoff.status == "OPEN")
        .order_by(Handoff.created_at.desc())
        .first()
    )
