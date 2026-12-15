"""OIDC login/callback/logout/back-channel routes (browser session cookies, CSRF, rotation)."""
from __future__ import annotations

import secrets
import time
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func

from ..errors import AppError, AuthError, ForbiddenError
from ..models import IdentityLink, Membership, Tenant, User
from ..security import sessions as ws
from ..security.oidc import OidcClient, OidcError, pkce_pair
from ..services.audit import audit
from ..utils import iso, utcnow
from .auth_deps import get_ctx

auth_router = APIRouter()


def _safe_next(value: str | None) -> str:
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    return value[:300]


def _oidc_client(ctx) -> OidcClient:
    client = getattr(ctx, "oidc_client", None)
    if client is None:
        client = OidcClient(ctx.settings)
        ctx.oidc_client = client
    return client


@auth_router.get("/auth/login")
def oidc_login(request: Request, next: str = "/"):
    ctx = get_ctx(request)
    if ctx.settings.auth_mode != "oidc":
        return RedirectResponse("/", status_code=302)
    client = _oidc_client(ctx)
    verifier, challenge = pkce_pair()
    tx = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": verifier,
          "next": _safe_next(next), "ts": int(time.time())}
    try:
        url = client.authorize_url(tx["state"], tx["nonce"], challenge)
    except OidcError as exc:
        raise AppError(f"身份提供商不可用：{exc}", code=exc.code, status=503, retryable=True,
                       next_action="check_oidc") from exc
    response = RedirectResponse(url, status_code=302)
    response.set_cookie(ws.TX_COOKIE, ws.encode_tx(ctx.settings, tx), max_age=600, httponly=True,
                        secure=ctx.settings.cookie_secure, samesite="lax", path="/")
    return response


@auth_router.get("/auth/oidc/callback")
def oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    ctx = get_ctx(request)
    if ctx.settings.auth_mode != "oidc":
        raise AppError("OIDC 未启用", code="OIDC_DISABLED", status=404)
    if error:
        raise AuthError(f"身份提供商返回错误：{error}", code="OIDC_PROVIDER_ERROR", next_action="login")
    tx = ws.decode_tx(ctx.settings, request.cookies.get(ws.TX_COOKIE))
    if not tx or not state or not secrets.compare_digest(str(tx.get("state")), state):
        raise AuthError("登录请求状态校验失败，请重新登录", code="OIDC_STATE_INVALID", next_action="login")
    if int(time.time()) - int(tx.get("ts", 0)) > 600:
        raise AuthError("登录请求已过期，请重新登录", code="OIDC_STATE_EXPIRED", next_action="login")
    client = _oidc_client(ctx)
    try:
        tokens = client.exchange_code(code, tx["verifier"])
        claims = client.validate_id_token(tokens["id_token"], tx["nonce"])
    except OidcError as exc:
        raise AuthError(f"登录校验失败：{exc}", code=exc.code, next_action="login") from exc

    issuer = claims["iss"].rstrip("/")
    subject = str(claims["sub"])
    email = (claims.get("email") or "").strip().lower()
    now = utcnow()
    next_path = _safe_next(tx.get("next"))
    with ctx.db.tx() as db:
        link = (db.query(IdentityLink)
                .filter(IdentityLink.issuer == issuer, IdentityLink.subject == subject).first())
        if link is not None and link.revoked_at is not None:
            raise ForbiddenError("该企业身份绑定已被撤销，请联系管理员重新绑定", code="IDENTITY_LINK_REVOKED",
                                 next_action="contact_admin")
        user = db.get(User, link.user_id) if link is not None else None
        if link is None:
            if not ctx.settings.oidc_jit_provisioning or not claims.get("email_verified"):
                raise ForbiddenError("身份未绑定企业成员，请联系管理员", code="IDENTITY_NOT_LINKED",
                                     next_action="contact_admin")
            domains = {d.strip().lower() for d in ctx.settings.oidc_allowed_domains.split(",") if d.strip()}
            if domains and email.rsplit("@", 1)[-1] not in domains:
                raise ForbiddenError("邮箱域名不在允许范围内，无法自动绑定", code="IDENTITY_DOMAIN_FORBIDDEN",
                                     next_action="contact_admin")
            matches = db.query(User).filter(func.lower(User.email) == email).all() if email else []
            if len(matches) != 1:
                raise ForbiddenError("未找到唯一对应的企业成员，请联系管理员", code="IDENTITY_NOT_LINKED",
                                     next_action="contact_admin")
            user = matches[0]
            link = IdentityLink(issuer=issuer, subject=subject, user_id=user.id, email=email,
                                email_verified=bool(claims.get("email_verified")))
            db.add(link)
            db.flush()
        if user is None:
            raise ForbiddenError("身份对应成员不存在", code="IDENTITY_NOT_LINKED", next_action="contact_admin")
        member = (db.query(Membership)
                  .filter(Membership.user_id == user.id, Membership.enabled == True)  # noqa: E712
                  .order_by(Membership.created_at).first())
        if member is None:
            raise ForbiddenError("成员没有启用的租户权限", code="MEMBERSHIP_DISABLED", next_action="contact_admin")
        tenant = db.get(Tenant, member.tenant_id)
        if tenant is None:
            raise ForbiddenError("租户不存在", code="TENANT_NOT_FOUND", next_action="contact_admin")
        from ..db import bind_tenant

        bind_tenant(db, tenant.id)  # RLS: audit_events needs the tenant context
        sess, raw = ws.create_web_session(
            db, ctx.settings, user_id=user.id, tenant_id=tenant.id, membership_id=member.id,
            auth_method="oidc", idp_sid=claims.get("sid"),
            user_agent=request.headers.get("User-Agent"), ip=request.client.host if request.client else None, now=now,
        )
        link.last_login_at = now
        audit(db, tenant.id, user.id, "auth.login", "web_session", sess.id, after={
            "issuer": issuer, "subject": subject, "role": member.role, "method": "oidc"}, trace_id=getattr(request.state, "trace_id", None))
    response = RedirectResponse(next_path, status_code=302)
    ws.set_session_cookie(response, ctx.settings, raw)
    response.delete_cookie(ws.TX_COOKIE, path="/")
    response.headers["Cache-Control"] = "no-store"
    return response


