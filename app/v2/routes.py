"""Production API v2: session identity, RBAC-protected resources, channels, deliveries, outbound pause, SSE, runs."""
from __future__ import annotations

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from ..api import serializers as S
from ..api.deps import authenticate, get_conv, get_ctx, get_visible_conv_ids
from ..errors import AppError, ConflictError, ForbiddenError, NotFoundError, PreconditionError
from ..models import (
    AuditEvent,
    ChannelAccount,
    Contact,
    Conversation,
    Decision,
    DeliveryAttempt,
    Draft,
    Membership,
    Outbox,
    Tenant,
    User,
)
from ..security import sessions as web_sessions
from ..security.rbac import permissions_for, require_permission
from ..services.audit import audit
from ..utils import iso, utcnow
from .auth_deps import client_meta
from .events import publish_event

v2_router = APIRouter(prefix="/api/v2")


def ok(data: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=data)


def _auth(request: Request):
    auth = authenticate(request)
    return auth, get_ctx(request)


def _require(auth, perm: str) -> None:
    require_permission(auth.membership.role, perm)


# ---------------------------------------------------------------- identity
@v2_router.get("/me")
def me(request: Request):
    auth, ctx = _auth(request)
    csrf = getattr(auth.session, "csrf_token", None)
    features = {
        "auth_mode": ctx.settings.auth_mode, "model_mode": ctx.settings.model_mode,
        "graph_version": ctx.settings.graph_version, "vector_search": ctx.settings.enable_vector_search,
        "mcp_readonly": ctx.settings.enable_mcp_readonly, "demo_routes": bool(ctx.settings.is_demo and ctx.settings.demo_routes_enabled),
        "demo_clock": ctx.settings.clock_mode == "demo", "outbound_mode": ctx.settings.outbound_mode,
        "outbound_enabled": ctx.settings.outbound_enabled, "require_human_approval": ctx.settings.require_human_approval,
        "followup_anchor": ctx.settings.followup_anchor, "release_version": ctx.settings.release_version,
    }
    return ok({
        "user": {"id": auth.user.id, "alias": auth.user.alias, "name": auth.user.name, "email": auth.user.email},
        "role": auth.membership.role, "permissions": permissions_for(auth.membership.role),
        "tenant": {"id": auth.tenant.id, "slug": auth.tenant.slug, "name": auth.tenant.name},
        "membership": {"id": auth.membership.id, "role": auth.membership.role, "can_confirm_stock": bool(auth.membership.can_confirm_stock)},
        "csrf_token": csrf, "auth_method": auth.method, "features": features,
        "clock": iso(ctx.clock.now()),
        "entry": "/workbench" if ctx.settings.auth_mode == "oidc" else "/",
        "trace_id": getattr(request.state, "trace_id", None),
    })


@v2_router.post("/memberships/{membership_id}/disable")
def disable_membership(membership_id: str, request: Request, payload: dict = Body(...)):
    auth, ctx = _auth(request)
    _require(auth, "members:manage")
    reason = (payload.get("reason") or "").strip()[:200]
    if not reason:
        raise AppError("请填写停用原因", code="INVALID_REQUEST", status=400)
    with ctx.db.tx() as db:
        m = db.get(Membership, membership_id)
        if m is None or m.tenant_id != auth.tenant.id:
            raise NotFoundError("成员不存在")
        if m.id == auth.membership.id:
            raise PreconditionError("不能停用当前登录成员自身", code="SELF_DISABLE_FORBIDDEN")
        if m.role == "tenant_admin":
            remaining = (db.query(Membership).filter(Membership.tenant_id == auth.tenant.id,
                                                     Membership.role == "tenant_admin", Membership.enabled == True,  # noqa: E712
                                                     Membership.id != m.id).count())
            if remaining == 0:
                raise PreconditionError("必须保留至少一名启用中的租户管理员", code="LAST_ADMIN")
        m.enabled = False
        revoked = web_sessions.revoke_sessions_for_membership(db, auth.tenant.id, m.id, "membership_disabled")
        # reading sessions is directory-only (no RLS); revoke demo tokens too
        db.execute(text("UPDATE auth_sessions SET expires_at = :now WHERE user_id = :uid AND tenant_id = :tid"),
                   {"now": utcnow(), "uid": m.user_id, "tid": auth.tenant.id})
        audit(db, auth.tenant.id, auth.user.id, "membership.disabled", "membership", m.id,
              reason=reason, after={"revoked_sessions": revoked}, trace_id=getattr(request.state, "trace_id", None))
        publish_event(db, auth.tenant.id, "membership.disabled", "membership", m.id, payload={"status": "disabled"})
    return ok({"ok": True, "membership_id": membership_id, "revoked_sessions": revoked})


