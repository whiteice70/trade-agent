"""JSON serializers for API responses (external money as decimal strings)."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..domain.quote_policy import evaluate_quote
from ..domain.requirements import compute_missing, compute_score, normalize_fields
from ..models import (
    Approval,
    AuditEvent,
    Confirmation,
    Contact,
    Conversation,
    Decision,
    Draft,
    Feedback,
    FieldEvidence,
    Handoff,
    Job,
    Message,
    Notice,
    Outbox,
    Quote,
    Requirement,
    User,
)
from ..services.common import build_quote_ctx, get_confirmations
from ..utils import iso, money_str


def user_brief(db: Session, user_id: str | None) -> dict | None:
    if not user_id:
        return None
    u = db.get(User, user_id)
    if u is None:
        return None
    return {"id": u.id, "alias": u.alias, "name": u.name}


def contact_brief(c: Contact | None) -> dict | None:
    if c is None:
        return None
    return {
        "id": c.id, "name": c.name, "email": c.email, "language": c.language, "timezone": c.timezone,
        "country": c.country, "do_not_contact": bool(c.do_not_contact),
        "do_not_contact_at": iso(c.do_not_contact_at), "do_not_contact_source": c.do_not_contact_source,
        "external_contact_id": c.external_contact_id, "channel": c.channel,
    }


def quote_dict(q: Quote, now: datetime | None = None) -> dict:
    expired = q.status == "EXPIRED" or bool(
        q.expires_at and now and now >= q.expires_at and q.status in ("ISSUED", "SENT"))
    return {
        "id": q.id, "short_no": q.short_no, "short_no_display": f"Q{q.short_no}", "conversation_id": q.conversation_id,
        "revision": q.revision, "requirements_fingerprint": q.requirements_fingerprint,
        "sku": q.sku, "product_name": q.product_name, "quantity": q.quantity, "cartons": q.cartons,
        "packaging": q.packaging, "destination_country": q.destination_country,
        "unit_price_minor": q.unit_price_minor, "unit_price": money_str(q.unit_price_minor),
        "discount_bps": q.discount_bps, "subtotal_minor": q.subtotal_minor, "subtotal": money_str(q.subtotal_minor),
        "discount_minor": q.discount_minor, "discount": money_str(q.discount_minor),
        "total_minor": q.total_minor, "total": money_str(q.total_minor), "currency": q.currency,
        "incoterm": q.incoterm, "incoterm_place": q.incoterm_place, "validity_days": q.validity_days,
        "policy_version": q.policy_version, "price_book_id": q.price_book_id, "conditions": q.conditions,
        "blockers": q.blockers, "status": q.status, "approved_by": user_brief_ref(q.approved_by),
        "approved_by_id": q.approved_by, "approved_at": iso(q.approved_at), "issued_at": iso(q.issued_at),
        "expires_at": iso(q.expires_at), "expired": expired, "sent_at": iso(q.sent_at),
        "superseded_by": q.superseded_by, "version": q.version, "commercial_hash": q.commercial_hash,
        "body_text": q.body_text, "body_hash": q.body_hash, "requirements_snapshot": q.requirements_snapshot,
        "created_at": iso(q.created_at), "updated_at": iso(q.updated_at),
    }


def user_brief_ref(user_id: str | None) -> str | None:
    return user_id


def draft_dict(d: Draft, outbox: Outbox | None = None) -> dict:
    return {
        "id": d.id, "conversation_id": d.conversation_id, "purpose": d.purpose, "status": d.status,
        "version": d.version, "content": d.content, "language": d.language, "quote_id": d.quote_id,
        "depends_hash": d.depends_hash, "content_hash": d.content_hash, "template_key": d.template_key,
        "approved_by": d.approved_by, "approved_at": iso(d.approved_at), "approved_hash": d.approved_hash,
        "cancel_reason": d.cancel_reason, "created_at": iso(d.created_at), "updated_at": iso(d.updated_at),
        "outbox": outbox_dict(outbox) if outbox is not None else None,
        "can_edit": d.status in ("PENDING_APPROVAL", "APPROVED", "FAILED"),
    }


def outbox_dict(o: Outbox) -> dict:
    return {
        "id": o.id, "conversation_id": o.conversation_id, "draft_id": o.draft_id, "quote_id": o.quote_id,
        "purpose": o.purpose, "idempotency_key": o.idempotency_key, "payload_hash": o.payload_hash,
        "payload": o.payload, "sink_mode": o.sink_mode, "status": o.status, "attempts": o.attempts,
        "delivered_at": iso(o.delivered_at), "receipt_status": o.receipt_status, "unknown_reason": o.unknown_reason,
        "blocked_reason": o.blocked_reason, "base_inbound_seq": o.base_inbound_seq, "dispatched_by": o.dispatched_by,
        "reconcilable": o.status == "UNKNOWN", "created_at": iso(o.created_at), "updated_at": iso(o.updated_at),
        "delivery_status": o.delivery_status, "operation_key": o.operation_key, "accepted_at": iso(o.accepted_at),
        "sent_at": iso(o.sent_at),
    }


def confirmation_dict(c: Confirmation, now: datetime | None = None) -> dict:
    return {
        "id": c.id, "conversation_id": c.conversation_id, "type": c.type, "status": c.status,
        "requested_by": c.requested_by, "decided_by": c.decided_by, "decision_reason": c.decision_reason,
        "content": c.content, "scope": c.scope, "scope_hash": c.scope_hash, "evidence": c.evidence,
        "valid_until": iso(c.valid_until), "revoked_at": iso(c.revoked_at), "expired": bool(c.valid_until and now and now >= c.valid_until),
        "version": c.version, "created_at": iso(c.created_at), "updated_at": iso(c.updated_at),
    }


def handoff_dict(db: Session, h: Handoff, conversation_id: str | None = None) -> dict:
    conv = db.get(Conversation, h.conversation_id)
    contact = db.get(Contact, conv.contact_id) if conv else None
    return {
        "id": h.id, "conversation_id": h.conversation_id, "owner_id": h.owner_id, "owner": user_brief(db, h.owner_id),
        "status": h.status, "priority": h.priority, "reasons": h.reasons, "summary": h.summary,
        "evidence": h.evidence, "pending": h.pending, "suggestions": h.suggestions, "due_at": iso(h.due_at),
        "closed_at": iso(h.closed_at), "close_reason": h.close_reason, "version": h.version,
        "created_at": iso(h.created_at), "updated_at": iso(h.updated_at),
        "contact": contact_brief(contact),
        "conversation": {"id": conv.id, "stage": conv.stage, "control_mode": conv.control_mode,
                         "priority_score": conv.priority_score, "priority_band": conv.priority_band,
                         "next_action": conv.next_action} if conv else None,
    }


def notice_dict(n: Notice) -> dict:
    return {"id": n.id, "conversation_id": n.conversation_id, "owner_id": n.owner_id, "kind": n.kind,
            "body": n.body, "status": n.status, "due_at": iso(n.due_at), "created_at": iso(n.created_at)}


def decision_dict(db: Session, d: Decision) -> dict:
    fbs = db.query(Feedback).filter(Feedback.decision_id == d.id).all()
    return {
        "id": d.id, "conversation_id": d.conversation_id, "job_id": d.job_id, "message_id": d.message_id,
        "snapshot_version": d.snapshot_version, "model_mode": d.model_mode, "model_name": d.model_name,
        "prompt_version": d.prompt_version, "candidates": d.candidates, "validation": d.validation,
        "final_action": d.final_action, "reason_codes": d.reason_codes, "trace_id": d.trace_id,
        "created_at": iso(d.created_at),
        "feedback": [{"id": f.id, "label": f.label, "correction": f.correction, "note": f.note,
                      "actor_id": f.actor_id, "created_at": iso(f.created_at)} for f in fbs],
    }


def job_dict(j: Job) -> dict:
    return {"id": j.id, "kind": j.kind, "state": j.state, "due_at": iso(j.due_at), "lease_until": iso(j.lease_until),
            "attempt": j.attempt, "max_attempts": j.max_attempts, "last_error": j.last_error,
            "next_retry_at": iso(j.next_retry_at), "payload": j.payload, "created_at": iso(j.created_at),
            "updated_at": iso(j.updated_at)}


def conv_summary(db: Session, conv: Conversation, now: datetime | None = None) -> dict:
    contact = db.get(Contact, conv.contact_id)
    rev = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
    owner = user_brief(db, conv.owner_id)
    pending_confirmations = db.query(Confirmation).filter(
        Confirmation.conversation_id == conv.id, Confirmation.status == "PENDING").count()
    pending_drafts = db.query(Draft).filter(Draft.conversation_id == conv.id, Draft.status == "PENDING_APPROVAL").count()
    failed_jobs = db.query(Job).filter(Job.conversation_id == conv.id, Job.state == "FAILED").count()
    open_handoff = db.query(Handoff).filter(Handoff.conversation_id == conv.id, Handoff.status == "OPEN").first()
    last_msg = (db.query(Message).filter(Message.conversation_id == conv.id)
                .order_by(Message.order_no.desc()).first())
    return {
        "id": conv.id, "contact": contact_brief(contact), "channel_account": conv.channel_account,
        "external_thread_id": conv.external_thread_id, "owner": owner, "owner_id": conv.owner_id,
        "stage": conv.stage, "control_mode": conv.control_mode, "version": conv.version,
        "last_inbound_seq": conv.last_inbound_seq, "last_inbound_at": iso(conv.last_inbound_at),
        "last_activity_at": iso(conv.last_activity_at), "next_action": conv.next_action,
        "priority_score": conv.priority_score, "priority_band": conv.priority_band,
        "active_quote_id": conv.active_quote_id, "requirements_revision": rev.revision if rev else 0,
        "missing": rev.missing if rev else compute_missing({}), "conflicts": rev.conflicts if rev else [],
        "has_open_handoff": open_handoff is not None, "handoff_id": open_handoff.id if open_handoff else None,
        "pending_confirmations": pending_confirmations, "pending_drafts": pending_drafts,
        "failed_jobs": failed_jobs, "do_not_contact": bool(contact and contact.do_not_contact),
        "last_message": {"direction": last_msg.direction, "excerpt": (last_msg.body or "")[:90],
                         "created_at": iso(last_msg.created_at)} if last_msg else None,
        "created_at": iso(conv.created_at), "updated_at": iso(conv.updated_at),
    }


def requirement_evidence(db: Session, conversation_id: str) -> list[dict]:
    order_col = text("insert_seq") if (db.bind is not None and db.bind.dialect.name == "postgresql") else text("rowid")
    rows = (db.query(FieldEvidence).filter(FieldEvidence.conversation_id == conversation_id)
            .order_by(order_col).all())
    seq_by_msg = {}
    msg_ids = {r.message_id for r in rows if r.message_id}
    if msg_ids:
        for m in db.query(Message).filter(Message.id.in_(tuple(msg_ids))).all():
            seq_by_msg[m.id] = m.seq
    out = []
    for r in rows:
        out.append({
            "id": r.id, "revision": r.revision, "field": r.field, "raw_value": r.raw_value,
            "normalized_value": r.normalized_value, "message_id": r.message_id,
            "message_ref": f"M{seq_by_msg[r.message_id]}" if r.message_id in seq_by_msg else None,
            "span": r.span, "status": r.status, "op": r.op, "supersedes_id": r.supersedes_id,
            "locked": bool(r.locked), "locked_by": r.locked_by, "confidence": r.confidence, "reason": r.reason,
            "created_at": iso(r.created_at),
        })
    return out


def message_dict(m: Message) -> dict:
    return {
        "id": m.id, "direction": m.direction, "seq": m.seq, "order_no": m.order_no,
        "ref": f"M{m.seq}" if m.direction == "inbound" else None,
        "body": m.body, "language": m.language, "provider_message_id": m.provider_message_id,
        "delivery_status": m.delivery_status, "occurred_at": iso(m.occurred_at), "received_at": iso(m.received_at),
        "created_at": iso(m.created_at), "summary": m.summary, "sender_user_id": m.sender_user_id,
    }


def conv_detail(ctx, db: Session, conv: Conversation) -> dict:
    now = ctx.clock.now(db)
    contact = db.get(Contact, conv.contact_id)
    rev = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
    fields = normalize_fields(rev.fields if rev else None)
    signals = rev.signals if rev and rev.signals else {}
    conflicts = rev.conflicts if rev and rev.conflicts else []
    qctx = build_quote_ctx(db, conv.tenant_id, conv.id, fields, signals, conflicts, now)
    preview = evaluate_quote(qctx, now)
    pb = qctx.get("price_book")
    product = qctx.get("product")
    score = compute_score(fields, signals, conflicts, int((product or {}).get("moq", 100)))

    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.order_no).all()
    quotes = db.query(Quote).filter(Quote.conversation_id == conv.id).order_by(Quote.short_no).all()
    outboxes = db.query(Outbox).filter(Outbox.conversation_id == conv.id).order_by(Outbox.created_at.desc()).all()
    ob_by_draft = {}
    for o in outboxes:
        ob_by_draft.setdefault(o.draft_id, o)
    drafts = db.query(Draft).filter(Draft.conversation_id == conv.id).order_by(Draft.created_at.desc()).all()
    confirmations = db.query(Confirmation).filter(Confirmation.conversation_id == conv.id).order_by(Confirmation.created_at.desc()).all()
    handoffs = db.query(Handoff).filter(Handoff.conversation_id == conv.id).order_by(Handoff.created_at.desc()).all()
    notices = db.query(Notice).filter(Notice.conversation_id == conv.id, Notice.status == "OPEN").order_by(Notice.created_at.desc()).all()
    decisions = db.query(Decision).filter(Decision.conversation_id == conv.id).order_by(Decision.created_at.desc()).limit(12).all()
    jobs = db.query(Job).filter(Job.conversation_id == conv.id).order_by(Job.created_at.desc()).limit(25).all()

    detail = conv_summary(db, conv, now)
    detail.update({
        "contact": contact_brief(contact),
        "timeline": [message_dict(m) for m in msgs],
        "requirement": {
            "revision": rev.revision if rev else 0,
            "fields": fields, "signals": signals, "missing": rev.missing if rev else compute_missing(fields),
            "conflicts": conflicts, "fingerprint": rev.fingerprint if rev else None,
            "intent": rev.intent if rev else None,
        },
        "evidence": requirement_evidence(db, conv.id),
        "quote_preview": {
            **preview,
            "policy": {
                "version": pb["version"] if pb else None, "currency": pb["currency"] if pb else None,
                "incoterm": pb["incoterm"] if pb else None, "incoterm_place": pb["incoterm_place"] if pb else None,
                "validity_days": pb["validity_days"] if pb else None,
                "effective_from": iso(pb["effective_from"]) if pb else None,
                "effective_to": iso(pb["effective_to"]) if pb else None,
                "tiers": qctx.get("tiers", []),
            },
            "product": product,
            "score": score,
            "fields_fingerprint": rev.fingerprint if rev else None,
        },
        "quotes": [quote_dict(q, now) for q in quotes],
        "drafts": [draft_dict(d, ob_by_draft.get(d.id)) for d in drafts],
        "confirmations": [confirmation_dict(c, now) for c in confirmations],
        "handoff": handoff_dict(db, handoffs[0]) if handoffs else None,
        "handoff_history": [{"id": h.id, "status": h.status, "reasons": h.reasons, "priority": h.priority,
                             "created_at": iso(h.created_at), "closed_at": iso(h.closed_at),
                             "close_reason": h.close_reason} for h in handoffs[1:]],
        "notices": [notice_dict(n) for n in notices],
        "outbox": [outbox_dict(o) for o in outboxes[:15]],
        "decisions": [decision_dict(db, d) for d in decisions],
        "jobs": [job_dict(j) for j in jobs],
        "pipeline_preview": {
            "stage": conv.stage, "control_mode": conv.control_mode, "requirements_revision": rev.revision if rev else 0,
            "missing": rev.missing if rev else compute_missing(fields),
            "priority_score": score["total"], "priority_band": score["band"], "next_action": conv.next_action,
            "allow_dispatch": preview["public_price_allowed"] and conv.control_mode in ("AUTO", "HUMAN"),
        },
    })
    return detail


def audit_dict(a: AuditEvent) -> dict:
    return {"id": a.id, "tenant_id": a.tenant_id, "actor_id": a.actor_id, "action": a.action,
            "object_type": a.object_type, "object_id": a.object_id, "reason": a.reason, "before": a.before,
            "after": a.after, "trace_id": a.trace_id, "created_at": iso(a.created_at)}


def approval_dict(a: Approval) -> dict:
    return {"id": a.id, "draft_id": a.draft_id, "actor_id": a.actor_id, "decision": a.decision,
            "content_hash": a.content_hash, "reason": a.reason, "created_at": iso(a.created_at)}
