"""HTTP API v1 routes."""
from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from ..adapters import stock as stock_adapter
from ..adapters.clock import clock_info
from ..domain.requirements import apply_manual_correction, compute_missing, compute_score, fingerprint_of
from ..errors import AppError, ConflictError, ForbiddenError, NotFoundError, PreconditionError, StaleVersionError
from ..models import (
    Approval,
    AuditEvent,
    AuthSession,
    Confirmation,
    Contact,
    Conversation,
    Decision,
    Draft,
    Feedback,
    FieldEvidence,
    Handoff,
    IdempotencyKey,
    Job,
    KnowledgeDoc,
    Membership,
    Notice,
    Outbox,
    Playbook,
    Quote,
    Requirement,
    Run,
    Tenant,
    Usage,
    User,
    WorkerHeartbeat,
)
from ..services import confirmations as confirmations_svc
from ..services import drafts as drafts_svc
from ..services import handoffs as handoffs_svc
from ..services import kb_service
from ..services import outbound as outbound_svc
from ..services import quotes as quotes_svc
from ..services.audit import audit
from ..services.common import (
    ACTIVE_QUOTE_STATUSES,
    build_quote_ctx,
    cancel_conversation_plans,
    load_active_evidence,
    supersede_quotes_for_conversation,
)
from ..services.inbound import receive_inbound
from ..services.metrics import metrics_summary
from ..telemetry.logging import get_trace_id, read_logs
from ..utils import iso, jhash, parse_iso, utcnow
from . import serializers as S
from .deps import (
    authenticate,
    get_confirmation,
    get_conv,
    get_ctx,
    get_decision,
    get_draft,
    get_handoff,
    get_knowledge_doc,
    get_outbox,
    get_playbook,
    get_quote,
    get_visible_conv_ids,
    require_demo,
    require_manager,
    require_staff,
)

router = APIRouter(prefix="/api/v1")


def ok(data: dict, status_code: int = 200) -> JSONResponse:
    body = dict(data)
    body["trace_id"] = get_trace_id()
    return JSONResponse(status_code=status_code, content=body)


def _run_idempotent(ctx, request: Request, auth, payload: Any, fn):
    key = request.headers.get("Idempotency-Key")
    if not key:
        status_code, data = fn()
        return ok(data, status_code)
    tenant_id = auth.membership.tenant_id
    scope = f"{request.method} {request.url.path}"
    req_hash = jhash({"scope": scope, "payload": payload})
    with ctx.db.session() as s:
        row = s.query(IdempotencyKey).filter_by(tenant_id=tenant_id, key=key).first()
        if row is not None:
            if row.request_hash != req_hash or row.scope != scope:
                raise ConflictError("Idempotency-Key 已被用于不同的请求载荷", code="IDEMPOTENCY_CONFLICT",
                                    next_action="use_new_idempotency_key")
            body = dict(row.response_body or {})
            body["trace_id"] = get_trace_id()
            body["idempotent_replay"] = True
            return JSONResponse(status_code=row.response_status, content=body)
    status_code, data = fn()
    if 200 <= status_code < 300:
        with ctx.db.tx() as s:
            try:
                s.add(IdempotencyKey(tenant_id=tenant_id, key=key, scope=scope, request_hash=req_hash,
                                     response_status=status_code, response_body=data))
            except IntegrityError:
                pass
    return ok(data, status_code)


def _body(payload: dict | None) -> dict:
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise AppError("请求体必须是 JSON 对象", code="INVALID_BODY", status=400)
    return payload


# ============================================================ demo / auth
@router.get("/demo/identities")
def demo_identities(request: Request):
    ctx = get_ctx(request)
    require_demo(request)
    with ctx.db.session() as db:
        rows = (
            db.query(Membership, User, Tenant)
            .join(User, User.id == Membership.user_id)
            .join(Tenant, Tenant.id == Membership.tenant_id)
            .filter(Membership.enabled == True, User.is_demo == True)  # noqa: E712
            .order_by(Tenant.slug, Membership.created_at)
            .all()
        )
        items = [{"alias": u.alias, "name": u.name, "role": m.role, "tenant": t.name, "tenant_slug": t.slug,
                  "can_confirm_stock": bool(m.can_confirm_stock), "team": m.team} for m, u, t in rows]
    return ok({"items": items, "demo": True})


@router.post("/demo/session")
def demo_session(request: Request, payload: dict = Body(...)):
    ctx = get_ctx(request)
    require_demo(request)
    data = _body(payload)
    alias = (data.get("alias") or "").strip()
    with ctx.db.tx() as db:
        user = db.query(User).filter(User.alias == alias, User.is_demo == True).first()  # noqa: E712
        if user is None:
            raise NotFoundError("演示身份不存在", code="DEMO_IDENTITY_NOT_FOUND")
        member = (
            db.query(Membership)
            .filter(Membership.user_id == user.id, Membership.enabled == True)  # noqa: E712
            .first()
        )
        if member is None:
            raise NotFoundError("演示身份未启用", code="DEMO_IDENTITY_DISABLED")
        tenant = db.get(Tenant, member.tenant_id)
        from ..db import bind_tenant

        bind_tenant(db, tenant.id)  # RLS: audit_events / auth_session writes need the tenant context
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        sess = AuthSession(token=token, user_id=user.id, tenant_id=tenant.id, csrf_token=csrf,
                           expires_at=utcnow() + timedelta(hours=24))
        db.add(sess)
        audit(db, tenant.id, user.id, "demo.session_created", "auth_session", None,
              after={"alias": alias, "role": member.role})
    body = {
        "token": token, "csrf_token": csrf, "demo": True,
        "user": {"id": user.id, "alias": user.alias, "name": user.name},
        "tenant": {"id": tenant.id, "name": tenant.name, "slug": tenant.slug},
        "role": member.role, "can_confirm_stock": bool(member.can_confirm_stock), "team": member.team,
    }
    body["trace_id"] = get_trace_id()
    resp = JSONResponse(content=body)
    resp.set_cookie("td_session", token, httponly=True, samesite="lax", max_age=86400, path="/")
    resp.set_cookie("td_csrf", csrf, httponly=False, samesite="lax", max_age=86400, path="/")
    return resp


