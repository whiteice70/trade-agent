"""Local OIDC test double (authorization code + PKCE, JWKS, back-channel logout).

This is NOT an enterprise IdP. It exists so the OIDC login, token validation, session, logout and
revocation flows can be exercised end-to-end without real credentials. Run standalone:
    uvicorn app.v2.oidc_stub:app --host 127.0.0.1 --port 58080
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import time
from datetime import datetime, timezone

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

CLIENT_ID = os.environ.get("OIDC_STUB_CLIENT_ID", "trade-agent-web")
CLIENT_SECRET = os.environ.get("OIDC_STUB_CLIENT_SECRET", "stub-oidc-secret-change-me-123456")
REDIRECT_URI = os.environ.get("OIDC_STUB_REDIRECT_URI", "http://127.0.0.1:8080/auth/oidc/callback")
BACKCHANNEL_URL = os.environ.get("OIDC_STUB_BACKCHANNEL_URL", "http://127.0.0.1:8080/auth/oidc/backchannel-logout")


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _default_users() -> list[dict]:
    env = os.environ.get("OIDC_STUB_USERS")
    if env:
        return json.loads(env)
    return [
        {"sub": "alice_a", "email": "alice.a@demo.example", "name": "Alice A", "alias": "alice_a"},
        {"sub": "manager_a", "email": "morgan.a@demo.example", "name": "Morgan A", "alias": "manager_a"},
        {"sub": "editor_a", "email": "emma.a@demo.example", "name": "Emma A", "alias": "editor_a"},
        {"sub": "admin_a", "email": "adam.a@demo.example", "name": "Adam A", "alias": "admin_a"},
        {"sub": "bob_b", "email": "bob.b@demo.example", "name": "Bob B", "alias": "bob_b"},
        {"sub": "manager_b", "email": "morgan.b@demo.example", "name": "Morgan B", "alias": "manager_b"},
    ]


class StubState:
    def __init__(self) -> None:
        self.users = {u["sub"]: u for u in _default_users()}
        self.codes: dict[str, dict] = {}
        self.idp_sessions: dict[str, dict] = {}  # sid -> {sub, revoked}
        self.logout_tokens: list[str] = []
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "stub-key-1"
        self.pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption())
        pub = self.key.public_key().public_numbers()
        self.jwk = {
            "kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256",
            "n": _b64u(pub.n.to_bytes((pub.n.bit_length() + 7) // 8, "big")),
            "e": _b64u(pub.e.to_bytes((pub.e.bit_length() + 7) // 8, "big")),
        }

    def issuer(self, request: Request) -> str:
        return os.environ.get("OIDC_STUB_ISSUER") or str(request.base_url).rstrip("/")

    def sign(self, claims: dict) -> str:
        return jwt.encode(claims, self.pem, algorithm="RS256", headers={"kid": self.kid})


STATE = StubState()
app = FastAPI(title="TradeDesk OIDC test double", docs_url=None, redoc_url=None)


@app.get("/health/live")
def live():
    return {"ok": True, "service": "oidc-stub"}


@app.get("/.well-known/openid-configuration")
def discovery(request: Request):
    iss = STATE.issuer(request)
    return {
        "issuer": iss,
        "authorization_endpoint": iss + "/authorize",
        "token_endpoint": iss + "/token",
        "jwks_uri": iss + "/jwks",
        "userinfo_endpoint": iss + "/userinfo",
        "end_session_endpoint": iss + "/logout",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post"],
        "scopes_supported": ["openid", "profile", "email"],
    }


@app.get("/jwks")
def jwks():
    return {"keys": [STATE.jwk]}


@app.get("/authorize")
def authorize(request: Request, client_id: str = "", redirect_uri: str = "", response_type: str = "",
              scope: str = "openid", state: str = "", nonce: str = "", code_challenge: str = "",
              code_challenge_method: str = "", login_hint: str = ""):
    problems = []
    if client_id != CLIENT_ID:
        problems.append("unknown client_id")
    if redirect_uri != REDIRECT_URI:
        problems.append("redirect_uri not registered")
    if response_type != "code":
        problems.append("response_type must be code")
    if code_challenge_method != "S256" or not code_challenge:
        problems.append("PKCE S256 required")
    if problems:
        return JSONResponse({"error": "invalid_request", "detail": problems}, status_code=400)
    opts = "".join(
        f'<option value="{html.escape(u["sub"])}" {"selected" if u["email"].startswith(login_hint) and login_hint else ""}>'
        f'{html.escape(u["name"])} — {html.escape(u["email"])}</option>' for u in STATE.users.values()
    )
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(v)}">' for k, v in {
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": response_type, "scope": scope,
        "state": state, "nonce": nonce, "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
    }.items())
    page = f"""<!doctype html><html lang="zh"><meta charset="utf-8"><title>企业单点登录（本地测试替身）</title>
