"""Incremental mailbox sync: delta paging with per-folder encrypted cursors, history archive, classification.

Design:
  * each delta page is persisted (inbound_events) in ONE transaction; the next cursor is saved only after
    the page commits ("整页落库成功后才保存下一游标"); the deltaLink is recorded when a sync round completes;
  * dedupe is enforced by uq_inbound_provider_message (tenant, channel_account, provider_message_id);
  * 410 SyncStateNotFound triggers a controlled full resync (generation++), dedupe keeps it lossless;
  * first-ever sync of a folder is history: messages are classified/archived but never auto-processed
    (no old inquiry wake-up, no follow-up jobs);
  * event processing (receive_inbound / sent-copy / bounce / triage) happens after the page commit; NEW
    events are re-drained at the start of the next sync so a crash between commit and processing recovers.
"""
from __future__ import annotations

import base64
import hashlib
import html
import re
from datetime import datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken

from ..errors import AppError
from ..models import ChannelAccount, Contact, Conversation, InboundEvent, Message, SyncCursor
from ..services.audit import audit
from ..services.inbound import receive_inbound
from ..utils import iso, parse_iso, utcnow
from .delivery import build_mail_client, handle_bounce, handle_sent_copy
from .graph_mail import GraphError

HISTORY_GRACE = timedelta(minutes=2)


class SyncInterrupted(RuntimeError):
    """Test/chaos hook: sync was interrupted after a page was committed (cursor saved)."""


def _fernet(ctx) -> Fernet:
    key_material = ctx.settings.cursor_encryption_key or "demo-cursor-key-not-for-production"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key_material.encode()).digest()))


def encrypt_cursor(ctx, cursor: str | None) -> str | None:
    if not cursor:
        return None
    return _fernet(ctx).encrypt(cursor.encode("utf-8")).decode("ascii")


def decrypt_cursor(ctx, token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _fernet(ctx).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, Exception):  # noqa: BLE001
        return None


def _text_body(msg: dict) -> str:
    body = msg.get("body") or {}
    if isinstance(body, dict):
        content = body.get("content") or ""
        if (body.get("contentType") or "text").lower() == "html":
            content = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", content)
            content = re.sub(r"(?s)<[^>]+>", " ", content)
            content = html.unescape(content)
        return re.sub(r"\s+\n", "\n", content).strip()[:12000]
    return str(body)[:12000]


def _headers(msg: dict) -> dict:
    return {(h.get("name") or "").lower(): (h.get("value") or "") for h in (msg.get("internetMessageHeaders") or [])}


def _addr(x: dict) -> str:
    return (((x or {}).get("from") or {}).get("emailAddress") or {}).get("address") or ""


def _ensure_graph_channel(db, tenant_id: str, channel_ref: str) -> ChannelAccount:
    acct = db.get(ChannelAccount, channel_ref)
    if acct is None or acct.tenant_id != tenant_id:
        acct = (db.query(ChannelAccount)
                .filter(ChannelAccount.tenant_id == tenant_id, ChannelAccount.account_key == channel_ref).first())
    if acct is None:
        raise AppError("渠道账号不存在", code="CHANNEL_NOT_FOUND", status=404)
    return acct


def sync_channel(ctx, tenant_id: str, channel_ref: str, **kwargs) -> dict:
    """All mailbox-sync work runs inside the tenant scope so RLS applies to every statement."""
    from ..db import tenant_scope

    with tenant_scope(tenant_id):
        return _sync_channel_inner(ctx, tenant_id, channel_ref, **kwargs)