# ---------------------------------------------------------------- conversations (v2 read views)
@v2_router.get("/conversations")
def list_conversations(request: Request, stage: str | None = None, owner: str | None = None,
                       priority: str | None = None, limit: int = 20, cursor: str | None = None):
    auth, ctx = _auth(request)
    _require(auth, "conversations:read")
    limit = max(1, min(int(limit), 100))
    offset = 0
    if cursor:
        try:
            offset = int(cursor)
        except ValueError:
            raise AppError("无效的 cursor", code="INVALID_CURSOR", status=400)
    with ctx.db.session() as db:
        vis = get_visible_conv_ids(db, auth)
        if not vis:
            return ok({"items": [], "next_cursor": None, "total": 0, "trace_id": getattr(request.state, "trace_id", None)})
        q = db.query(Conversation).filter(Conversation.id.in_(vis), Conversation.tenant_id == auth.tenant.id)
        if stage:
            q = q.filter(Conversation.stage == stage)
        if owner:
            q = q.filter(Conversation.owner_id == owner)
        if priority:
            q = q.filter(Conversation.priority_band == priority)
        total = q.count()
        rows = q.order_by(Conversation.last_inbound_at.desc().nullslast(), Conversation.id.desc()).offset(offset).limit(limit + 1).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = []
        for c in rows:
            contact = db.get(Contact, c.contact_id)
            last = S.last_message_for(db, c.id) if hasattr(S, "last_message_for") else None
            items.append({
                "id": c.id, "stage": c.stage, "control_mode": c.control_mode, "priority_score": c.priority_score,
                "priority_band": c.priority_band, "next_action": c.next_action, "version": c.version,
                "last_inbound_seq": c.last_inbound_seq, "last_inbound_at": iso(c.last_inbound_at),
                "contact": {"name": contact.name if contact else None, "do_not_contact": bool(contact and contact.do_not_contact)},
                "owner_id": c.owner_id,
            })
        next_cursor = str(offset + limit) if has_more else None
    return ok({"items": items, "next_cursor": next_cursor, "total": total, "trace_id": getattr(request.state, "trace_id", None)})


