"""Inbound message ingestion (tx1): dedupe, persist, bump version, cancel stale plans."""
from __future__ import annotations

import time
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ..adapters.clock import clock_info
from ..agent.rules import STOP_RE, detect_language
from ..errors import AppError, ConflictError, NotFoundError
from ..models import ChannelAccount, Contact, Conversation, Draft, Job, Message, Outbox
from ..utils import iso, jhash, new_id, parse_iso
from .audit import audit
from .common import cancel_conversation_plans, next_order_no
from .jobs import enqueue_job


def _get_contact(db: Session, tenant_id: str, external_contact_id: str, data: dict) -> Contact:
    c = (
        db.query(Contact)
        .filter(Contact.tenant_id == tenant_id, Contact.channel == "simulated_mail",
                Contact.external_contact_id == external_contact_id)
        .first()
    )
    if c is None:
        c = Contact(
            tenant_id=tenant_id,
            channel="simulated_mail",
            external_contact_id=external_contact_id,
            name=data.get("contact_name") or external_contact_id,
            email=data.get("contact_email") or f"{external_contact_id}@contacts.example",
            language="en",
            timezone=data.get("timezone"),  # only set when explicitly provided/confirmed
        )
        db.add(c)
        db.flush()
    else:
        if data.get("contact_name") and c.name == c.external_contact_id:
            c.name = data["contact_name"]
        if data.get("contact_email") and (not c.email or c.email.endswith("@contacts.example")):
            c.email = data["contact_email"]
        if data.get("timezone") and not c.timezone:
            c.timezone = data["timezone"]
    return c