def _sync_channel_inner(ctx, tenant_id: str, channel_ref: str, *, folder: str | None = None, actor_id: str | None = None,
                        trace_id: str | None = None, max_pages: int = 100, stop_after_pages: int | None = None,
                        now: datetime | None = None) -> dict:
    with ctx.db.tx(tenant_id=tenant_id) as db:
        acct = _ensure_graph_channel(db, tenant_id, channel_ref)
        if acct.channel == "simulated_mail":
            raise AppError("该渠道为本地模拟渠道，未接通真实邮箱，不能执行邮箱同步", code="CHANNEL_NOT_CONFIGURED",
                           status=409, next_action="configure_channel")
        if not acct.active:
            raise AppError("渠道账号已停用", code="CHANNEL_DISABLED", status=409, next_action="enable_channel")
        acct_snapshot = {"id": acct.id, "account_key": acct.account_key, "tenant_id": acct.tenant_id}
    folders = [folder] if folder else ["inbox", "sentitems"]
    client = build_mail_client(ctx, acct_snapshot["account_key"])
    summary = {"channel_id": acct_snapshot["id"], "account_key": acct_snapshot["account_key"], "folders": {},
               "pages": 0, "events_new": 0, "events_duplicate": 0, "archived_history": 0, "queued": 0,
               "triaged": 0, "own_sent_matched": 0, "bounce_matched": 0, "cursor_resets": 0, "errors": []}
    for f in folders:
        summary["folders"][f] = _sync_folder(ctx, tenant_id, acct_snapshot, client, f, summary, actor_id, trace_id,
                                             max_pages=max_pages, stop_after_pages=stop_after_pages, now=now)
    with ctx.db.tx(tenant_id=tenant_id) as db:
        audit(db, tenant_id, actor_id or "system", "channel.synced", "channel_account", acct_snapshot["id"],
              after={k: summary[k] for k in ("pages", "events_new", "events_duplicate", "archived_history", "queued",
                                             "triaged", "cursor_resets")}, trace_id=trace_id)
        from ..v2.events import publish_event

        publish_event(db, tenant_id, "channel.synced", "channel_account", acct_snapshot["id"],
                      payload={"status": "synced"})
    return summary


def _cursor_row(db, tenant_id: str, account_id: str, folder: str) -> SyncCursor:
    cur = (db.query(SyncCursor).filter(SyncCursor.tenant_id == tenant_id, SyncCursor.channel_account_id == account_id,
                                       SyncCursor.folder == folder).first())
    if cur is None:
        cur = SyncCursor(tenant_id=tenant_id, channel_account_id=account_id, folder=folder, generation=1,
                         history_done=False, auth_state="connected")
        db.add(cur)
        db.flush()
    return cur