@router.get("/me")
def me(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    info = {"user": {"id": auth.user.id, "alias": auth.user.alias, "name": auth.user.name},
            "tenant": {"id": auth.tenant.id, "name": auth.tenant.name, "slug": auth.tenant.slug},
            "role": auth.membership.role, "can_confirm_stock": bool(auth.membership.can_confirm_stock),
            "team": auth.membership.team, "csrf_token": auth.session.csrf_token,
            "model_mode": ctx.settings.model_mode, "channel_mode": ctx.settings.channel_mode,
            "app_env": ctx.settings.app_env, "approval_required": ctx.settings.approval_required,
            "demo": ctx.settings.is_demo}
    return ok(info)


# ============================================================ demo clock & adapters
@router.get("/demo/clock")
def demo_clock_get(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        now = ctx.clock.now(db)
    return ok({"clock": clock_info(ctx.clock, now), "demo": ctx.settings.is_demo})


@router.post("/demo/clock/advance")
def demo_clock_advance(request: Request, payload: dict = Body(...)):
    ctx = get_ctx(request)
    require_demo(request)
    auth = authenticate(request)
    data = _body(payload)
    seconds = data.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        raise AppError("seconds 必须为正整数", code="INVALID_SECONDS", status=400)
    if not hasattr(ctx.clock, "advance"):
        raise PreconditionError("当前时钟模式不支持推进", code="CLOCK_NOT_DEMO")
    with ctx.db.tx() as db:
        now = ctx.clock.advance(db, seconds)
        audit(db, auth.membership.tenant_id, auth.user.id, "demo.clock_advanced", "demo_clock", "1",
              reason=str(seconds), after={"now": iso(now), "seconds": seconds})
        return ok({"clock": clock_info(ctx.clock, now), "advanced_seconds": seconds})


@router.post("/demo/adapters/stock-mode")
def demo_stock_mode(request: Request, payload: dict = Body(...)):
    ctx = get_ctx(request)
    require_demo(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)
    mode = data.get("mode")
    if mode not in ("available", "out_of_stock", "unknown", "timeout", "unavailable"):
        raise AppError("mode 必须为 available|out_of_stock|unknown|timeout|unavailable", code="INVALID_MODE", status=400)
    with ctx.db.tx() as db:
        stock_adapter.set_stock_mode(db, auth.membership.tenant_id, mode)
        audit(db, auth.membership.tenant_id, auth.user.id, "demo.stock_mode_changed", "kv", "stock_mode",
              after={"mode": mode})
    return ok({"mode": mode})


# ============================================================ health
@router.get("/health/live")
def health_live():
    return {"status": "ok", "trace_id": get_trace_id()}


@router.get("/health/ready")
def health_ready(request: Request):
    ctx = get_ctx(request)
    checks: dict[str, Any] = {}
    ok_all = True
    try:
        with ctx.db.session() as db:
            from sqlalchemy import text

            db.execute(text("SELECT 1"))
            checks["database"] = "ok"
            tables = set(ctx.db.table_names())
            required = {"tenants", "conversations", "quotes", "jobs", "outbox", "alembic_version", "demo_clock"}
            missing = sorted(required - tables)
            checks["migrations"] = "ok" if not missing else f"missing_tables:{','.join(missing)}"
            if missing:
                ok_all = False
            hb = db.query(WorkerHeartbeat).order_by(WorkerHeartbeat.last_seen.desc()).first()
            if hb is None:
                checks["worker"] = "no_heartbeat"
            else:
                age = (utcnow() - hb.last_seen).total_seconds()
                checks["worker"] = "ok" if age <= 60 else f"stale({int(age)}s)"
            clock_now = ctx.clock.now(db)
            checks["clock"] = {"mode": ctx.clock.mode, "now": iso(clock_now)}
            checks["model_mode"] = ctx.settings.model_mode
    except Exception as exc:  # noqa: BLE001
        checks["database"] = f"error:{type(exc).__name__}"
        ok_all = False
    body = {"status": "ok" if ok_all else "unavailable", "checks": checks, "trace_id": get_trace_id()}
    return JSONResponse(status_code=200 if ok_all else 503, content=body)


# ============================================================ inbound & jobs
@router.post("/inbound")
def inbound(request: Request, payload: dict = Body(...)):
    ctx = get_ctx(request)
    require_demo(request)
    auth = authenticate(request)
    data = _body(payload)

    def run():
        with ctx.db.session() as db:
            from ..models import ChannelAccount

            acct = db.query(ChannelAccount).filter(ChannelAccount.account_key == data.get("channel_account")).first()
        if acct is None or acct.tenant_id != auth.membership.tenant_id:
            raise NotFoundError("渠道账号未绑定到当前租户", code="CHANNEL_ACCOUNT_NOT_FOUND")
        res = receive_inbound(ctx, data, actor_id=auth.user.id, trace_id=get_trace_id())
        return 202, res

    return _run_idempotent(ctx, request, auth, data, run)


@router.get("/jobs/{job_id}")
def get_job(request: Request, job_id: str):
    auth = authenticate(request)
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        job = db.get(Job, job_id)
        if job is None or job.tenant_id != auth.membership.tenant_id:
            raise NotFoundError("任务不存在")
        if job.conversation_id:
            get_conv(db, auth, job.conversation_id)
        out = S.job_dict(job)
        dec = (db.query(Decision).filter(Decision.job_id == job.id).order_by(Decision.created_at.desc()).first())
        if dec is not None:
            out["decision"] = {"id": dec.id, "final_action": dec.final_action, "reason_codes": dec.reason_codes,
                               "next_action": dec.final_action, "model_mode": dec.model_mode,
                               "model_name": dec.model_name, "trace_id": dec.trace_id,
                               "candidates": dec.candidates, "validation": dec.validation}
        next_steps = {
            "PENDING": "任务排队中，请等待 worker 处理。", "RUNNING": "任务处理中。",
            "DONE": "任务已完成，请刷新会话查看最新结果。", "FAILED": "任务失败，请查看 last_error 并人工重试/转人工。",
            "CANCELLED": "任务已取消（如客户拒联、新来信或接管）。",
        }
        out["next_step"] = next_steps.get(job.state, "")
    return ok(out)


# ============================================================ conversations
def _conv_filters(db, auth, query):
    from sqlalchemy import or_

    q = db.query(Conversation).filter(Conversation.tenant_id == auth.membership.tenant_id)
    if auth.membership.role == "salesperson":
        q = q.filter(or_(Conversation.owner_id == auth.user.id, Conversation.owner_id.is_(None)))
    elif auth.membership.role not in ("manager",):
        return None
    if query.get("stage"):
        q = q.filter(Conversation.stage == query["stage"].upper())
    if query.get("owner") == "me":
        q = q.filter(Conversation.owner_id == auth.user.id)
    elif query.get("owner") == "unassigned":
        q = q.filter(Conversation.owner_id.is_(None))
    elif query.get("owner"):
        q = q.filter(Conversation.owner_id == query["owner"])
    if query.get("priority") in ("high", "medium", "low"):
        q = q.filter(Conversation.priority_band == query["priority"])
    return q


@router.get("/conversations")
def list_conversations(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    if auth.membership.role not in ("salesperson", "manager"):
        raise ForbiddenError("当前身份无权查看会话列表", code="CONVERSATION_FORBIDDEN")
    query = dict(request.query_params)
    try:
        limit = max(1, min(100, int(query.get("limit", 20))))
        offset = max(0, int(query.get("cursor", 0)))
    except ValueError:
        raise AppError("limit/cursor 参数无效", code="INVALID_PAGINATION", status=400)
    flt = (query.get("filter") or "").lower()
    with ctx.db.session() as db:
        now = ctx.clock.now(db)
        q = _conv_filters(db, auth, query)
        convs = q.order_by(Conversation.last_inbound_at.desc()).all()
        # priority ordering: do_not_contact first, then high intent, then recent
        convs.sort(key=lambda c: (
            0 if (db.get(Contact, c.contact_id) and db.get(Contact, c.contact_id).do_not_contact) else 1,
            0 if c.priority_band == "high" else (1 if c.priority_band == "medium" else 2),
            -(c.last_inbound_at.timestamp() if c.last_inbound_at else 0),
        ))
        items = []
        for c in convs:
            contact = db.get(Contact, c.contact_id)
            s = S.conv_summary(db, c, now)
            if flt == "high_intent" and c.priority_band != "high":
                continue
            if flt == "pending_confirmation" and s["pending_confirmations"] == 0:
                continue
            if flt == "failed" and s["failed_jobs"] == 0:
                continue
            if flt == "do_not_contact" and not s["do_not_contact"]:
                continue
            if flt == "mine" and c.owner_id != auth.user.id:
                continue
            if flt == "unassigned" and c.owner_id is not None:
                continue
            items.append(s)
        total = len(items)
        page = items[offset:offset + limit]
        next_cursor = str(offset + limit) if offset + limit < total else None
    return ok({"items": page, "next_cursor": next_cursor, "total": total, "limit": limit})


@router.get("/conversations/{conv_id}")
def conversation_detail(request: Request, conv_id: str):
    auth = authenticate(request)
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        conv = get_conv(db, auth, conv_id)
        detail = S.conv_detail(ctx, db, conv)
    return ok(detail)


@router.patch("/conversations/{conv_id}/requirements")
def patch_requirements(request: Request, conv_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)
    field_name = data.get("field")
    reason = (data.get("reason") or "").strip()
    if not field_name or "value" not in data:
        raise AppError("field 与 value 必填", code="INVALID_CORRECTION", status=400)
    if not reason:
        raise AppError("人工更正必须填写理由", code="REASON_REQUIRED", status=400)
    with ctx.db.tx() as db:
        conv = get_conv(db, auth, conv_id)
        if data.get("expected_version") is not None and int(data["expected_version"]) != conv.version:
            raise StaleVersionError("会话已更新，请刷新后再更正。")
        now = ctx.clock.now(db)
        now_iso = iso(now)
        req = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
        fields = dict(req.fields) if req else {}
        conflicts = list(req.conflicts) if req else []
        signals = dict(req.signals) if req else {}
        active_evidence, _ = load_active_evidence(db, conv.id)
        try:
            new_fields, new_conflicts, ev = apply_manual_correction(
                fields, conflicts, active_evidence, field_name, data.get("value"), reason, auth.user.id, now_iso)
        except ValueError as exc:
            raise AppError(f"更正的值无效：{exc}", code="INVALID_CORRECTION_VALUE", status=400)
        rev_no = (req.revision if req else 0) + 1
        new_fp = fingerprint_of(new_fields, signals, new_conflicts)
        new_req = Requirement(tenant_id=conv.tenant_id, conversation_id=conv.id, revision=rev_no, fields=new_fields,
                              signals=signals, fingerprint=new_fp, missing=compute_missing(new_fields),
                              conflicts=new_conflicts, intent="manual_correction")
        db.add(new_req)
        db.flush()
        if ev is not None:
            db.add(FieldEvidence(
                id=ev["id"], tenant_id=conv.tenant_id, conversation_id=conv.id, revision=rev_no, field=ev["field"],
                raw_value=ev["raw_value"], normalized_value=ev["normalized_value"], message_id=None, span=None,
                status=ev["status"], op=ev["op"], supersedes_id=ev["supersedes_id"], locked=ev["locked"],
                locked_by=ev["locked_by"], confidence=ev["confidence"], reason=ev["reason"],
            ))
            if ev.get("supersedes_id"):
                old_row = db.get(FieldEvidence, ev["supersedes_id"])
                if old_row is not None and old_row.status in ("confirmed", "uncertain"):
                    old_row.status = "superseded"
        conv.current_revision_id = new_req.id

        affected = [k for k in ("sku", "quantity", "packaging", "destination_country", "discount_requested_bps",
                                "requested_date_text", "requested_incoterm", "capacity_ml", "color", "cartons")
                    if (fields or {}).get(k) != new_fields.get(k)]
        invalidated_conf = []
        if any(k in ("sku", "quantity", "packaging", "destination_country", "discount_requested_bps",
                     "requested_date_text", "requested_incoterm") for k in affected):
            for c in db.query(Confirmation).filter(Confirmation.conversation_id == conv.id,
                                                   Confirmation.status.in_(("PENDING", "APPROVED"))).all():
                c.status = "SUPERSEDED"
                c.revoked_at = now
                invalidated_conf.append(c.id)
        invalidated_quotes = []
        if affected:
            sups = supersede_quotes_for_conversation(db, conv, "REQUIREMENTS_MANUALLY_CORRECTED", get_trace_id())
            invalidated_quotes = [q.id for q in sups]
        cancelled = cancel_conversation_plans(
            db, conv, "REQUIREMENTS_MANUALLY_CORRECTED",
            cancel_draft_statuses={"PENDING_APPROVAL", "APPROVED"},
            draft_purposes={"clarification", "followup_1", "followup_2", "knowledge_answer", "quote_delivery"},
        )
        qctx = build_quote_ctx(db, conv.tenant_id, conv.id, new_fields, signals, new_conflicts, now)
        from ..domain.quote_policy import evaluate_quote

        preview = evaluate_quote(qctx, now)
        score = compute_score(new_fields, signals, new_conflicts, int((qctx.get("product") or {}).get("moq", 100)))
        qualified = not new_req.missing and not any(
            c.get("type") in ("quantity_ambiguous", "quantity_uncertain", "country_ambiguous") for c in new_conflicts)
        if conv.stage not in ("WON", "LOST", "HUMAN"):
            if qualified and conv.stage in ("NEW", "DISCOVERY"):
                conv.stage = "QUALIFIED"
            elif not qualified and conv.stage in ("NEW", "DISCOVERY"):
                conv.stage = "DISCOVERY"
        if conv.stage not in ("WON", "LOST", "QUOTED") or qualified:
            conv.next_action = preview["next_action"] if qualified else "review_clarification"
        conv.priority_score = score["total"]
        conv.priority_band = score["band"]
        conv.version = conv.version + 1
        conv.last_activity_at = now
        audit(db, conv.tenant_id, auth.user.id, "requirements.manually_corrected", "conversation", conv.id,
              reason=reason,
              before={"revision": req.revision if req else 0, "field": field_name,
                      "old_value": (fields or {}).get(field_name)},
              after={"revision": rev_no, "field": field_name, "new_value": new_fields.get(field_name),
                     "invalidated_quotes": invalidated_quotes, "invalidated_confirmations": invalidated_conf,
                     "cancelled_plans": cancelled},
              trace_id=get_trace_id())
        out = {
            "revision": rev_no, "fields": new_fields, "signals": signals, "missing": new_req.missing,
            "conflicts": new_conflicts, "invalidated_quotes": invalidated_quotes,
            "invalidated_confirmations": invalidated_conf, "cancelled_plans": cancelled,
            "conversation_version": conv.version, "quote_preview": preview,
        }
    return ok(out)


@router.post("/conversations/{conv_id}/takeover")
def takeover(request: Request, conv_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            conv = get_conv(db, auth, conv_id)
            handoffs_svc.takeover(ctx, db, conv, auth.membership, data.get("reason"), data.get("expected_version"),
                                  get_trace_id())
            return 200, {"conversation": S.conv_summary(db, conv), "control_mode": conv.control_mode}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/conversations/{conv_id}/release")
def release(request: Request, conv_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            conv = get_conv(db, auth, conv_id)
            res = handoffs_svc.release(ctx, db, conv, auth.membership, data.get("reason"),
                                       data.get("expected_version"), get_trace_id())
            conv = res["conversation"]
            return 200, {"conversation": S.conv_summary(db, conv), "control_mode": res["control_mode"],
                         "reevaluate_job_id": res["reevaluate_job_id"], "cancelled": res["cancelled"]}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/conversations/{conv_id}/quote-preview")
def quote_preview(request: Request, conv_id: str, payload: dict = Body(default={})):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)
    with ctx.db.session() as db:
        conv = get_conv(db, auth, conv_id)
        now = ctx.clock.now(db)
        req = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
        if req is None:
            raise PreconditionError("会话尚无需求版本", code="REQUIREMENTS_MISSING")
        if data.get("revision") is not None and int(data["revision"]) != req.revision:
            raise ConflictError("需求版本已变化，请刷新后重新预览。", code="STALE_REQUIREMENTS")
        fields = req.fields or {}
        qctx = build_quote_ctx(db, conv.tenant_id, conv.id, fields, req.signals or {}, req.conflicts or [], now)
        from ..domain.quote_policy import evaluate_quote

        preview = evaluate_quote(qctx, now)
        pb = qctx.get("price_book")
        out = {"conversation_id": conv.id, "revision": req.revision, "fields_fingerprint": req.fingerprint,
               "preview": preview, "policy": {
                   "version": pb["version"] if pb else None, "tiers": qctx.get("tiers", []),
                   "effective_from": iso(pb["effective_from"]) if pb else None,
                   "effective_to": iso(pb["effective_to"]) if pb else None,
                   "incoterm": pb["incoterm"] if pb else None, "incoterm_place": pb["incoterm_place"] if pb else None},
               "requirements": {"revision": req.revision, "fields": req.fields, "missing": req.missing,
                                "conflicts": req.conflicts}}
    return ok(out)


# ============================================================ confirmations
@router.post("/conversations/{conv_id}/confirmations")
def create_confirmation(request: Request, conv_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            conv = get_conv(db, auth, conv_id)
            conf = confirmations_svc.create_confirmation(ctx, db, conv, auth.user.id, data, get_trace_id())
            return 201, {"confirmation": S.confirmation_dict(conf, ctx.clock.now(db)), "conversation_version": conv.version}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/confirmations/{conf_id}/decide")
def decide_confirmation(request: Request, conf_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        rejection = None
        result = None
        with ctx.db.tx() as db:
            conf = get_confirmation(db, auth, conf_id)
            try:
                confirmations_svc.decide_confirmation(ctx, db, conf, auth.membership, data.get("decision"),
                                                      data.get("reason"), get_trace_id())
            except (PreconditionError, ConflictError) as exc:
                # expected business rejections persist their audit trail / status first, then surface the error
                if getattr(conf, "decision_reason", None) in (
                    "DISCOUNT_EXCEEDED", "EXPIRED_CONFIRMATION", "STALE_CONFIRMATION",
                    "SELF_APPROVAL_FORBIDDEN", "STOCK_NOT_AVAILABLE",
                ):
                    rejection = exc
                else:
                    raise
            result = S.confirmation_dict(conf, ctx.clock.now(db))
        if rejection is not None:
            raise rejection
        return 200, {"confirmation": result}

    return _run_idempotent(ctx, request, auth, data, run)


# ============================================================ quotes
@router.get("/quotes/{quote_id}")
def get_quote_route(request: Request, quote_id: str):
    auth = authenticate(request)
    ctx = get_ctx(request)
    require_staff(auth)
    with ctx.db.session() as db:
        q = get_quote(db, auth, quote_id)
        now = ctx.clock.now(db)
        return ok({"quote": S.quote_dict(q, now)})


@router.post("/conversations/{conv_id}/quotes")
def create_quote(request: Request, conv_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            conv = get_conv(db, auth, conv_id)
            q = quotes_svc.create_quote(ctx, db, conv, auth.user.id, revision=data.get("revision"),
                                        policy_version=data.get("policy_version"), trace_id=get_trace_id())
            now = ctx.clock.now(db)
            return 201, {"quote": S.quote_dict(q, now), "conversation_version": conv.version}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/quotes/{quote_id}/approve")
def approve_quote(request: Request, quote_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            q = get_quote(db, auth, quote_id)
            quotes_svc.approve_quote(ctx, db, q, auth.user.id, content_hash=data.get("content_hash"),
                                     expected_version=data.get("expected_version"), trace_id=get_trace_id())
            now = ctx.clock.now(db)
            return 200, {"quote": S.quote_dict(q, now)}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/quotes/{quote_id}/issue")
def issue_quote(request: Request, quote_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            q = get_quote(db, auth, quote_id)
            q, draft = quotes_svc.issue_quote(ctx, db, q, auth.user.id, expected_version=data.get("expected_version"),
                                              trace_id=get_trace_id())
            conv = db.get(Conversation, q.conversation_id)
            now = ctx.clock.now(db)
            return 200, {"quote": S.quote_dict(q, now), "draft": S.draft_dict(draft),
                         "conversation_version": conv.version}

    return _run_idempotent(ctx, request, auth, data, run)


# ============================================================ drafts
@router.patch("/drafts/{draft_id}")
def patch_draft(request: Request, draft_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)
    with ctx.db.tx() as db:
        draft = get_draft(db, auth, draft_id)
        if draft.status == "QUEUED" or draft.status == "SENT":
            raise ConflictError("已进入投递流程的草稿不可编辑", code="DRAFT_NOT_EDITABLE")
        drafts_svc.patch_draft(ctx, db, draft, content=data.get("content", ""),
                               expected_version=int(data.get("expected_version", draft.version)),
                               actor_id=auth.user.id, reason=data.get("reason"), trace_id=get_trace_id())
        out = S.draft_dict(draft)
    return ok(out)


@router.post("/drafts/{draft_id}/approve")
def approve_draft(request: Request, draft_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            draft = get_draft(db, auth, draft_id)
            drafts_svc.approve_draft(ctx, db, draft, content_hash=data.get("content_hash", ""), actor_id=auth.user.id,
                                     reason=data.get("reason"), trace_id=get_trace_id(),
                                     expected_version=data.get("expected_version"))
            return 200, {"draft": S.draft_dict(draft)}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/drafts/{draft_id}/dispatch")
def dispatch_draft(request: Request, draft_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        import time as _time

        from sqlalchemy.exc import IntegrityError, OperationalError

        last_exc = None
        for attempt in range(5):
            try:
                with ctx.db.tx() as db:
                    draft = get_draft(db, auth, draft_id)
                    conv = db.get(Conversation, draft.conversation_id)
                    if conv.control_mode == "HUMAN" and conv.owner_id != auth.user.id:
                        raise ForbiddenError("人工接管模式下仅当前接管人可投递", code="HUMAN_OWNER_ONLY",
                                             next_action="takeover_first")
                    ob, duplicate = drafts_svc.dispatch_draft(
                        ctx, db, draft, content_hash=data.get("content_hash"), actor_id=auth.user.id,
                        trace_id=get_trace_id(), sink_mode=data.get("simulate"),
                        expected_version=data.get("expected_version"))
                    job = db.query(Job).filter(Job.dedupe_key == f"deliver:{ob.id}").first()
                    return (200 if duplicate else 202), {
                        "outbox": S.outbox_dict(ob), "draft": S.draft_dict(draft), "duplicate": duplicate,
                        "job_id": job.id if job else None,
                    }
            except (IntegrityError, OperationalError) as exc:
                # double-click / concurrent dispatch race: the other request won the unique key; retry reads QUEUED
                last_exc = exc
                _time.sleep(0.03 * (attempt + 1))
        raise AppError("投递请求并发冲突，请重试查看结果", code="DISPATCH_CONFLICT", status=409, retryable=True,
                       next_action="reload_draft")

    return _run_idempotent(ctx, request, auth, data, run)


# ============================================================ handoffs
@router.get("/handoffs")
def list_handoffs(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    require_staff(auth)
    query = dict(request.query_params)
    status = (query.get("status") or "OPEN").upper()
    try:
        limit = max(1, min(100, int(query.get("limit", 20))))
        offset = max(0, int(query.get("cursor", 0)))
    except ValueError:
        raise AppError("limit/cursor 参数无效", code="INVALID_PAGINATION", status=400)
    with ctx.db.session() as db:
        vis = set(get_visible_conv_ids(db, auth))
        q = db.query(Handoff).filter(Handoff.tenant_id == auth.membership.tenant_id)
        if status != "ALL":
            q = q.filter(Handoff.status == status)
        rows = [h for h in q.order_by(Handoff.created_at.desc()).all() if h.conversation_id in vis]
        rows.sort(key=lambda h: (0 if h.status == "OPEN" else 1, 0 if h.priority == "high" else 1,
                                 -(h.due_at.timestamp() if h.due_at else 0)))
        total = len(rows)
        items = [S.handoff_dict(db, h) for h in rows[offset:offset + limit]]
        next_cursor = str(offset + limit) if offset + limit < total else None
    return ok({"items": items, "next_cursor": next_cursor, "total": total})


@router.post("/handoffs/{handoff_id}/close")
def close_handoff(request: Request, handoff_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            ho = get_handoff(db, auth, handoff_id)
            handoffs_svc.close_handoff(ctx, db, ho, auth.membership, data.get("resolution", "closed"),
                                       data.get("reason"), get_trace_id())
            return 200, {"handoff": S.handoff_dict(db, ho)}

    return _run_idempotent(ctx, request, auth, data, run)


@router.post("/handoffs/{handoff_id}/assign")
def assign_handoff(request: Request, handoff_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_manager(auth)
    data = _body(payload)

    def run():
        with ctx.db.tx() as db:
            ho = get_handoff(db, auth, handoff_id)
            owner_id = data.get("owner_id")
            if owner_id:
                member = db.query(Membership).filter(
                    Membership.tenant_id == auth.membership.tenant_id, Membership.user_id == owner_id,
                    Membership.enabled == True, Membership.role.in_(("salesperson", "manager"))).first()  # noqa: E712
                if member is None:
                    raise AppError("负责人必须是本租户启用的业务员或经理", code="INVALID_OWNER", status=400)
            handoffs_svc.assign_handoff(ctx, db, ho, owner_id, auth.user.id, data.get("reason"), get_trace_id())
            return 200, {"handoff": S.handoff_dict(db, ho)}

    return _run_idempotent(ctx, request, auth, data, run)


# ============================================================ outbox
@router.get("/outbox")
def list_outbox(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    require_staff(auth)
    query = dict(request.query_params)
    try:
        limit = max(1, min(100, int(query.get("limit", 20))))
        offset = max(0, int(query.get("cursor", 0)))
    except ValueError:
        raise AppError("limit/cursor 参数无效", code="INVALID_PAGINATION", status=400)
    with ctx.db.session() as db:
        vis = set(get_visible_conv_ids(db, auth))
        q = db.query(Outbox).filter(Outbox.tenant_id == auth.membership.tenant_id)
        if query.get("status"):
            q = q.filter(Outbox.status == query["status"].upper())
        rows = [o for o in q.order_by(Outbox.created_at.desc()).all() if o.conversation_id in vis]
        total = len(rows)
        items = [S.outbox_dict(o) for o in rows[offset:offset + limit]]
        next_cursor = str(offset + limit) if offset + limit < total else None
    return ok({"items": items, "next_cursor": next_cursor, "total": total})


@router.post("/outbox/{outbox_id}/reconcile")
def reconcile_outbox(request: Request, outbox_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)
    reason = (data.get("reason") or "").strip()
    if not reason:
        raise AppError("对账必须填写原因", code="REASON_REQUIRED", status=400)
    with ctx.db.tx() as db:
        ob = get_outbox(db, auth, outbox_id)
        res = outbound_svc.manual_reconcile_outbox(ctx, db, ob, auth.user.id, reason, get_trace_id())
        return ok({"result": res, "outbox": S.outbox_dict(ob)})


# ============================================================ knowledge & playbooks
def _knowledge_dict(d: KnowledgeDoc) -> dict:
    return {"id": d.id, "doc_key": d.doc_key, "title": d.title, "body": d.body, "sku": d.sku,
            "language": d.language, "disclosure_level": d.disclosure_level, "status": d.status,
            "version": d.version, "reviewer": d.reviewer, "review_note": d.review_note,
            "effective_from": iso(d.effective_from), "effective_to": iso(d.effective_to),
            "source": d.source, "kind": d.kind, "created_by": d.created_by,
            "created_at": iso(d.created_at), "updated_at": iso(d.updated_at)}


def _playbook_dict(p: Playbook) -> dict:
    return {"id": p.id, "title": p.title, "scenario": p.scenario, "stage": p.stage,
            "suggested_reply": p.suggested_reply, "prohibited": p.prohibited, "evidence": p.evidence,
            "language": p.language, "status": p.status, "version": p.version, "reviewer": p.reviewer,
            "review_note": p.review_note, "submitted_by": p.submitted_by,
            "created_at": iso(p.created_at), "updated_at": iso(p.updated_at)}


@router.get("/knowledge")
def list_knowledge(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    role = auth.membership.role
    with ctx.db.session() as db:
        q = db.query(KnowledgeDoc).filter(KnowledgeDoc.tenant_id == auth.membership.tenant_id)
        if role not in ("knowledge_editor", "manager"):
            q = q.filter(KnowledgeDoc.status == "PUBLISHED", KnowledgeDoc.disclosure_level == "public")
        rows = q.order_by(KnowledgeDoc.doc_key, KnowledgeDoc.version.desc()).all()
        items = [_knowledge_dict(d) for d in rows]
        if role == "tenant_admin":
            items = [{**it, "body": "[masked for tenant admin]"} for it in items]
    return ok({"items": items})


@router.post("/knowledge")
def create_knowledge(request: Request, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    data = _body(payload)
    with ctx.db.tx() as db:
        doc = kb_service.create_knowledge_doc(ctx, db, auth.membership, data, get_trace_id())
        out = _knowledge_dict(doc)
    return ok(out, 201)


@router.post("/knowledge/{doc_id}/publish")
def publish_knowledge(request: Request, doc_id: str, payload: dict = Body(default={})):
    ctx = get_ctx(request)
    auth = authenticate(request)
    data = _body(payload)
    with ctx.db.tx() as db:
        doc = get_knowledge_doc(db, auth, doc_id)
        kb_service.publish_knowledge_doc(ctx, db, doc, auth.membership, data.get("note"),
                                         data.get("expected_version"), get_trace_id())
        out = _knowledge_dict(doc)
    return ok(out)


@router.post("/knowledge/{doc_id}/retire")
def retire_knowledge(request: Request, doc_id: str, payload: dict = Body(default={})):
    ctx = get_ctx(request)
    auth = authenticate(request)
    data = _body(payload)
    with ctx.db.tx() as db:
        doc = get_knowledge_doc(db, auth, doc_id)
        kb_service.retire_knowledge_doc(ctx, db, doc, auth.membership, data.get("note"), get_trace_id())
        out = _knowledge_dict(doc)
    return ok(out)


@router.get("/playbooks")
def list_playbooks(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    role = auth.membership.role
    with ctx.db.session() as db:
        q = db.query(Playbook).filter(Playbook.tenant_id == auth.membership.tenant_id)
        if role == "salesperson":
            q = q.filter(Playbook.status == "PUBLISHED")
        rows = q.order_by(Playbook.title, Playbook.version.desc()).all()
        items = [_playbook_dict(p) for p in rows]
    return ok({"items": items})


@router.post("/playbooks")
def create_playbook(request: Request, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    data = _body(payload)
    with ctx.db.tx() as db:
        pb = kb_service.create_playbook(ctx, db, auth.membership, data, get_trace_id())
        out = _playbook_dict(pb)
    return ok(out, 201)


@router.post("/playbooks/{pb_id}/publish")
def publish_playbook(request: Request, pb_id: str, payload: dict = Body(default={})):
    ctx = get_ctx(request)
    auth = authenticate(request)
    data = _body(payload)
    with ctx.db.tx() as db:
        pb = get_playbook(db, auth, pb_id)
        kb_service.publish_playbook(ctx, db, pb, auth.membership, data.get("note"), data.get("expected_version"),
                                    get_trace_id())
        out = _playbook_dict(pb)
    return ok(out)


@router.post("/playbooks/{pb_id}/withdraw")
def withdraw_playbook(request: Request, pb_id: str, payload: dict = Body(default={})):
    ctx = get_ctx(request)
    auth = authenticate(request)
    data = _body(payload)
    with ctx.db.tx() as db:
        pb = get_playbook(db, auth, pb_id)
        kb_service.withdraw_playbook(ctx, db, pb, auth.membership, data.get("note"), get_trace_id())
        out = _playbook_dict(pb)
    return ok(out)


# ============================================================ decisions feedback
@router.post("/decisions/{decision_id}/feedback")
def decision_feedback(request: Request, decision_id: str, payload: dict = Body(...)):
    ctx = get_ctx(request)
    auth = authenticate(request)
    require_staff(auth)
    data = _body(payload)
    label = (data.get("label") or "").strip()
    if not label or len(label) > 60:
        raise AppError("label 必填且不超过 60 字符", code="INVALID_FEEDBACK", status=400)
    with ctx.db.tx() as db:
        dec = get_decision(db, auth, decision_id)
        fb = Feedback(tenant_id=auth.membership.tenant_id, decision_id=dec.id, actor_id=auth.user.id,
                      label=label, correction=data.get("correction"), note=data.get("note"))
        db.add(fb)
        db.flush()
        # keep an audit trail of draft differences the agent can learn from
        draft_changes = data.get("correction")
        audit(db, auth.membership.tenant_id, auth.user.id, "decision.feedback", "decision", dec.id, reason=label,
              after={"label": label, "correction": draft_changes, "note": data.get("note")},
              trace_id=get_trace_id())
        out = {"id": fb.id, "decision_id": fb.decision_id, "label": fb.label, "correction": fb.correction,
               "note": fb.note, "created_at": iso(fb.created_at)}
    return ok(out, 201)


# ============================================================ metrics / audit / traces
@router.get("/metrics/summary")
def metrics(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    query = dict(request.query_params)
    with ctx.db.session() as db:
        now = ctx.clock.now(db)
        try:
            if query.get("since"):
                since = parse_iso(query["since"])
                until = parse_iso(query["until"]) if query.get("until") else now
            else:
                hours = max(1, min(24 * 90, int(query.get("hours", 24 * 14))))
                since = now - timedelta(hours=hours)
                until = now
        except Exception:
            raise AppError("since/until 必须为 ISO 8601", code="INVALID_WINDOW", status=400)
        data = metrics_summary(db, auth.membership.tenant_id, since, until)
    return ok(data)


@router.get("/audit")
def list_audit(request: Request):
    auth = authenticate(request)
    ctx = get_ctx(request)
    if auth.membership.role not in ("manager", "tenant_admin"):
        raise ForbiddenError("仅授权管理人员可查看审计记录", code="AUDIT_FORBIDDEN")
    query = dict(request.query_params)
    try:
        limit = max(1, min(100, int(query.get("limit", 20))))
        offset = max(0, int(query.get("cursor", 0)))
    except ValueError:
        raise AppError("limit/cursor 参数无效", code="INVALID_PAGINATION", status=400)
    with ctx.db.session() as db:
        q = db.query(AuditEvent).filter(AuditEvent.tenant_id == auth.membership.tenant_id)
        if query.get("action"):
            q = q.filter(AuditEvent.action == query["action"])
        if query.get("object_id"):
            q = q.filter(AuditEvent.object_id == query["object_id"])
        total = q.count()
        rows = q.order_by(AuditEvent.created_at.desc()).offset(offset).limit(limit).all()
        items = [S.audit_dict(a) for a in rows]
        next_cursor = str(offset + limit) if offset + limit < total else None
    return ok({"items": items, "next_cursor": next_cursor, "total": total})


@router.get("/traces/{trace_id}")
def get_trace(request: Request, trace_id: str):
    auth = authenticate(request)
    ctx = get_ctx(request)
    if auth.membership.role not in ("manager", "tenant_admin"):
        raise ForbiddenError("仅授权管理人员可按 trace 排查", code="TRACE_FORBIDDEN")
    with ctx.db.session() as db:
        decisions = db.query(Decision).filter(Decision.tenant_id == auth.membership.tenant_id,
                                              Decision.trace_id == trace_id).all()
        audits = db.query(AuditEvent).filter(AuditEvent.tenant_id == auth.membership.tenant_id,
                                             AuditEvent.trace_id == trace_id).order_by(AuditEvent.created_at).all()
        jobs_q = db.query(Job).filter(Job.tenant_id == auth.membership.tenant_id)
        runs = db.query(Run).filter(Run.tenant_id == auth.membership.tenant_id, Run.trace_id == trace_id).all()
        runs_out = [{"id": r.id, "job_id": r.job_id, "model_mode": r.model_mode, "model_name": r.model_name,
                     "status": r.status, "calls": r.calls, "input_tokens": r.input_tokens,
                     "output_tokens": r.output_tokens, "cost_micros": r.cost_micros,
                     "cost_source": r.cost_source, "duration_ms": r.duration_ms, "error": r.error,
                     "created_at": iso(r.created_at)} for r in runs]
        tenant_ref = auth.membership.tenant_id[:8]
        logs = [l for l in read_logs(trace_id) if l.get("tenant_ref") == tenant_ref]
        return ok({
            "trace_id": trace_id,
            "decisions": [S.decision_dict(db, d) for d in decisions],
            "audit": [S.audit_dict(a) for a in audits],
            "runs": runs_out,
            "logs": logs,
        })


# ============================================================ CSV export (formula-injection safe)
@router.get("/export/conversations.csv")
def export_conversations_csv(request: Request):
    import csv
    import io

    from fastapi.responses import Response

    auth = authenticate(request)
    ctx = get_ctx(request)
    require_staff(auth)

    def safe_cell(value) -> str:
        s = "" if value is None else str(value)
        # strip leading whitespace control chars; neutralise spreadsheet formula prefixes
        stripped = s.lstrip(" \t\r\n")
        if stripped[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + s
        return s

    with ctx.db.session() as db:
        vis = set(get_visible_conv_ids(db, auth))
        convs = db.query(Conversation).filter(Conversation.tenant_id == auth.membership.tenant_id).all()
        rows = []
        for c in convs:
            if c.id not in vis:
                continue
            contact = db.get(Contact, c.contact_id)
            owner = db.get(User, c.owner_id) if c.owner_id else None
            rev = db.get(Requirement, c.current_revision_id) if c.current_revision_id else None
            rows.append({
                "conversation_id": c.id,
                "contact_name": contact.name if contact else "",
                "contact_ref": contact.external_contact_id if contact else "",
                "language": contact.language if contact else "",
                "stage": c.stage,
                "control_mode": c.control_mode,
                "priority_score": c.priority_score,
                "owner": owner.alias if owner else "",
                "requirements_revision": rev.revision if rev else 0,
                "missing": ",".join((rev.missing if rev else []) or []),
                "next_action": c.next_action,
                "do_not_contact": bool(contact and contact.do_not_contact),
                "last_inbound_at": iso(c.last_inbound_at) or "",
                "created_at": iso(c.created_at) or "",
            })
        buf = io.StringIO()
        fields = list(rows[0].keys()) if rows else ["conversation_id", "contact_name", "contact_ref", "language", "stage",
                                                    "control_mode", "priority_score", "owner", "requirements_revision",
                                                    "missing", "next_action", "do_not_contact", "last_inbound_at", "created_at"]
        writer = csv.DictWriter(buf, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: safe_cell(v) for k, v in r.items()})
        audit(db, auth.membership.tenant_id, auth.user.id, "export.conversations_csv", "conversation", None,
              after={"rows": len(rows)}, trace_id=get_trace_id())
        db.commit()
    data = buf.getvalue()
    return Response(content=data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="trade_conversations.csv"',
                             "X-Trace-Id": get_trace_id() or ""})