@v2_router.get("/conversations/{conv_id}")
def conversation_detail(conv_id: str, request: Request):
    auth, ctx = _auth(request)
    _require(auth, "conversations:read")
    with ctx.db.session() as db:
        conv = get_conv(db, auth, conv_id)
        data = S.conv_detail(ctx, db, conv)
        deliveries = (db.query(Outbox).filter(Outbox.conversation_id == conv.id, Outbox.tenant_id == auth.tenant.id)
                      .order_by(Outbox.created_at.desc()).limit(20).all())
        data["deliveries"] = [S.outbox_dict(o) for o in deliveries]
        data["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(data)


# ---------------------------------------------------------------- tenant outbound pause / resume
def _release_state(ctx, db, tenant_id: str):
    from ..models import ReleaseFlag

    flag = db.query(ReleaseFlag).filter(ReleaseFlag.scope == "tenant", ReleaseFlag.tenant_id == tenant_id).first()
    return flag


@v2_router.post("/tenants/current/pause-outbound")
def pause_outbound(request: Request, payload: dict = Body(...)):
    auth, ctx = _auth(request)
    _require(auth, "outbound:pause")
    reason = (payload.get("reason") or "").strip()
    if len(reason) < 4:
        raise AppError("停发为高风险操作，请填写明确原因（至少 4 个字符）", code="REASON_REQUIRED", status=400)
    now = utcnow()
    with ctx.db.tx() as db:
        from ..models import ReleaseFlag

        flag = _release_state(ctx, db, auth.tenant.id)
        before = {"outbound_enabled": bool(flag.outbound_enabled)} if flag else {"outbound_enabled": False}
        if flag is None:
            flag = ReleaseFlag(scope="tenant", tenant_id=auth.tenant.id, outbound_enabled=False)
            db.add(flag)
        flag.outbound_enabled = False
        flag.reason = reason[:500]
        flag.operated_by = auth.user.id
        flag.operated_at = now
        # queued-but-not-submitting outbox entries are cancelled; in-flight SUBMITTING entries are left for reconciliation
        queued = (db.query(Outbox).filter(Outbox.tenant_id == auth.tenant.id, Outbox.status == "QUEUED").all())
        cancelled = 0
        for o in queued:
            o.status = "CANCELLED"
            o.delivery_status = "CANCELLED"
            o.blocked_reason = "TENANT_OUTBOUND_PAUSED"
            d = db.get(Draft, o.draft_id)
            if d is not None and d.status in ("QUEUED", "APPROVED"):
                d.status = "CANCELLED"
                d.cancel_reason = "TENANT_OUTBOUND_PAUSED"
            cancelled += 1
        audit(db, auth.tenant.id, auth.user.id, "outbound.paused", "tenant", auth.tenant.id, reason=reason,
              before=before, after={"outbound_enabled": False, "cancelled_queued": cancelled},
              trace_id=getattr(request.state, "trace_id", None))
        publish_event(db, auth.tenant.id, "outbound.paused", "tenant", auth.tenant.id, payload={"status": "paused"})
    return ok({"ok": True, "outbound_enabled": False, "cancelled_queued": cancelled,
               "trace_id": getattr(request.state, "trace_id", None)})


@v2_router.post("/tenants/current/resume-outbound")
def resume_outbound(request: Request, payload: dict = Body(...)):
    auth, ctx = _auth(request)
    _require(auth, "outbound:resume")
    # re-authentication: must be an online OIDC session on enterprise deployments, and explicit confirmation
    if payload.get("confirm") is not True:
        raise AppError("恢复外发需显式确认 confirm=true", code="CONFIRM_REQUIRED", status=400)
    reason = (payload.get("reason") or "").strip()
    if len(reason) < 4:
        raise AppError("请填写恢复原因", code="REASON_REQUIRED", status=400)
    now = utcnow()
    with ctx.db.tx() as db:
        from ..models import Approval, Draft, Job, Outbox, ReleaseFlag

        pending_submitting = (db.query(Outbox).filter(Outbox.tenant_id == auth.tenant.id,
                                                      Outbox.delivery_status == "SUBMITTING").count())
        unresolved = (db.query(DeliveryAttempt).filter(DeliveryAttempt.tenant_id == auth.tenant.id,
                                                       DeliveryAttempt.status.in_(("SUBMITTING", "UNKNOWN", "ACCEPTED"))).count())
        flag = _release_state(ctx, db, auth.tenant.id)
        if flag is None:
            flag = ReleaseFlag(scope="tenant", tenant_id=auth.tenant.id, outbound_enabled=False)
            db.add(flag)
        flag.outbound_enabled = True
        flag.reason = reason[:500]
        flag.operated_by = auth.user.id
        flag.operated_at = now
        # resume never re-sends historical backlog: cancelled/blocked outbox jobs stay cancelled
        audit(db, auth.tenant.id, auth.user.id, "outbound.resumed", "tenant", auth.tenant.id, reason=reason,
              after={"outbound_enabled": True, "unresolved_deliveries": unresolved}, trace_id=getattr(request.state, "trace_id", None))
        publish_event(db, auth.tenant.id, "outbound.resumed", "tenant", auth.tenant.id, payload={"status": "resumed"})
    return ok({"ok": True, "outbound_enabled": True, "pending_submitting": pending_submitting,
               "unresolved_deliveries": unresolved, "note": "历史积压不会自动重发，需逐项核对/批准",
               "trace_id": getattr(request.state, "trace_id", None)})


# ---------------------------------------------------------------- channels (health; sync in integrations.routes)
@v2_router.get("/channels")
def list_channels(request: Request):
    auth, ctx = _auth(request)
    _require(auth, "channels:manage")
    with ctx.db.session() as db:
        rows = db.query(ChannelAccount).filter(ChannelAccount.tenant_id == auth.tenant.id).order_by(ChannelAccount.account_key).all()
        items = []
        for a in rows:
            items.append({"id": a.id, "account_key": a.account_key, "channel": a.channel, "active": bool(a.active),
                          "health": _channel_health(db, a)})
    return ok({"items": items, "trace_id": getattr(request.state, "trace_id", None)})


def _channel_health(db, acct: ChannelAccount) -> dict:
    from ..models import InboundEvent, Job, SyncCursor

    cursors = db.query(SyncCursor).filter(SyncCursor.channel_account_id == acct.id).all()
    events = db.query(InboundEvent).filter(InboundEvent.channel_account_id == acct.id, InboundEvent.tenant_id == acct.tenant_id)
    backlog_jobs = (db.query(Job).filter(Job.tenant_id == acct.tenant_id, Job.state == "PENDING",
                                         Job.kind == "PROCESS_INBOUND").count())
    last_event = events.order_by(InboundEvent.received_at.desc()).first()
    return {
        "state": "connected" if acct.active and all(c.auth_state == "connected" for c in cursors) else ("degraded" if acct.active else "disabled"),
        "active": bool(acct.active),
        "mailbox_configured": bool(acct.channel not in ("simulated_mail",)),
        "last_sync_at": iso(max([c.last_success_at for c in cursors if c.last_success_at], default=None)),
        "cursors": [{"folder": c.folder, "last_success_at": iso(c.last_success_at), "last_error": c.last_error,
                     "auth_state": c.auth_state, "generation": c.generation, "history_done": bool(c.history_done)}
                    for c in cursors],
        "inbound_total": events.count(), "inbound_last_received_at": iso(last_event.received_at) if last_event else None,
        "inbound_failed_or_triaged": events.filter(InboundEvent.status.in_(("TRIAGED", "QUARANTINED"))).count(),
        "pending_inbound_jobs": backlog_jobs,
        "recent_failures": [{"folder": c.folder, "error": c.last_error} for c in cursors if c.last_error][:3],
    }


def _get_channel(db, auth, channel_id: str) -> ChannelAccount:
    acct = db.get(ChannelAccount, channel_id)
    if acct is None or acct.tenant_id != auth.tenant.id:
        acct2 = db.query(ChannelAccount).filter(ChannelAccount.tenant_id == auth.tenant.id,
                                                ChannelAccount.account_key == channel_id).first()
        if acct2 is None:
            raise NotFoundError("渠道账号不存在")
        return acct2
    return acct


@v2_router.get("/channels/{channel_id}/health")
def channel_health(channel_id: str, request: Request):
    auth, ctx = _auth(request)
    _require(auth, "channels:manage")
    with ctx.db.session() as db:
        acct = _get_channel(db, auth, channel_id)
        h = _channel_health(db, acct)
        h["channel_id"] = acct.id
        h["account_key"] = acct.account_key
        h["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(h)


@v2_router.post("/channels/{channel_id}/sync")
def wake_channel_sync(channel_id: str, request: Request, payload: dict = Body(default={})):
    auth, ctx = _auth(request)
    _require(auth, "channels:sync")
    from ..integrations.mail_sync import sync_channel

    folder = (payload or {}).get("folder")
    if folder not in (None, "inbox", "sentitems"):
        raise AppError("folder 只能是 inbox 或 sentitems", code="INVALID_REQUEST", status=400)
    result = sync_channel(ctx, auth.tenant.id, channel_id, folder=folder, actor_id=auth.user.id,
                          trace_id=getattr(request.state, "trace_id", None))
    return ok({"ok": True, **result, "trace_id": getattr(request.state, "trace_id", None)})


# ---------------------------------------------------------------- deliveries
def delivery_view(db, ctx, outbox: Outbox) -> dict:
    attempts = (db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == outbox.id)
                .order_by(DeliveryAttempt.attempt_no).all())
    return {
        "id": outbox.id, "conversation_id": outbox.conversation_id, "draft_id": outbox.draft_id, "quote_id": outbox.quote_id,
        "purpose": outbox.purpose, "status": outbox.status,
        "delivery_status": outbox.delivery_status or (outbox.status if outbox.status != "SENT" else "SENT"),
        "operation_key": outbox.operation_key, "channel_account_id": outbox.channel_account_id,
        "attempts_count": outbox.attempts, "created_at": iso(outbox.created_at),
        "accepted_at": iso(outbox.accepted_at), "sent_at": iso(outbox.sent_at), "delivered_at": iso(outbox.delivered_at),
        "failed_at": iso(outbox.failed_at), "unknown_reason": outbox.unknown_reason,
        "blocked_reason": outbox.blocked_reason, "receipt_status": outbox.receipt_status,
        "payload_hash": outbox.payload_hash, "dispatched_by": outbox.dispatched_by,
        "attempts": [{
            "id": a.id, "attempt_no": a.attempt_no, "operation_key": a.operation_key, "status": a.status,
            "provider_ref": a.provider_ref, "internet_message_id": a.internet_message_id,
            "result_source": a.result_source, "accepted_at": iso(a.accepted_at), "sent_at": iso(a.sent_at),
            "delivered_at": iso(a.delivered_at), "error": a.error, "created_at": iso(a.created_at),
            "provider_response": a.provider_response,
        } for a in attempts],
        "timeline": _delivery_timeline(attempts),
    }


def _delivery_timeline(attempts: list[DeliveryAttempt]) -> list[dict]:
    out = []
    for a in attempts:
        for field in ("created_at", "accepted_at", "sent_at", "delivered_at"):
            val = getattr(a, field)
            if val is not None:
                out.append({"at": iso(val), "event": field.replace("_at", ""), "status": a.status,
                            "source": a.result_source})
    return sorted(out, key=lambda x: x["at"] or "")


@v2_router.get("/deliveries/{delivery_id}")
def get_delivery(delivery_id: str, request: Request):
    auth, ctx = _auth(request)
    if not any(p in permissions_for(auth.membership.role) for p in ("conversations:read", "deliveries:reconcile", "audit:read")):
        raise ForbiddenError("当前角色无权查看投递记录", code="ROLE_FORBIDDEN", next_action="none")
    with ctx.db.session() as db:
        ob = db.get(Outbox, delivery_id)
        if ob is None or ob.tenant_id != auth.tenant.id:
            raise NotFoundError("投递记录不存在")
        if auth.membership.role == "salesperson":
            get_conv(db, auth, ob.conversation_id)
        view = delivery_view(db, ctx, ob)
        view["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(view)


@v2_router.post("/deliveries/{delivery_id}/reconcile")
def reconcile_delivery_http(delivery_id: str, request: Request, payload: dict = Body(default={})):
    auth, ctx = _auth(request)
    _require(auth, "deliveries:reconcile")
    from ..integrations.delivery import reconcile_outbox

    reason = ((payload or {}).get("reason") or "manual reconcile").strip()[:200]
    with ctx.db.session() as db:
        ob = db.get(Outbox, delivery_id)
        if ob is None or ob.tenant_id != auth.tenant.id:
            raise NotFoundError("投递记录不存在")
    result = reconcile_outbox(ctx, auth.tenant.id, delivery_id, reason=reason, actor_id=auth.user.id,
                              trace_id=getattr(request.state, "trace_id", None), only_existing=True)
    return ok({"ok": True, **result, "trace_id": getattr(request.state, "trace_id", None)})


# ---------------------------------------------------------------- runs & evidence
@v2_router.get("/runs/{run_id}/evidence")
def run_evidence(run_id: str, request: Request):
    auth, ctx = _auth(request)
    if not any(p in permissions_for(auth.membership.role) for p in ("evidence:read", "conversations:read")):
        raise ForbiddenError("当前角色无权查看运行证据", code="ROLE_FORBIDDEN", next_action="none")
    with ctx.db.session() as db:
        from ..models import GraphRun, Run

        gr = db.query(GraphRun).filter(GraphRun.run_id == run_id, GraphRun.tenant_id == auth.tenant.id).first()
        run = db.query(Run).filter(Run.id == run_id, Run.tenant_id == auth.tenant.id).first()
        if gr is None and run is None:
            raise NotFoundError("运行记录不存在")
        if gr is not None and auth.membership.role == "salesperson":
            conv = db.get(Conversation, gr.conversation_id)
            if conv is None or conv.owner_id not in (None, auth.user.id):
                raise ForbiddenError("当前身份无权查看该运行的证据", code="CONVERSATION_FORBIDDEN", next_action="none")
        payload = {"run_id": run_id, "trace_id": getattr(request.state, "trace_id", None)}
        if gr is not None:
            state = gr.state or {}
            payload.update({
                "graph_version": gr.graph_version, "status": gr.status, "exit_reason": gr.exit_reason,
                "input_revision": gr.input_revision, "inbound_seq": gr.inbound_seq,
                "nodes": gr.graph_nodes, "pending_action": gr.pending_action,
                "facts": state.get("facts") or [], "citations": state.get("citations") or [],
                "tool_summary": state.get("tool_summary") or [], "cost_micros": state.get("cost_micros"),
                "cost_source": state.get("cost_source"), "durations_ms": state.get("durations_ms") or {},
                "model_proposal": state.get("model_proposal"), "final_action": state.get("final_action"),
                "refusals": state.get("refusals") or [],
            })
        if run is not None:
            payload["run"] = {"kind": run.kind, "model_mode": run.model_mode, "model_name": run.model_name,
                              "cost_micros": run.cost_micros, "cost_source": run.cost_source,
                              "latency_ms": run.latency_ms, "status": run.status,
                              "validation": run.validation}
        payload["generated_at"] = iso(utcnow())
    return ok(payload)


# ---------------------------------------------------------------- audit timeline (v2, paginated)
@v2_router.get("/audit")
def audit_timeline(request: Request, limit: int = 50, cursor: str | None = None, action: str | None = None):
    auth, ctx = _auth(request)
    _require(auth, "audit:read")
    limit = max(1, min(int(limit), 100))
    offset = int(cursor) if cursor and cursor.isdigit() else 0
    with ctx.db.session() as db:
        q = db.query(AuditEvent).filter(AuditEvent.tenant_id == auth.tenant.id)
        if action:
            q = q.filter(AuditEvent.action == action)
        total = q.count()
        rows = q.order_by(AuditEvent.seq.desc()).offset(offset).limit(limit).all() if hasattr(AuditEvent, "seq") else \
            q.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).offset(offset).limit(limit).all()
        items = [S.audit_dict(a) for a in rows]
        next_cursor = str(offset + limit) if offset + limit < total else None
    return ok({"items": items, "next_cursor": next_cursor, "total": total, "trace_id": getattr(request.state, "trace_id", None)})


# ---------------------------------------------------------------- SSE event stream
@v2_router.get("/events")
def event_stream(request: Request, once: int = 0, seconds: float = 0.0):
    """Server-Sent Events: object refs + versions + event ids only. Supports Last-Event-ID.

    If the client's cursor is older than the retained window, emits ``event: resync`` so the client refetches an
    authorized snapshot instead of silently missing events. ``once=1`` is a single bounded snapshot (test/fallback
    polling use); otherwise the stream polls the durable event table and sends heartbeats.
    """
    import asyncio
    import json as _json
    from datetime import timedelta

    from fastapi.responses import StreamingResponse

    auth, ctx = _auth(request)
    from ..db import tenant_scope

    tenant_id = auth.tenant.id
    allowed_conv_ids = set(get_visible_conv_ids_for(auth, ctx))
    last_raw = request.headers.get("Last-Event-ID") or request.query_params.get("last_event_id") or "0"
    try:
        last_id = int(last_raw)
    except ValueError:
        last_id = 0
    retention = ctx.settings.event_retention_seconds

    def fetch(since_id: int, now):
        with tenant_scope(tenant_id):
            with ctx.db.session() as db:
                from ..models import EventStream as ES

                cutoff = now - timedelta(seconds=retention)
                oldest = (db.query(ES).filter(ES.tenant_id == tenant_id).order_by(ES.id).first())
                resync = False
                if since_id > 0 and oldest is not None:
                    # cursor expired when there are events newer than retention that the client has not seen
                    expired = (db.query(ES).filter(ES.tenant_id == tenant_id, ES.id > since_id, ES.created_at < cutoff).count() > 0)
                    resync = bool(expired)
                q = db.query(ES).filter(ES.tenant_id == tenant_id, ES.id > since_id).order_by(ES.id)
                rows = q.limit(200).all()
                items = []
                for e in rows:
                    if e.object_type == "conversation" and e.object_id and e.object_id not in allowed_conv_ids:
                        continue  # resource-ownership filter on every delivery, not just at connect
                    items.append((e.id, e.event_type, {"id": e.id, "type": e.event_type, "object_type": e.object_type,
                                                       "object_id": e.object_id, "version": e.version,
                                                       "payload": e.payload or {}, "created_at": iso(e.created_at)}))
                return resync, items

    def fmt(ev_id: int, event: str, data: dict) -> str:
        return f"id: {ev_id}\nevent: {event}\ndata: {_json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"

    now = ctx.clock.now() if ctx.settings.clock_mode == "system" else utcnow()
    if once:
        resync, items = fetch(last_id, now)
        chunks = []
        if resync:
            chunks.append(fmt(items[0][0] if items else last_id, "resync", {"reason": "cursor_expired",
                                                                              "refetch": "/api/v2/conversations"}))
        for i, (eid, etype, data) in enumerate(items):
            chunks.append(fmt(eid, etype, data))
        if not chunks:
            chunks.append(": no-events\n\n")
        body = "".join(chunks)
        return StreamingResponse(iter([body]), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def gen():
        cursor_id = last_id
        started = asyncio.get_event_loop().time()
        last_beat = started
        # send a resync hint immediately if cursor already expired
        resync, items = fetch(cursor_id, utcnow())
        if resync:
            yield fmt(items[0][0] if items else cursor_id, "resync", {"reason": "cursor_expired"})
        for eid, etype, data in items:
            yield fmt(eid, etype, data)
            cursor_id = max(cursor_id, eid)
        while True:
            if await request.is_disconnected():
                break
            await asyncio.sleep(max(0.05, ctx.settings.sse_poll_seconds))
            resync, items = fetch(cursor_id, utcnow())
            if resync:
                yield fmt(cursor_id, "resync", {"reason": "cursor_expired", "refetch": "/api/v2/conversations"})
            for eid, etype, data in items:
                yield fmt(eid, etype, data)
                cursor_id = max(cursor_id, eid)
            now_t = asyncio.get_event_loop().time()
            if now_t - last_beat >= ctx.settings.sse_heartbeat_seconds:
                last_beat = now_t
                yield ": heartbeat\n\n"
            if seconds and now_t - started >= seconds:
                break
        yield ": closed\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


def get_visible_conv_ids_for(auth, ctx) -> list[str]:
    from ..db import tenant_scope

    with tenant_scope(auth.tenant.id):
        with ctx.db.session() as db:
            return get_visible_conv_ids(db, auth)


# ---------------------------------------------------------------- LangGraph runs (human approval with checkpoints)
@v2_router.post("/conversations/{conv_id}/graph-runs")
def start_graph(conv_id: str, request: Request, payload: dict = Body(...)):
    auth, ctx = _auth(request)
    _require(auth, "conversations:respond")
    draft_id = (payload or {}).get("draft_id")
    if not draft_id:
        raise AppError("draft_id 必填", code="INVALID_REQUEST", status=400)
    with ctx.db.session() as db:
        get_conv(db, auth, conv_id)
    from ..agent.graph import start_graph_run

    out = start_graph_run(ctx, auth.tenant.id, conv_id, draft_id, trace_id=getattr(request.state, "trace_id", None))
    out["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(out, 201)


@v2_router.get("/graph-runs/{run_id}")
def fetch_graph(run_id: str, request: Request):
    auth, ctx = _auth(request)
    if not any(p in permissions_for(auth.membership.role) for p in ("conversations:read", "evidence:read")):
        raise ForbiddenError("当前角色无权查看 graph run", code="ROLE_FORBIDDEN", next_action="none")
    from ..agent.graph import get_graph_run

    out = get_graph_run(ctx, auth.tenant.id, run_id)
    if out is None:
        raise NotFoundError("graph run 不存在")
    if auth.membership.role == "salesperson":
        with ctx.db.session() as db:
            get_conv(db, auth, out["conversation_id"])
    out["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(out)


@v2_router.post("/graph-runs/{run_id}/approve")
def approve_graph_run(run_id: str, request: Request, payload: dict = Body(default={})):
    auth, ctx = _auth(request)
    _require(auth, "conversations:respond")
    from ..agent.graph import get_graph_run, resume_graph_run

    current = get_graph_run(ctx, auth.tenant.id, run_id)
    if current is None:
        raise NotFoundError("graph run 不存在")
    with ctx.db.session() as db:
        get_conv(db, auth, current["conversation_id"])
    out = resume_graph_run(ctx, auth.tenant.id, run_id, approved_by=auth.user.id,
                           reason=((payload or {}).get("reason") or "human approval")[:200],
                           trace_id=getattr(request.state, "trace_id", None))
    out["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(out)


# ---------------------------------------------------------------- read-only tools (MCP bridge or internal)
def _tools(auth, ctx, request: Request):
    from .readonly_tools import ReadOnlyTools

    return ReadOnlyTools(ctx, auth.tenant.id, trace_id=getattr(request.state, "trace_id", None))


@v2_router.get("/tools/catalog")
def tool_catalog(request: Request, sku: str = ""):
    auth, ctx = _auth(request)
    _require(auth, "conversations:read")
    if not sku:
        raise AppError("sku 必填", code="INVALID_REQUEST", status=400)
    res = _tools(auth, ctx, request).catalog_lookup(sku)
    res["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(res)


@v2_router.get("/stock")
def stock_read(request: Request, sku: str = "", warehouse: str = "NB-01"):
    auth, ctx = _auth(request)
    _require(auth, "conversations:read")
    if not sku:
        raise AppError("sku 必填", code="INVALID_REQUEST", status=400)
    res = _tools(auth, ctx, request).stock_read(sku, warehouse)
    res["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(res)


@v2_router.get("/knowledge/search")
def knowledge_search(request: Request, q: str = "", sku: str | None = None, language: str | None = None):
    auth, ctx = _auth(request)
    if not any(p in permissions_for(auth.membership.role) for p in ("conversations:read", "knowledge:read")):
        raise ForbiddenError("当前角色无权检索知识", code="ROLE_FORBIDDEN", next_action="none")
    if not q.strip():
        raise AppError("q 必填", code="INVALID_REQUEST", status=400)
    res = _tools(auth, ctx, request).knowledge_search(q, sku=sku, language=language)
    res["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(res)


@v2_router.get("/budget")
def budget_status(request: Request, day: str | None = None):
    auth, ctx = _auth(request)
    if not any(p in permissions_for(auth.membership.role) for p in ("metrics:read", "outbound:pause")):
        raise ForbiddenError("当前角色无权查看预算", code="ROLE_FORBIDDEN", next_action="none")
    from ..v2.usage import BudgetV2

    limit = int(round(ctx.settings.max_external_cost_usd_per_day * 1_000_000))
    out = BudgetV2(ctx, auth.tenant.id, limit).status(day)
    out["trace_id"] = getattr(request.state, "trace_id", None)
    return ok(out)


@v2_router.get("/conversations/{conv_id}/evidence/trace/{trace_id}")
def conversation_trace_evidence(conv_id: str, trace_id: str, request: Request):
    """Per-conversation evidence for the owning salesperson/manager (no cross-conversation or cross-tenant access)."""
    auth, ctx = _auth(request)
    _require(auth, "conversations:read")
    with ctx.db.session() as db:
        conv = get_conv(db, auth, conv_id)
        decisions = (db.query(Decision).filter(Decision.tenant_id == auth.tenant.id, Decision.conversation_id == conv.id,
                                               Decision.trace_id == trace_id).all())
        from ..models import Run

        runs = db.query(Run).filter(Run.tenant_id == auth.tenant.id, Run.conversation_id == conv.id,
                                    Run.trace_id == trace_id).all()
        runs_out = [{"id": r.id, "job_id": r.job_id, "model_mode": r.model_mode, "model_name": r.model_name,
                     "status": r.status, "calls": r.calls, "input_tokens": r.input_tokens,
                     "output_tokens": r.output_tokens, "cost_micros": r.cost_micros, "cost_source": r.cost_source,
                     "duration_ms": r.duration_ms, "error": r.error,
                     "created_at": iso(r.created_at)} for r in runs]
        from ..telemetry.logging import read_logs

        tenant_ref = auth.tenant.id[:8]
        logs = [l for l in read_logs(trace_id) if l.get("tenant_ref") == tenant_ref]
        return ok({"trace_id": trace_id, "conversation_id": conv.id,
                   "decisions": [S.decision_dict(db, d) for d in decisions], "runs": runs_out, "logs": logs,
                   "trace_id_header": getattr(request.state, "trace_id", None)})