def _sync_folder(ctx, tenant_id: str, acct: dict, client, folder: str, summary: dict, actor_id, trace_id,
                 *, max_pages: int, stop_after_pages: int | None, now: datetime | None) -> dict:
    started = ctx.clock.now() if now is None else now
    fsum = {"pages": 0, "events_new": 0, "events_duplicate": 0, "reset": False, "history": False,
            "completed": False, "pending_drained": 0}
    # step 0: recover any NEW events committed by an interrupted earlier run (before touching the cursor)
    fsum["pending_drained"] = _drain_new_events(ctx, tenant_id, acct, folder, summary, trace_id)

    with ctx.db.tx(tenant_id=tenant_id) as db:
        cur = _cursor_row(db, tenant_id, acct["id"], folder)
        cursor = decrypt_cursor(ctx, cur.cursor_encrypted)
        resets_done = 0
        # history mode covers the whole first-ever sync (including a resume after an interrupted paging run);
        # a missing cursor on an established folder is a controlled resync and also archives older mail
        history_mode = (not cur.history_done) or cursor is None

    pages_this_run = 0
    while pages_this_run < max_pages:
        try:
            page = client.sync_page(folder, cursor=cursor)
        except GraphError as exc:
            if exc.kind == "token_expired" and resets_done == 0:
                resets_done += 1
                summary["cursor_resets"] += 1
                fsum["reset"] = True
                with ctx.db.tx(tenant_id=tenant_id) as db:
                    cur = _cursor_row(db, tenant_id, acct["id"], folder)
                    cur.generation = (cur.generation or 1) + 1
                    cur.cursor_encrypted = None
                    cur.cursor_hash = None
                    cur.last_error = "delta token expired -> controlled full resync"
                    audit(db, tenant_id, actor_id or "system", "channel.cursor_reset", "sync_cursor", cur.id,
                          reason="410 SyncStateNotFound; controlled resync with dedupe", trace_id=trace_id)
                cursor = None
                history_mode = True
                continue
            with ctx.db.tx(tenant_id=tenant_id) as db:
                cur = _cursor_row(db, tenant_id, acct["id"], folder)
                cur.auth_state = "expired" if exc.kind == "auth" else "error"
                cur.last_error = f"{exc.kind}: {exc}"[:300]
                audit(db, tenant_id, actor_id or "system", "channel.sync_failed", "sync_cursor", cur.id,
                      reason=cur.last_error, trace_id=trace_id)
            if exc.kind == "auth":
                raise AppError("邮箱授权已失效，请管理员重新授权后再同步", code="MAILBOX_AUTH_EXPIRED", status=503,
                               next_action="reconnect_mailbox") from exc
            raise AppError(f"邮箱同步暂时失败：{exc.kind}", code="MAILBOX_SYNC_UNAVAILABLE", status=503,
                           retryable=True, next_action="retry_sync") from exc

        messages = page["messages"]
        next_cursor = page.get("next_link")
        delta_cursor = page.get("delta_link")
        if pages_this_run == 0 and delta_cursor and not messages:
            # empty delta: nothing to do, just remember delta link
            pass
        committed_new = 0
        with ctx.db.tx(tenant_id=tenant_id) as db:
            cur = _cursor_row(db, tenant_id, acct["id"], folder)
            for m in messages:
                pid = str(m.get("id"))
                existing = (db.query(InboundEvent)
                            .filter(InboundEvent.tenant_id == tenant_id, InboundEvent.channel_account_id == acct["id"],
                                    InboundEvent.provider_message_id == pid).first())
                if existing is not None:
                    summary["events_duplicate"] += 1
                    fsum["events_duplicate"] += 1
                    continue
                cls, reason = client.classify_event(m, folder)
                received = parse_iso(m.get("receivedDateTime") or m.get("sentDateTime") or iso(started))
                is_history = history_mode and (started - received) > -HISTORY_GRACE
                direction = "outbound" if (folder == "sentitems" or cls == "own_sent") else "inbound"
                ev = InboundEvent(
                    tenant_id=tenant_id, channel_account_id=acct["id"], provider_message_id=pid, folder=folder,
                    direction=direction, internet_message_id=m.get("internetMessageId"),
                    conversation_key=m.get("conversationId"), in_reply_to=m.get("inReplyTo"),
                    from_address=_addr(m), to_addresses=[x["emailAddress"]["address"] for x in m.get("toRecipients") or []],
                    cc_addresses=[x["emailAddress"]["address"] for x in m.get("ccRecipients") or []],
                    subject=(m.get("subject") or "")[:500], headers=_headers(m),
                    body_hash=hashlib.sha256(_text_body(m).encode()).hexdigest(),
                    body_text=_text_body(m), attachments_meta=[{"name": a.get("name"), "size": a.get("size")}
                                                               for a in m.get("attachments") or []],
                    occurred_at=received, received_at=started, classification=cls, classification_reason=reason[:300],
                    status="ARCHIVED" if is_history else "NEW", history_sync=is_history,
                    sync_generation=cur.generation or 1,
                )
                db.add(ev)
                db.flush()
                summary["events_new"] += 1
                fsum["events_new"] += 1
                committed_new += 1
                if is_history:
                    summary["archived_history"] += 1
            # save cursor only inside the same tx that persists the page (nextLink while paging, deltaLink at end)
            upd = next_cursor or delta_cursor
            if upd:
                enc = encrypt_cursor(ctx, upd)
                cur.cursor_encrypted = enc
                cur.cursor_hash = hashlib.sha256(upd.encode()).hexdigest()[:32]
                cur.last_page_at = started
                if delta_cursor and not next_cursor:
                    cur.last_success_at = started
                    cur.auth_state = "connected"
                    cur.last_error = None
                    fsum["history"] = bool(cur.history_done) or history_mode
                    cur.history_done = True
        pages_this_run += 1
        summary["pages"] += 1
        fsum["pages"] += 1
        cursor = next_cursor or delta_cursor
        # drain NEW events committed by this page (outside the page transaction)
        fsum["pending_drained"] += _drain_new_events(ctx, tenant_id, acct, folder, summary, trace_id)
        if stop_after_pages is not None and pages_this_run >= stop_after_pages and next_cursor:
            raise SyncInterrupted(f"simulated interruption after {pages_this_run} committed page(s)")
        if not next_cursor:
            fsum["completed"] = True
            break
    return fsum


