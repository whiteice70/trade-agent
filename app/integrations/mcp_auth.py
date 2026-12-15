"""Signed tenant capability tokens for the read-only MCP bridge (HS256, short TTL)."""
from __future__ import annotations

import time

import jwt

SCOPE = "mcp:readonly"


def make_tenant_token(secret: str, tenant_id: str, ttl_seconds: int = 60, subject: str = "trade-agent") -> str:
    if not secret:
        raise ValueError("MCP tenant token secret not configured")
    now = int(time.time())
    return jwt.encode({"tid": tenant_id, "scope": SCOPE, "sub": subject, "iat": now, "exp": now + ttl_seconds},
                      secret, algorithm="HS256")


def verify_tenant_token(secret: str, token: str) -> str:
    if not secret:
        raise ValueError("unauthorized: mcp secret not configured")
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["tid", "exp", "scope"]})
    except jwt.ExpiredSignatureError as exc:
        raise ValueError("unauthorized: token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise ValueError("unauthorized: invalid token") from exc
    if claims.get("scope") != SCOPE or not claims.get("tid"):
        raise ValueError("unauthorized: scope not allowed")
    return str(claims["tid"])