@auth_router.post("/auth/logout")
def logout(request: Request):
    from ..api.deps import authenticate

    ctx = get_ctx(request)
    auth = authenticate(request)
    with ctx.db.tx() as db:
        if auth.web_session is not None:
            row = db.get(ws.WebSession, auth.web_session.id)
            if row is not None:
                ws.revoke_session(db, row, "user_logout")
        audit(db, auth.membership.tenant_id, auth.user.id, "auth.logout", "web_session", auth.web_session.id if auth.web_session else None,
              trace_id=getattr(request.state, "trace_id", None))
    response = JSONResponse({"ok": True})
    ws.clear_session_cookie(response, ctx.settings)
    if ctx.settings.auth_mode == "oidc" and auth.method == "oidc":
        try:
            end_url = _oidc_client(ctx).end_session_url(str(request.base_url).rstrip("/") + "/", None)
            if end_url:
                response.headers["X-Post-Logout-Redirect"] = end_url
        except OidcError:
            pass
    return response


@auth_router.post("/auth/oidc/backchannel-logout")
def backchannel_logout(request: Request, logout_token: str = Form("")):
    ctx = get_ctx(request)
    if not logout_token:
        raise AppError("缺少 logout_token", code="INVALID_REQUEST", status=400)
    client = _oidc_client(ctx)
    try:
        claims = client.verify_logout_token(logout_token)
    except OidcError as exc:
        raise AuthError(f"logout token 校验失败：{exc}", code=exc.code) from exc
    sid = claims.get("sid")
    revoked = 0
    with ctx.db.tx() as db:
        tenants = []
        if sid:
            tenants = [r[0] for r in db.query(ws.WebSession.tenant_id)
                       .filter(ws.WebSession.idp_sid == str(sid), ws.WebSession.revoked_at.is_(None)).distinct().all()]
            revoked = ws.revoke_sessions_by_sid(db, str(sid), "idp_backchannel_logout")
        if tenants:
            from ..db import bind_tenant

            for tid in tenants:
                bind_tenant(db, tid)
                audit(db, tid, None, "auth.backchannel_logout", "idp_session", str(sid),
                      after={"revoked_sessions": revoked}, trace_id=getattr(request.state, "trace_id", None))
    return {"ok": True, "revoked_sessions": revoked}
