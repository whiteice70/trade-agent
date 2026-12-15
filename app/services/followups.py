"""Post-quote follow-up planning: +24h / +72h drafts relative to successful receipt, local windows."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from ..models import Contact, Conversation, Draft, Job, Outbox, Quote
from ..utils import iso, jhash, parse_iso
from .audit import audit
from .common import add_notice, next_order_no  # noqa: F401
from .jobs import enqueue_job, mark_job_done

FOLLOWUP_OFFSETS = {1: timedelta(hours=24), 2: timedelta(hours=72)}


def allowed_send_time(now_utc: datetime, tz_name: str | None) -> tuple[bool, datetime | None]:
    """Return (allowed, next_allowed_utc). Local Mon-Fri 09:00-17:00 only."""
    if not tz_name:
        return False, None
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return False, None
    local = now_utc.replace(tzinfo=timezone.utc).astimezone(tz)
    if local.weekday() < 5 and 9 <= local.hour < 17:
        return True, None
    if local.weekday() < 5 and local.hour < 9:
        nxt = local.replace(hour=9, minute=0, second=0, microsecond=0)
    else:
        nxt = (local + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        while nxt.weekday() >= 5:
            nxt = nxt + timedelta(days=1)
    return False, nxt.astimezone(timezone.utc).replace(tzinfo=None)


def schedule_after_delivery(db: Session, quote: Quote, delivered_at: datetime, ctx) -> None:
    """Create the two candidate follow-up scans relative to the same successful receipt time."""
    if quote.status != "SENT" or not quote.expires_at:
        return
    for step, offset in FOLLOWUP_OFFSETS.items():
        due = delivered_at + offset
        enqueue_job(
            db, tenant_id=quote.tenant_id, kind="FOLLOWUP_SCAN", dedupe_key=f"followup:{quote.id}:{step}",
            due_at=due, conversation_id=quote.conversation_id,
            payload={"quote_id": quote.id, "step": step, "delivered_at": iso(delivered_at)},
        )


def ensure_second_followup_job(db: Session, quote: Quote, outbox_step1: Outbox, delivered_at: datetime) -> None:
    """If follow-up #1 was delivered late (after the +72h scan already ran), re-arm scan #2 at max(T0+72h, T1+24h)."""
    if quote.status != "SENT":
        return
    existing_draft2 = (
        db.query(Draft)
        .filter(Draft.quote_id == quote.id, Draft.purpose == "followup_2",
                Draft.status.in_(("PENDING_APPROVAL", "APPROVED", "QUEUED", "SENT", "UNKNOWN")))
        .first()
    )
    if existing_draft2 is not None:
        return
    job2 = db.query(Job).filter(Job.dedupe_key == f"followup:{quote.id}:2").first()
    t0 = delivered_at - timedelta(hours=24)
    due = max(t0 + FOLLOWUP_OFFSETS[2], delivered_at + timedelta(hours=24))
    if job2 is None:
        enqueue_job(db, tenant_id=quote.tenant_id, kind="FOLLOWUP_SCAN", dedupe_key=f"followup:{quote.id}:2",
                    due_at=due, conversation_id=quote.conversation_id,
                    payload={"quote_id": quote.id, "step": 2, "delivered_at": iso(t0), "step1_delivered_at": iso(delivered_at)})
    elif job2.state == "DONE" and (job2.payload or {}).get("step") == 2:
        # previous scan found #1 not delivered; first follow-up is now delivered -> re-arm
        job2.state = "PENDING"
        job2.attempt = 0
        job2.owner_token = None
        job2.lease_until = None
        job2.due_at = due
        job2.last_error = "re-armed after follow-up #1 delivery"


