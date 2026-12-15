"""Human takeover / release / handoff closing."""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..errors import AppError, PreconditionError, StaleVersionError
from ..models import Contact, Conversation, Draft, Handoff, Outbox, Requirement
from ..utils import iso
from .audit import audit
from .common import active_handoff, cancel_conversation_plans
from .jobs import enqueue_job


def _require_reason(reason: str | None) -> str:
    r = (reason or "").strip()
    if not r:
        raise AppError("必须填写操作原因", code="REASON_REQUIRED", status=400, next_action="provide_reason")
    return r


def _cancel_all_pending(db: Session, conv: Conversation, reason: str) -> dict:
    res = cancel_conversation_plans(
        db, conv, reason, kinds={"FOLLOWUP_SCAN", "FOLLOWUP_DRAFT", "SLA_REMINDER"},
        cancel_draft_statuses={"PENDING_APPROVAL", "APPROVED"},
        draft_purposes={"followup_1", "followup_2", "clarification", "knowledge_answer", "quote_delivery"},
    )
    obx = db.query(Outbox).filter(Outbox.tenant_id == conv.tenant_id, Outbox.conversation_id == conv.id,
                                  Outbox.status == "QUEUED").all()
    for o in obx:
        o.status = "CANCELLED"
        o.blocked_reason = reason
    res["outbox_cancelled"] = len(obx)
    return res


def takeover(ctx, db: Session, conv: Conversation, membership, reason: str | None, expected_version: int | None,
             trace_id: str | None = None) -> Conversation:
    now = ctx.clock.now(db)
    r = _require_reason(reason)
    if expected_version is not None and expected_version != conv.version:
        raise StaleVersionError("会话已更新，请刷新后重试。")
    before = {"control_mode": conv.control_mode, "owner_id": conv.owner_id, "next_action": conv.next_action}
    cancelled = _cancel_all_pending(db, conv, "HUMAN_TAKEOVER")
    conv.control_mode = "HUMAN"
    conv.owner_id = membership.user_id
    conv.next_action = "human_in_progress"
    conv.version = conv.version + 1
    conv.last_activity_at = now
    ho = active_handoff(db, conv.tenant_id, conv.id)
    if ho is not None:
        ho.owner_id = membership.user_id
        ho.version = (ho.version or 1) + 1
    audit(db, conv.tenant_id, membership.user_id, "conversation.takeover", "conversation", conv.id, reason=r,
          before=before, after={"control_mode": "HUMAN", "owner_id": membership.user_id, **cancelled},
          trace_id=trace_id)
    db.flush()
    return conv


def release(ctx, db: Session, conv: Conversation, membership, reason: str | None, expected_version: int | None,
            trace_id: str | None = None) -> dict:
    now = ctx.clock.now(db)
    r = _require_reason(reason)
    if expected_version is not None and expected_version != conv.version:
        raise StaleVersionError("会话已更新，请刷新后重试。")
    contact = db.get(Contact, conv.contact_id)
    before = {"control_mode": conv.control_mode, "owner_id": conv.owner_id, "next_action": conv.next_action}
    cancelled = _cancel_all_pending(db, conv, "TAKEOVER_RELEASED")
    reeval_job_id = None
    if contact is not None and contact.do_not_contact:
        # do_not_contact is independent and persists; releasing cannot clear it
        conv.control_mode = "BLOCKED"
        conv.next_action = "blocked_no_contact"
        conv.version = conv.version + 1
        conv.last_activity_at = now
        audit(db, conv.tenant_id, membership.user_id, "conversation.release_blocked", "conversation", conv.id,
              reason=r, before=before,
              after={"control_mode": "BLOCKED", "do_not_contact": True, "note": "do_not_contact persists"},
              trace_id=trace_id)
        db.flush()
        return {"conversation": conv, "control_mode": "BLOCKED", "reevaluate_job_id": None, "cancelled": cancelled}

    conv.control_mode = "AUTO"
    conv.next_action = "reevaluating"
    conv.version = conv.version + 1
    conv.last_activity_at = now
    job, created = enqueue_job(
        db, tenant_id=conv.tenant_id, kind="REEVALUATE",
        dedupe_key=f"reeval:{conv.id}:{conv.version}:{iso(now)}", due_at=now, conversation_id=conv.id,
        payload={"reason": "takeover_released"},
    )
    reeval_job_id = job.id
    audit(db, conv.tenant_id, membership.user_id, "conversation.released", "conversation", conv.id, reason=r,
          before=before, after={"control_mode": "AUTO", "next_action": "reevaluating",
                                "reevaluate_job_id": reeval_job_id, "old_drafts_cancelled": cancelled.get("drafts_cancelled", 0)},
          trace_id=trace_id)
    db.flush()
    return {"conversation": conv, "control_mode": "AUTO", "reevaluate_job_id": reeval_job_id, "cancelled": cancelled}


def close_handoff(ctx, db: Session, ho: Handoff, membership, resolution: str, reason: str | None,
                  trace_id: str | None = None) -> Handoff:
    now = ctx.clock.now(db)
    if resolution not in ("won", "lost", "closed"):
        raise AppError("resolution must be won, lost or closed", code="INVALID_RESOLUTION", status=400)
    if ho.status != "OPEN":
        raise PreconditionError("交接卡已关闭。", code="HANDOFF_ALREADY_CLOSED")
    conv = db.get(Conversation, ho.conversation_id)
    r = _require_reason(reason)
    before = {"stage": conv.stage, "handoff_status": ho.status, "control_mode": conv.control_mode}
    ho.status = "CLOSED"
    ho.closed_at = now
    ho.close_reason = f"{resolution}: {r}"
    ho.version = (ho.version or 1) + 1
    if resolution == "won":
        conv.stage = "WON"
        conv.next_action = "closed_won"
    elif resolution == "lost":
        conv.stage = "LOST"
        conv.next_action = "closed_lost"
    else:
        conv.next_action = "handoff_closed"
    cancelled = _cancel_all_pending(db, conv, f"HANDOFF_CLOSED_{resolution.upper()}")
    conv.version = conv.version + 1
    conv.last_activity_at = now
    audit(db, conv.tenant_id, membership.user_id, "handoff.closed", "handoff", ho.id, reason=f"{resolution}: {r}",
          before=before, after={"handoff_status": "CLOSED", "stage": conv.stage, **cancelled}, trace_id=trace_id)
    db.flush()
    return ho


def assign_handoff(ctx, db: Session, ho: Handoff, owner_id: str | None, actor_id: str, reason: str | None,
                   trace_id: str | None = None) -> Handoff:
    conv = db.get(Conversation, ho.conversation_id)
    before = {"owner_id": ho.owner_id, "conversation_owner_id": conv.owner_id}
    ho.owner_id = owner_id
    if owner_id:
        conv.owner_id = owner_id
    ho.version = (ho.version or 1) + 1
    audit(db, ho.tenant_id, actor_id, "handoff.assigned", "handoff", ho.id, reason=reason,
          before=before, after={"owner_id": owner_id}, trace_id=trace_id)
    db.flush()
    return ho