def _drain_new_events(ctx, tenant_id: str, acct: dict, folder: str, summary: dict, trace_id: str | None) -> int:
    """Process NEW events for this account/folder. Idempotent: receive_inbound dedupes by external message id."""
    with ctx.db.session() as db:
        pending = (db.query(InboundEvent)
                   .filter(InboundEvent.tenant_id == tenant_id, InboundEvent.channel_account_id == acct["id"],
                           InboundEvent.folder == folder, InboundEvent.status == "NEW")
                   .order_by(InboundEvent.occurred_at, InboundEvent.id).all())
        work = [{"id": e.id, "provider_message_id": e.provider_message_id, "internet_message_id": e.internet_message_id,
                 "in_reply_to": e.in_reply_to, "conversation_key": e.conversation_key, "from": e.from_address,
                 "subject": e.subject, "body": e.body_text or e.subject or "", "occurred_at": iso(e.occurred_at),
                 "classification": e.classification, "headers": e.headers or {}} for e in pending]
        db.expunge_all()
    done = 0
    for e in work:
        result = _process_new_event(ctx, tenant_id, acct, folder, e, summary, trace_id)
        with ctx.db.tx(tenant_id=tenant_id) as db:
            ev = db.get(InboundEvent, e["id"])
            if ev is None:
                continue
            for k, v in result.items():
                if k in ("status", "message_id", "conversation_id", "classification", "classification_reason"):
                    setattr(ev, k, v)
        done += 1
    return done


def _resolve_thread(db, tenant_id: str, acct: dict, e: dict) -> tuple[str, Conversation | None, Contact | None, str | None]:
    """Return (decision, conversation, contact, reason): decision in attach | new | other_buyer"""
    email = (e["from"] or "").lower()
    contact = (db.query(Contact).filter(Contact.tenant_id == tenant_id,
                                        Contact.email == e["from"]).first()) if e["from"] else None
    conv = None
    # 1) verified reply chain via In-Reply-To matching a stored message or an earlier event internetMessageId
    in_reply = (e.get("in_reply_to") or "").strip()
    if in_reply:
        msg = (db.query(Message).filter(Message.tenant_id == tenant_id,
                                        Message.provider_message_id == in_reply).first())
        if msg is not None:
            conv = db.get(Conversation, msg.conversation_id)
        if conv is None:
            prev = (db.query(InboundEvent).filter(InboundEvent.tenant_id == tenant_id,
                                                  InboundEvent.internet_message_id == in_reply).first())
            if prev is not None and prev.conversation_id:
                conv = db.get(Conversation, prev.conversation_id)
    # 2) provider conversation key bound to this account
    if conv is None:
        cand = (db.query(Conversation)
                .filter(Conversation.tenant_id == tenant_id, Conversation.channel_account == acct["account_key"],
                        Conversation.external_thread_id == e.get("conversation_key")).first())
        if cand is not None:
            c_contact = db.get(Contact, cand.contact_id)
            if c_contact is not None and (c_contact.email or "").lower() == email:
                conv = cand
            else:
                return "other_buyer", None, contact, (
                    f"thread key {e.get('conversation_key')} belongs to another contact; same-subject/new-sender "
                    f"message from {email} was NOT merged; manual triage required")
    if conv is not None:
        c_contact = db.get(Contact, conv.contact_id)
        if c_contact is not None and (c_contact.email or "").lower() != email:
            return "other_buyer", None, contact, "sender differs from conversation contact; not merged"
        return "attach", conv, c_contact, None
    return "new", None, contact, None