def _followup_text(step: int, quote: Quote, language: str, contact_name: str | None) -> str:
    name = contact_name or "Customer"
    q = f"Q{quote.short_no}"
    if language == "zh":
        if step == 1:
            return (f"尊敬的 {name}：\n\n此前我们已发送报价单 {q}（{quote.quantity} 只 {quote.sku}）。想确认您是否已收到，"
                    f"以及规格是否符合您的需求？\n\n如有任何问题，欢迎随时告知。\n\n顺祝商祺\nTradeDesk Demo Export Sales")
        return (f"尊敬的 {name}：\n\n再次跟进报价单 {q}。您是否需要调整采购数量或包装方式？"
                f"如需我们更新方案，请告知。\n\n顺祝商祺\nTradeDesk Demo Export Sales")
    if step == 1:
        return (f"Dear {name},\n\nI wanted to follow up on Quotation {q} for {quote.quantity} pcs of {quote.sku}. "
                f"Have you received it, and are the specifications suitable for your needs?\n\n"
                f"Please let me know if you have any questions.\n\nBest regards,\nTradeDesk Demo Export Sales")
    return (f"Dear {name},\n\nI am following up again on Quotation {q}. Would you like to adjust the quantity or "
            f"packaging for this order? Just let us know and we will be glad to update the offer.\n\n"
            f"Best regards,\nTradeDesk Demo Export Sales")


def _reschedule(db: Session, job_row: Job | None, due: datetime, reason: str) -> None:
    if job_row is None:
        return
    job_row.state = "PENDING"
    job_row.attempt = 0
    job_row.owner_token = None
    job_row.lease_until = None
    job_row.due_at = due
    job_row.last_error = reason