<body style="font-family:system-ui;max-width:520px;margin:60px auto;line-height:1.6">
<h2>企业单点登录 · 测试替身</h2>
<p>仅用于本地集成测试，不代表真实企业身份提供商。</p>
<form method="post" action="/authorize">{hidden}
<label>选择测试账号 <select name="sub">{opts}</select></label>
<p><button type="submit">登录并授权</button></p></form></body></html>"""
    return HTMLResponse(page)


@app.post("/authorize")
def authorize_consent(request: Request, sub: str = Form(...), client_id: str = Form(""),
                      redirect_uri: str = Form(""), response_type: str = Form(""), scope: str = Form("openid"),
                      state: str = Form(""), nonce: str = Form(""), code_challenge: str = Form(""),
                      code_challenge_method: str = Form("")):
    if client_id != CLIENT_ID or redirect_uri != REDIRECT_URI or response_type != "code" or code_challenge_method != "S256":
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    user = STATE.users.get(sub)
    if not user:
        return JSONResponse({"error": "unknown_user"}, status_code=400)
    sid = secrets.token_urlsafe(16)
    STATE.idp_sessions[sid] = {"sub": sub, "revoked": False}
    code = secrets.token_urlsafe(32)
    STATE.codes[code] = {"sub": sub, "sid": sid, "nonce": nonce, "redirect_uri": redirect_uri,
                         "code_challenge": code_challenge, "exp": time.time() + 120, "used": False,
                         "scope": scope}
    return RedirectResponse(f"{redirect_uri}?code={code}&state={state}", status_code=302)


def _token_response(user: dict, sid: str, issuer: str, nonce: str) -> dict:
    now = int(time.time())
    claims = {"iss": issuer, "sub": user["sub"], "aud": CLIENT_ID, "iat": now, "exp": now + 600,
              "auth_time": now, "sid": sid, "email": user["email"], "email_verified": True, "name": user["name"]}
    if nonce:
        claims["nonce"] = nonce
    return {
        "token_type": "Bearer", "expires_in": 600, "scope": "openid profile email",
        "access_token": "stub-access-" + secrets.token_urlsafe(16),
        "id_token": STATE.sign(claims),
    }


@app.post("/token")
async def token(request: Request, grant_type: str = Form(""), code: str = Form(""), redirect_uri: str = Form(""),
                client_id: str = Form(""), client_secret: str = Form(""), code_verifier: str = Form("")):
    if client_id != CLIENT_ID or client_secret != CLIENT_SECRET:
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    if grant_type != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    rec = STATE.codes.get(code)
    if rec is None or rec["used"] or rec["exp"] < time.time() or rec["redirect_uri"] != redirect_uri:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    challenge = _b64u(hashlib.sha256(code_verifier.encode("ascii")).digest())
    if challenge != rec["code_challenge"]:
        return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)
    rec["used"] = True
    user = STATE.users[rec["sub"]]
    return _token_response(user, rec["sid"], STATE.issuer(request), rec["nonce"])


@app.get("/userinfo")
def userinfo(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer stub-access-"):
        return JSONResponse({"error": "invalid_token"}, status_code=401)
    sub = (request.query_params.get("sub") or "").strip()
    user = STATE.users.get(sub)
    if not user:
        return JSONResponse({"error": "invalid_token"}, status_code=401)
    return {"sub": user["sub"], "email": user["email"], "email_verified": True, "name": user["name"]}


@app.get("/logout")
def logout(request: Request, post_logout_redirect_uri: str = "", client_id: str = ""):
    if post_logout_redirect_uri:
        return RedirectResponse(post_logout_redirect_uri, status_code=302)
    return JSONResponse({"ok": True})


@app.post("/revoke-session")
async def revoke_session(request: Request):
    """Test helper: end an IdP session and send a back-channel logout token to the registered app."""
    body = await request.json()
    sid = body.get("sid")
    if not sid or sid not in STATE.idp_sessions:
        return JSONResponse({"error": "unknown_sid"}, status_code=404)
    STATE.idp_sessions[sid]["revoked"] = True
    now = int(time.time())
    claims = {
        "iss": STATE.issuer(request), "aud": CLIENT_ID, "iat": now, "exp": now + 120, "jti": secrets.token_urlsafe(16),
        "sid": sid, "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
    }
    logout_token = STATE.sign(claims)
    STATE.logout_tokens.append(logout_token)
    url = body.get("backchannel_url") or BACKCHANNEL_URL
    delivered = False
    detail = ""
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as c:
            r = await c.post(url, data={"logout_token": logout_token})
            delivered = r.status_code == 200
            detail = f"HTTP {r.status_code}"
    except Exception as exc:  # noqa: BLE001
        detail = type(exc).__name__
    return {"ok": True, "sid": sid, "backchannel_delivered": delivered, "detail": detail}


@app.post("/reset")
def reset():
    STATE.codes.clear()
    return {"ok": True, "users": list(STATE.users)}