def _process_new_event(ctx, tenant_id: str, acct: dict, folder: str, e: dict, summary: dict,
                       trace_id: str | None) -> dict:
    cls = e["classification"]
    # own sent copy in Sent Items: evidence for delivery verification only
    if cls in ("own_sent",):
        msg = {"id": e["provider_message_id"], "internetMessageId": e["internet_message_id"],
               "sentDateTime": e["occurred_at"], "receivedDateTime": e["occurred_at"],
               "internetMessageHeaders": [{"name": k, "value": v} for k, v in (e.get("headers") or {}).items()]}
        matched = handle_sent_copy(ctx, tenant_id, msg, trace_id=trace_id)
        if matched.get("matched"):
            summary["own_sent_matched"] = summary.get("own_sent_matched", 0) + 1
        return {"status": "ARCHIVED"}
    if cls == "bounce":
        msg = {"id": e["provider_message_id"], "internetMessageId": e["internet_message_id"],
               "receivedDateTime": e["occurred_at"], "subject": e.get("subject"),
               "body": {"contentType": "text", "content": e.get("body") or ""},
               "internetMessageHeaders": [{"name": k, "value": v} for k, v in (e.get("headers") or {}).items()]}
        matched = handle_bounce(ctx, tenant_id, msg, trace_id=trace_id)
        if matched.get("matched"):
            summary["bounce_matched"] = summary.get("bounce_matched", 0) + 1
            return {"status": "ARCHIVED"}
        return {"status": "TRIAGED", "classification_reason": "NDR could not be matched to a delivery; manual triage"}
    if cls == "auto_reply":
        return {"status": "ARCHIVED"}
    if cls == "forward":
        return {"status": "TRIAGED"}
    # customer message
    with ctx.db.tx(tenant_id=tenant_id) as db:
        decision, conv, contact, reason = _resolve_thread(db, tenant_id, acct, e)
        if decision == "other_buyer":
            ev = db.get(InboundEvent, e["id"])
            ev.classification = "same_subject_other_buyer"
            ev.classification_reason = (reason or "")[:300]
            audit(db, tenant_id, "system", "mail.other_buyer_triaged", "inbound_event", e["id"], reason=reason,
                  trace_id=trace_id)
            return {"status": "TRIAGED"}
        if decision == "attach":
            thread_key = conv.external_thread_id
            contact_ext = contact.external_contact_id if contact else e["from"]
            contact_name = contact.name if contact else (e["from"] or "").split("@")[0]
            contact_email = contact.email if contact else e["from"]
            tz = contact.timezone if contact else None
            final_cls = "customer_reply"
        else:
            thread_key = e.get("conversation_key") or f"thread_{e['provider_message_id']}"
            contact_ext = e["from"]
            contact_name = (e["from"] or "").split("@")[0]
            contact_email = e["from"]
            tz = None
            final_cls = "new_inquiry"
    # receive_inbound opens its own tx1 and enqueues PROCESS_MESSAGE; duplicate syncs return duplicate=True
    try:
        res = receive_inbound(ctx, {
            "channel_account": acct["account_key"], "external_thread_id": thread_key,
            "external_message_id": e["provider_message_id"], "external_contact_id": contact_ext,
            "body": e["body"], "contact_name": contact_name, "contact_email": contact_email,
            "timezone": tz, "occurred_at": e["occurred_at"],
        }, trace_id=trace_id)
    except Exception as exc:  # noqa: BLE001
        with ctx.db.tx(tenant_id=tenant_id) as db:
            audit(db, tenant_id, "system", "mail.process_failed", "inbound_event", e["id"],
                  reason=f"{type(exc).__name__}: {exc}"[:300], trace_id=trace_id)
        return {"status": "TRIAGED", "classification_reason": f"processing failed: {type(exc).__name__}"[:300]}
    summary["queued"] += 1
    return {"status": "PROCESSED", "message_id": res.get("message_id"), "conversation_id": res.get("conversation_id"),
            "classification": final_cls}
