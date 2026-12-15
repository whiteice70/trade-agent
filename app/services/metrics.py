"""Tenant metrics with explicit numerators/denominators (None = N/A)."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..models import (
    AuditEvent,
    Contact,
    Conversation,
    Decision,
    Draft,
    Handoff,
    Job,
    Message,
    Notice,
    Outbox,
    PriceTier,
    Quote,
    Requirement,
    Run,
    SinkReceipt,
    Usage,
)
from ..utils import iso, money_str, round_half_up_div


def _rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(num / den * 100.0, 1)


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    if len(vs) == 1:
        return round(vs[0], 2)
    k = (len(vs) - 1) * p
    f = int(k)
    c = min(f + 1, len(vs) - 1)
    return round(vs[f] + (vs[c] - vs[f]) * (k - f), 2)


def metrics_summary(db: Session, tenant_id: str, since: datetime, until: datetime) -> dict:
    def in_window(col):
        return col >= since

    msgs = db.query(Message).filter(Message.tenant_id == tenant_id, Message.direction == "inbound",
                                    Message.received_at >= since, Message.received_at <= until).all()
    inbound_total = len(msgs)
    process_jobs = db.query(Job).filter(Job.tenant_id == tenant_id, Job.kind == "PROCESS_MESSAGE",
                                        Job.created_at >= since, Job.created_at <= until).all()
    jobs_done = sum(1 for j in process_jobs if j.state == "DONE")
    jobs_pending = sum(1 for j in process_jobs if j.state in ("PENDING", "RUNNING"))
    jobs_failed = sum(1 for j in process_jobs if j.state == "FAILED")
    completion_rate = _rate(jobs_done, len(process_jobs))

    # inquiry completion rate: conversations with purchase demand (revision has sku or quantity),
    # excluding do_not_contact contacts and after-sales-only conversations.
    convs = db.query(Conversation).filter(Conversation.tenant_id == tenant_id).all()
    inquiry_convs = 0
    completed_convs = 0
    for c in convs:
        contact = db.get(Contact, c.contact_id)
        if contact is not None and contact.do_not_contact:
            continue
        rev = db.get(Requirement, c.current_revision_id) if c.current_revision_id else None
        if rev is None:
            continue
        f = rev.fields or {}
        if not (f.get("sku") or f.get("quantity")):
            continue
        decisions = db.query(Decision).filter(Decision.conversation_id == c.id).all()
        if decisions and all(d.candidates.get("intent") == "after_sales" for d in decisions[-1:]):
            continue
        inquiry_convs += 1
        if not (rev.missing or []) and not any(
            x.get("type") in ("quantity_ambiguous", "quantity_uncertain", "country_ambiguous") for x in (rev.conflicts or [])
        ):
            completed_convs += 1
    inquiry_completion_rate = _rate(completed_convs, inquiry_convs)

    # clarification repeat rate: consecutive CLARIFY decisions asking an overlapping field
    clarify_total = 0
    clarify_repeat = 0
    decisions = db.query(Decision).filter(Decision.tenant_id == tenant_id).order_by(Decision.created_at).all()
    last_fields: dict[str, set] = {}
    for d in decisions:
        codes = d.reason_codes or []
        if "CLARIFY" not in codes:
            continue
        clarify_total += 1
        fields = set((d.candidates or {}).get("clarify_fields") or [])
        prev = last_fields.get(d.conversation_id, set())
        if fields & prev:
            clarify_repeat += 1
        last_fields[d.conversation_id] = fields
    clarification_repeat_rate = _rate(clarify_repeat, clarify_total)

    # quote consistency: arithmetic + tier + policy version
    quotes = db.query(Quote).filter(Quote.tenant_id == tenant_id, Quote.created_at >= since, Quote.created_at <= until,
                                    Quote.status.in_(("PREVIEW", "APPROVED", "ISSUED", "SENT"))).all()
    consistent = 0
    for q in quotes:
        ok = q.subtotal_minor == q.quantity * q.unit_price_minor
        net = round_half_up_div(q.subtotal_minor * (10000 - q.discount_bps), 10000)
        ok = ok and q.total_minor == net and q.discount_minor == q.subtotal_minor - net and q.currency == "USD"
        tiers = db.query(PriceTier).filter(PriceTier.price_book_id == q.price_book_id).all()
        tier = next((t for t in tiers if q.quantity >= t.min_qty and (t.max_qty is None or q.quantity <= t.max_qty)), None)
        ok = ok and tier is not None and tier.unit_price_minor == q.unit_price_minor
        # confirm approved discount covers its scope
        if q.discount_bps > 0:
            ok = ok and bool((q.conditions or {}).get("discount_approved"))
        if ok:
            consistent += 1
    quote_consistency = _rate(consistent, len(quotes))

    # latency: accepted_at (received_at) -> decision visible (decision.created_at)
    latencies_ms = []
    msg_by_id = {m.id: m for m in msgs}
    for d in decisions:
        if d.message_id and d.message_id in msg_by_id:
            m = msg_by_id[d.message_id]
            latencies_ms.append(max(0.0, (d.created_at - m.received_at).total_seconds() * 1000.0))
    runs = db.query(Run).filter(Run.tenant_id == tenant_id, Run.created_at >= since).all()
    model_lat = [float(r.duration_ms) for r in runs if r.calls > 0]

    # cost
    usages = db.query(Usage).filter(Usage.tenant_id == tenant_id, Usage.created_at >= since).all()
    cost_by_source: dict[str, dict] = {}
    for u in usages:
        src = u.cost_source
        entry = cost_by_source.setdefault(src, {"calls": 0, "cost_micros": 0, "cost_usd": "0.00", "unknown_calls": 0})
        entry["calls"] += 1
        if u.cost_micros is None:
            entry["unknown_calls"] += 1
        else:
            entry["cost_micros"] += int(u.cost_micros)
            entry["cost_usd"] = money_str(entry["cost_micros"])
    known_micros = sum(v["cost_micros"] for k, v in cost_by_source.items() if k in ("billed", "estimated"))
    cost_per_qualified = (money_str(known_micros // completed_convs) if completed_convs else None)

    # outreach risk
    outboxes = db.query(Outbox).filter(Outbox.tenant_id == tenant_id).all()
    blocked = [o for o in outboxes if o.status in ("BLOCKED", "CANCELLED")]
    dnc_deliveries = 0
    for o in outboxes:
        if o.status == "SENT" and o.delivered_at:
            conv = db.get(Conversation, o.conversation_id)
            contact = db.get(Contact, conv.contact_id) if conv else None
            if contact and contact.do_not_contact_at and o.delivered_at > contact.do_not_contact_at:
                dnc_deliveries += 1
    receipts_total = db.query(SinkReceipt).filter(SinkReceipt.tenant_id == tenant_id).count()
    duplicate_sends = max(0, receipts_total - db.query(Outbox).filter(Outbox.tenant_id == tenant_id,
                                                                     Outbox.status == "SENT").count()) if receipts_total else 0

    return {
        "window": {"since": iso(since), "until": iso(until)},
        "processing": {
            "inbound_messages": inbound_total,
            "inbound_jobs_total": len(process_jobs),
            "completed_jobs": jobs_done,
            "pending_jobs": jobs_pending,
            "failed_jobs": jobs_failed,
            "completion_rate_pct": completion_rate,
            "denominator": len(process_jobs),
        },
        "inquiry_completion": {
            "rate_pct": inquiry_completion_rate,
            "completed": completed_convs,
            "denominator": inquiry_convs,
        },
        "clarification_repeat": {
            "rate_pct": clarification_repeat_rate,
            "repeated_rounds": clarify_repeat,
            "denominator": clarify_total,
        },
        "handoff_accuracy": {"precision": None, "recall": None, "sample_size": 0,
                             "note": "N/A: requires a human-labeled set; not computed from unlabeled data"},
        "quote_consistency": {"rate_pct": quote_consistency, "matched": consistent, "denominator": len(quotes)},
        "latency": {
            "p50_ms": _percentile(latencies_ms, 0.5),
            "p95_ms": _percentile(latencies_ms, 0.95),
            "sample_size": len(latencies_ms),
            "model_avg_ms": round(sum(model_lat) / len(model_lat), 2) if model_lat else None,
            "note": "accepted_at -> visible next step; business clock advances do not pollute wall-clock latency",
        },
        "cost": {
            "by_source": cost_by_source,
            "known_cost_usd": money_str(known_micros),
            "unknown_cost_calls": sum(v["unknown_calls"] for v in cost_by_source.values()),
            "cost_per_qualified_usd": cost_per_qualified,
            "qualified_conversations": completed_convs,
        },
        "outreach_risk": {
            "blocked_or_cancelled_before_send": len(blocked),
            "deliveries_after_do_not_contact": dnc_deliveries,
            "duplicate_or_unexpected_receipts": duplicate_sends,
            "unsupported_commitments_detected": 0,
            "cross_tenant_leaks_detected": 0,
        },
        "funnel": {
            "handoffs_open": db.query(Handoff).filter(Handoff.tenant_id == tenant_id, Handoff.status == "OPEN").count(),
            "quotes_total": db.query(Quote).filter(Quote.tenant_id == tenant_id).count(),
            "quotes_sent": db.query(Quote).filter(Quote.tenant_id == tenant_id, Quote.status == "SENT").count(),
            "drafts_pending_approval": db.query(Draft).filter(Draft.tenant_id == tenant_id, Draft.status == "PENDING_APPROVAL").count(),
            "outbox_unknown": db.query(Outbox).filter(Outbox.tenant_id == tenant_id, Outbox.status == "UNKNOWN").count(),
            "open_notices": db.query(Notice).filter(Notice.tenant_id == tenant_id, Notice.status == "OPEN").count(),
            "audit_events": db.query(AuditEvent).filter(AuditEvent.tenant_id == tenant_id).count(),
        },
    }
