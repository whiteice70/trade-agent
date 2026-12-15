"""Server-side web sessions, cookie helpers, CSRF tokens and OIDC transaction cookies."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..config import Settings
from ..models import Membership, WebSession
from ..utils import utcnow

SESSION_COOKIE = "td_sid"
TX_COOKIE = "td_oidc_tx"


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def create_web_session(db: Session, settings: Settings, *, user_id: str, tenant_id: str, membership_id: str,
                       auth_method: str = "oidc", idp_sid: str | None = None, user_agent: str | None = None,
                       ip: str | None = None, now: datetime | None = None) -> tuple[WebSession, str]:
    now = now or utcnow()
    raw = new_token()
    sess = WebSession(
        token_hash=hash_token(raw), user_id=user_id, tenant_id=tenant_id, membership_id=membership_id,
        csrf_token=secrets.token_urlsafe(24), auth_method=auth_method, idp_sid=idp_sid,
        created_at=now, expires_at=now + timedelta(seconds=settings.session_ttl_seconds),
        last_seen_at=now,
        user_agent_hash=hashlib.sha256((user_agent or "").encode()).hexdigest() if user_agent else None,
        ip_hash=hashlib.sha256((ip or "").encode()).hexdigest() if ip else None,
    )
    db.add(sess)
    db.flush()
    return sess, raw


def find_active_session(db: Session, raw_token: str, now: datetime | None = None) -> WebSession | None:
    if not raw_token:
        return None
    now = now or utcnow()
    sess = db.query(WebSession).filter(WebSession.token_hash == hash_token(raw_token)).first()
    if sess is None:
        return None
    if sess.revoked_at is not None or sess.expires_at <= now:
        return None
    return sess


def rotate_session_token(db: Session, sess: WebSession, now: datetime | None = None) -> str:
    """Rotate the cookie token in place; the previous token stops working immediately."""
    now = now or utcnow()
    raw = new_token()
    sess.rotated_from = sess.token_hash[:32]
    sess.token_hash = hash_token(raw)
    sess.rotated_at = now
    sess.expires_at = now + timedelta(seconds=8 * 3600)
    db.flush()
    return raw


def revoke_session(db: Session, sess: WebSession, reason: str, now: datetime | None = None) -> None:
    if sess.revoked_at is None:
        sess.revoked_at = now or utcnow()
        sess.revoke_reason = reason[:120]
        db.flush()


def revoke_sessions_for_user(db: Session, tenant_id: str, user_id: str, reason: str,
                             now: datetime | None = None) -> int:
    now = now or utcnow()
    rows = (db.query(WebSession).filter(WebSession.tenant_id == tenant_id, WebSession.user_id == user_id,
                                        WebSession.revoked_at.is_(None)).all())
    for s in rows:
        s.revoked_at = now
        s.revoke_reason = reason[:120]
    db.flush()
    return len(rows)


def revoke_sessions_by_sid(db: Session, idp_sid: str, reason: str = "idp_backchannel_logout") -> int:
    rows = db.query(WebSession).filter(WebSession.idp_sid == idp_sid, WebSession.revoked_at.is_(None)).all()
    now = utcnow()
    for s in rows:
        s.revoked_at = now
        s.revoke_reason = reason
    return len(rows)


def revoke_sessions_for_membership(db: Session, tenant_id: str, membership_id: str, reason: str) -> int:
    rows = (db.query(WebSession).filter(WebSession.tenant_id == tenant_id, WebSession.membership_id == membership_id,
                                        WebSession.revoked_at.is_(None)).all())
    now = utcnow()
    for s in rows:
        s.revoked_at = now
        s.revoke_reason = reason[:120]
    return len(rows)


def membership_is_active(db: Session, sess: WebSession) -> bool:
    m = db.get(Membership, sess.membership_id)
    return bool(m and m.enabled and m.tenant_id == sess.tenant_id and m.user_id == sess.user_id)


# ------------------------------------------------------------------ cookie helpers
def set_session_cookie(response, settings: Settings, raw_token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, raw_token, max_age=settings.session_ttl_seconds, httponly=True,
        secure=settings.cookie_secure, samesite="lax", path="/", domain=settings.cookie_domain or None,
    )


def clear_session_cookie(response, settings: Settings) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", domain=settings.cookie_domain or None)


def _tx_key(settings: Settings) -> bytes:
    secret = settings.oidc_client_secret or "demo-oidc-tx-secret-not-for-production"
    return hashlib.sha256(("oidc-tx:" + secret).encode("utf-8")).digest()


def encode_tx(settings: Settings, payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    sig = hmac.new(_tx_key(settings), b64.encode(), hashlib.sha256).hexdigest()[:32]
    return b64 + "." + sig


def decode_tx(settings: Settings, value: str | None) -> dict | None:
    if not value or "." not in value:
        return None
    b64, sig = value.rsplit(".", 1)
    expect = hmac.new(_tx_key(settings), b64.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        pad = "=" * (-len(b64) % 4)
        return json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