def process_followup_job(ctx, job: dict, trace_id: str | None = None) -> dict:
    payload = job.get("payload") or {}
    quote_id = payload.get("quote_id")
    step = int(payload.get("step", 1))
    with ctx.db.tx() as db:
        j = db.get(Job, job["id"])
        quote = db.get(Quote, quote_id) if quote_id else None
        now = ctx.clock.now(db)
        if quote is None:
            if j is not None:
                mark_job_done(db, j)
            return {"result": "quote_missing"}
        conv = db.get(Conversation, quote.conversation_id)
        contact = db.get(Contact, conv.contact_id)
        lang = (contact.language or "en") if contact else "en"
        name = contact.name if contact else None

        # ---- guards: quote no longer valid for follow-up
        def stop(reason: str, result: str) -> dict:
            if j is not None:
                mark_job_done(db, j)
            audit(db, quote.tenant_id, "system", "followup.stopped", "quote", quote.id, reason=reason,
                  after={"step": step, "result": result}, trace_id=trace_id)
            return {"result": result, "reason": reason}

        if quote.status != "SENT":
            return stop(f"QUOTE_STATUS_{quote.status}", "cancelled")
        if contact.do_not_contact:
            return stop("CONTACT_BLOCKED", "cancelled")
        if conv.control_mode == "BLOCKED":
            return stop("CONTROL_BLOCKED", "cancelled")
        if conv.stage in ("WON", "LOST"):
            return stop(f"STAGE_{conv.stage}", "cancelled")
        if quote.expires_at and now >= quote.expires_at:
            quote.status = "EXPIRED"
            # cancel sibling follow-up jobs and pending follow-up drafts
            jobs = db.query(Job).filter(Job.tenant_id == quote.tenant_id, Job.conversation_id == conv.id,
                                        Job.state == "PENDING", Job.kind.in_(("FOLLOWUP_SCAN", "DELIVER"))).all()
            for jj in jobs:
                jj.state = "CANCELLED"
                jj.last_error = "QUOTE_EXPIRED"
            drafts = db.query(Draft).filter(Draft.quote_id == quote.id,
                                            Draft.status.in_(("PENDING_APPROVAL", "APPROVED"))).all()
            for d in drafts:
                d.status = "CANCELLED"
                d.cancel_reason = "QUOTE_EXPIRED"
            add_notice(db, quote.tenant_id, conv.id, conv.owner_id, "requote",
                       f"报价 Q{quote.short_no} 已过期（有效期至 {iso(quote.expires_at)}），旧跟进提醒已取消；如需继续请重新核价。",
                       f"quote_expired:{quote.id}", now)
            audit(db, quote.tenant_id, "system", "quote.expired", "quote", quote.id, reason="validity boundary reached",
                  before={"status": "SENT"}, after={"status": "EXPIRED"}, trace_id=trace_id)
            return stop("QUOTE_EXPIRED", "expired")

        # ---- already has a draft for this step (idempotent repeated scans)
        existing = db.query(Draft).filter(Draft.quote_id == quote.id, Draft.purpose == f"followup_{step}",
                                          Draft.status.in_(("PENDING_APPROVAL", "APPROVED", "QUEUED", "SENT", "UNKNOWN"))).first()
        if existing is not None:
            return stop("DRAFT_ALREADY_EXISTS", "duplicate_scan")

        # ---- step 2 requires step 1 delivered and >= 24h ago
        t1 = None
        if step == 2:
            d1 = db.query(Draft).filter(Draft.quote_id == quote.id, Draft.purpose == "followup_1",
                                        Draft.status.in_(("PENDING_APPROVAL", "APPROVED", "QUEUED", "UNKNOWN"))).first()
            if d1 is not None:
                add_notice(db, quote.tenant_id, conv.id, conv.owner_id, "followup_pending",
                           f"报价 Q{quote.short_no} 的第一次跟进仍未完成投递，系统不生成第二次催单，仅提醒负责人处理。",
                           f"followup_pending:{quote.id}:{step}", now)
                return stop("FIRST_FOLLOWUP_NOT_DELIVERED", "reminded_owner")
            o1 = db.query(Outbox).filter(Outbox.draft_id == (d1.id if d1 else ""), Outbox.status == "SENT").first()
            d1_sent = db.query(Draft).filter(Draft.quote_id == quote.id, Draft.purpose == "followup_1",
                                             Draft.status == "SENT").first()
            if d1_sent is None:
                return stop("FIRST_FOLLOWUP_NOT_SENT", "skipped")
            o1 = (db.query(Outbox).filter(Outbox.draft_id == d1_sent.id, Outbox.status == "SENT")
                  .order_by(Outbox.delivered_at.desc()).first())
            t1 = o1.delivered_at if o1 and o1.delivered_at else d1_sent.approved_at
            if t1 is None or (now - t1) < timedelta(hours=24):
                due = (t1 or now) + timedelta(hours=24)
                _reschedule(db, j, due, "waiting 24h after first follow-up delivery")
                return {"result": "rescheduled_gap", "due_at": iso(due)}

        # ---- human mode: internal reminder only
        if conv.control_mode == "HUMAN":
            add_notice(db, quote.tenant_id, conv.id, conv.owner_id, "manual_reminder",
                       f"报价 Q{quote.short_no} 已到第 {step} 次跟进时间，当前为人工接管模式：仅提醒，不自动创建可发送草稿。",
                       f"followup_human:{quote.id}:{step}", now)
            return stop("HUMAN_MODE", "reminded_owner")

        # ---- confirmed timezone required; otherwise internal reminder only
        tz = contact.timezone
        if not tz:
            add_notice(db, quote.tenant_id, conv.id, conv.owner_id, "followup_no_timezone",
                       f"报价 Q{quote.short_no} 第 {step} 次跟进到期，但客户时区未确认：仅内部提醒，不自动创建跟进，请人工联系客户确认时区。",
                       f"followup_tz:{quote.id}:{step}", now)
            return stop("TIMEZONE_UNKNOWN", "reminded_owner")

        # ---- local weekday 09:00-17:00 window; move to next window if outside
        ok, nxt = allowed_send_time(now, tz)
        if not ok:
            if nxt is None:
                add_notice(db, quote.tenant_id, conv.id, conv.owner_id, "followup_no_timezone",
                           f"客户时区 {tz} 无效，无法校验发送窗口：仅内部提醒。", f"followup_tz_bad:{quote.id}:{step}", now)
                return stop("TIMEZONE_INVALID", "reminded_owner")
            _reschedule(db, j, nxt, "outside local send window")
            return {"result": "rescheduled_window", "due_at": iso(nxt), "timezone": tz}

        # ---- create pending-approval draft referencing the quote
        text = _followup_text(step, quote, lang, name)
        draft = Draft(
            tenant_id=quote.tenant_id, conversation_id=conv.id, purpose=f"followup_{step}",
            status="PENDING_APPROVAL", content=text, language=lang, quote_id=quote.id,
            depends_hash=quote.body_hash, template_key=f"followup_v{step}",
            content_hash=jhash({"text": text, "quote_id": quote.id, "step": step}),
        )
        db.add(draft)
        db.flush()
        audit(db, quote.tenant_id, "system", "followup.draft_created", "draft", draft.id,
              after={"quote_id": quote.id, "step": step, "status": draft.status, "timezone": tz},
              trace_id=trace_id)
        if j is not None:
            mark_job_done(db, j)
        return {"result": "draft_created", "draft_id": draft.id, "step": step}