def receive_inbound(ctx, data: dict, *, actor_id: str | None = None, trace_id: str | None = None) -> dict:
    """Accept one simulated inbound message. Commits tx1 before returning."""
    channel_account = data.get("channel_account")
    external_thread_id = data.get("external_thread_id")
    external_message_id = data.get("external_message_id")
    external_contact_id = data.get("external_contact_id")
    body = data.get("body")
    if not all([channel_account, external_thread_id, external_message_id, external_contact_id, body]):
        raise AppError("channel_account, external_thread_id, external_message_id, external_contact_id and body are required",
                       code="INVALID_INBOUND", status=400, next_action="fix_request")

    with ctx.db.tx() as db:
        # SQLite only: acquire the write lock up-front so concurrent identical inbounds serialize cleanly
        if db.bind is not None and db.bind.dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        acct = db.query(ChannelAccount).filter(ChannelAccount.account_key == channel_account).first()
        if acct is None or not acct.active:
            raise NotFoundError("渠道账号未绑定", code="CHANNEL_ACCOUNT_NOT_FOUND")
        tenant_id = acct.tenant_id
        now = ctx.clock.now(db)
        body_hash = jhash({"body": body})

        existing = (
            db.query(Message)
            .filter(Message.tenant_id == tenant_id, Message.channel_account == channel_account,
                    Message.provider_message_id == external_message_id)
            .first()
        )
        if existing is not None:
            if existing.body_hash == body_hash:
                job = db.query(Job).filter(Job.dedupe_key == f"process:{existing.id}").first()
                return {
                    "message_id": existing.id,
                    "job_id": job.id if job else None,
                    "conversation_id": existing.conversation_id,
                    "seq": existing.seq,
                    "duplicate": True,
                    "trace_id": trace_id,
                }
            audit(db, tenant_id, actor_id or "system", "inbound.id_conflict", "message", existing.id,
                  reason="same external message id with different content",
                  after={"external_message_id": external_message_id}, trace_id=trace_id)
            raise ConflictError(
                "相同外部消息 ID 但内容不同，已拒绝覆盖原消息",
                code="INBOUND_ID_CONFLICT", next_action="verify_channel_message",
            )

        contact = _get_contact(db, tenant_id, external_contact_id, data)
        conv = (
            db.query(Conversation)
            .filter(Conversation.tenant_id == tenant_id, Conversation.channel_account == channel_account,
                    Conversation.external_thread_id == external_thread_id)
            .first()
        )
        is_new_conv = conv is None
        if is_new_conv:
            conv = Conversation(
                tenant_id=tenant_id,
                contact_id=contact.id,
                channel_account=channel_account,
                external_thread_id=external_thread_id,
                stage="NEW",
                control_mode="BLOCKED" if contact.do_not_contact else "AUTO",
                version=1,
                last_inbound_seq=0,
                applied_through_seq=0,
                next_action="classify_inquiry",
            )
            db.add(conv)
            db.flush()

        seq = conv.last_inbound_seq + 1
        occurred = parse_iso(data["occurred_at"]) if data.get("occurred_at") else now
        order_no = next_order_no(db, conv.id)
        msg = Message(
            tenant_id=tenant_id,
            conversation_id=conv.id,
            channel_account=channel_account,
            provider_message_id=external_message_id,
            direction="inbound",
            body=body,
            body_hash=body_hash,
            language=detect_language(body),
            received_at=now,
            occurred_at=occurred,
            seq=seq,
            order_no=order_no,
            delivery_status="received",
        )
        db.add(msg)
        db.flush()

        contact.language = msg.language
        conv.last_inbound_seq = seq
        conv.last_inbound_at = now
        conv.last_activity_at = now
        conv.version = conv.version + 1  # immediately invalidates queued sends / in-flight decisions

        # explicit stop -> immediately block the contact and cancel every pending outbound plan
        if STOP_RE.search(body):
            contact.do_not_contact = True
            contact.do_not_contact_at = now
            contact.do_not_contact_source = f"inbound:{external_message_id}"
            conv.control_mode = "BLOCKED"
            conv.next_action = "blocked_no_contact"
            # cancel jobs/drafts across ALL conversations of this contact in the tenant
            convs = db.query(Conversation).filter(Conversation.tenant_id == tenant_id,
                                                  Conversation.contact_id == contact.id).all()
            for c in convs:
                jobs = db.query(Job).filter(Job.tenant_id == tenant_id, Job.conversation_id == c.id,
                                            Job.state == "PENDING").all()
                for j in jobs:
                    j.state = "CANCELLED"
                    j.last_error = "CONTACT_DO_NOT_CONTACT"
                    j.owner_token = None
                drafts = db.query(Draft).filter(
                    Draft.tenant_id == tenant_id, Draft.conversation_id == c.id,
                    Draft.status.in_(("PENDING_APPROVAL", "APPROVED", "QUEUED", "UNKNOWN")),
                ).all()
                for d in drafts:
                    d.status = "CANCELLED"
                    d.cancel_reason = "CONTACT_DO_NOT_CONTACT"
                obx = db.query(Outbox).filter(
                    Outbox.tenant_id == tenant_id, Outbox.conversation_id == c.id,
                    Outbox.status.in_(("QUEUED", "UNKNOWN")),
                ).all()
                for o in obx:
                    if o.status == "QUEUED":
                        o.status = "CANCELLED"
                        o.blocked_reason = "CONTACT_DO_NOT_CONTACT"
                if c.control_mode not in ("HUMAN",):
                    c.control_mode = "BLOCKED"
                c.next_action = "blocked_no_contact"
                c.version = c.version + 1
            audit(db, tenant_id, actor_id or "system", "contact.do_not_contact_set", "contact", contact.id,
                  reason="explicit stop request in inbound message",
                  before={"do_not_contact": False}, after={"do_not_contact": True, "message_id": msg.id},
                  trace_id=trace_id)
        else:
            # any new inbound cancels stale follow-up plans and not-yet-sent drafts
            cancel_conversation_plans(
                db, conv, "NEW_INBOUND",
                cancel_draft_statuses={"PENDING_APPROVAL", "APPROVED"},
                draft_purposes={"followup_1", "followup_2", "clarification", "knowledge_answer", "quote_delivery"},
            )

        payload = {"message_id": msg.id}
        for key in ("case_id", "replay_key"):
            if data.get(key):
                payload[key] = data[key]
        job, _ = enqueue_job(
            db, tenant_id=tenant_id, kind="PROCESS_MESSAGE", dedupe_key=f"process:{msg.id}",
            due_at=now, conversation_id=conv.id, payload=payload,
        )
        audit(db, tenant_id, actor_id or "system", "inbound.received", "message", msg.id,
              after={"conversation_id": conv.id, "seq": seq, "job_id": job.id,
                     "external_message_id": external_message_id, "occurred_at": iso(occurred)},
              trace_id=trace_id)
        return {
            "message_id": msg.id,
            "job_id": job.id,
            "conversation_id": conv.id,
            "seq": seq,
            "conversation_version": conv.version,
            "duplicate": False,
            "new_conversation": is_new_conv,
            "trace_id": trace_id,
        }
