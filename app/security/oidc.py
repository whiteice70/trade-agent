"""OIDC authorization-code + PKCE client with strict ID token validation.

Only this module talks to the identity provider. It validates signature (JWKS), issuer, audience,
expiry and nonce; state/PKCE verifier handling lives in app/security/sessions.py / auth routes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets as pysecrets
import time
from dataclasses import dataclass, field

import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from ..config import Settings


class OidcError(Exception):
    def __init__(self, message: str, code: str = "OIDC_ERROR"):
        super().__init__(message)
        self.code = code


@dataclass
class OidcDiscovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    fetched_at: float = 0.0
    jwks: dict = field(default_factory=dict)
    jwks_at: float = 0.0


def pkce_pair() -> tuple[str, str]:
    verifier = pysecrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    return verifier, challenge


class OidcClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._disc: OidcDiscovery | None = None

    @property
    def issuer(self) -> str:
        return self.settings.oidc_issuer.rstrip("/")

    @property
    def provider_base(self) -> str:
        return (self.settings.oidc_provider_url or self.settings.oidc_issuer).rstrip("/")

    def _http(self) -> httpx.Client:
        return httpx.Client(timeout=8.0, trust_env=False)

    def discovery(self, force: bool = False) -> OidcDiscovery:
        now = time.time()
        if self._disc and not force and now - self._disc.fetched_at < self.settings.oidc_jwks_cache_seconds:
            return self._disc
        if not self.issuer:
            raise OidcError("OIDC_ISSUER 未配置", "OIDC_NOT_CONFIGURED")
        url = self.issuer + "/.well-known/openid-configuration"
        try:
            with self._http() as c:
                r = c.get(url)
            if r.status_code != 200:
                raise OidcError(f"discovery HTTP {r.status_code}", "OIDC_DISCOVERY_FAILED")
            d = r.json()
        except OidcError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise OidcError(f"discovery failed: {type(exc).__name__}", "OIDC_DISCOVERY_FAILED") from exc
        if d.get("issuer", "").rstrip("/") != self.issuer:
            raise OidcError("discovery issuer mismatch", "OIDC_ISSUER_MISMATCH")
        self._disc = OidcDiscovery(
            issuer=d["issuer"], authorization_endpoint=d["authorization_endpoint"], token_endpoint=d["token_endpoint"],
            jwks_uri=d["jwks_uri"], end_session_endpoint=d.get("end_session_endpoint"),
            userinfo_endpoint=d.get("userinfo_endpoint"), fetched_at=now,
        )
        return self._disc

    def jwks(self, force: bool = False) -> dict:
        disc = self.discovery()
        now = time.time()
        if force or not disc.jwks or now - disc.jwks_at > self.settings.oidc_jwks_cache_seconds:
            try:
                with self._http() as c:
                    r = c.get(disc.jwks_uri)
                if r.status_code != 200:
                    raise OidcError(f"jwks HTTP {r.status_code}", "OIDC_JWKS_FAILED")
                disc.jwks = r.json()
                disc.jwks_at = now
            except OidcError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise OidcError(f"jwks failed: {type(exc).__name__}", "OIDC_JWKS_FAILED") from exc
        return disc.jwks

    def authorize_url(self, state: str, nonce: str, code_challenge: str) -> str:
        disc = self.discovery()
        params = {
            "client_id": self.settings.oidc_client_id,
            "redirect_uri": self.settings.oidc_redirect_uri,
            "response_type": "code",
            "scope": self.settings.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return disc.authorization_endpoint + "?" + httpx.QueryParams(params).__str__()

    def exchange_code(self, code: str, code_verifier: str) -> dict:
        disc = self.discovery()
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.settings.oidc_redirect_uri,
            "client_id": self.settings.oidc_client_id,
            "client_secret": self.settings.oidc_client_secret,
            "code_verifier": code_verifier,
        }
        try:
            with self._http() as c:
                r = c.post(disc.token_endpoint, data=data,
                           headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"})
        except Exception as exc:  # noqa: BLE001
            raise OidcError(f"token endpoint unreachable: {type(exc).__name__}", "OIDC_TOKEN_UNREACHABLE") from exc
        if r.status_code == 400:
            try:
                err = r.json().get("error", "invalid_request")
            except Exception:  # noqa: BLE001
                err = "invalid_request"
            raise OidcError(f"token endpoint rejected: {err}", "OIDC_TOKEN_REJECTED")
        if r.status_code != 200:
            raise OidcError(f"token endpoint HTTP {r.status_code}", "OIDC_TOKEN_FAILED")
        tok = r.json()
        if "id_token" not in tok:
            raise OidcError("token response missing id_token", "OIDC_TOKEN_INVALID")
        return tok

    def validate_id_token(self, id_token: str, expected_nonce: str) -> dict:
        disc = self.discovery()
        try:
            header = jwt.get_unverified_header(id_token)
        except Exception as exc:  # noqa: BLE001
            raise OidcError("malformed id_token", "OIDC_ID_TOKEN_MALFORMED") from exc
        alg = header.get("alg")
        if alg != "RS256":
            raise OidcError(f"unsupported id_token alg: {alg}", "OIDC_ALG_UNSUPPORTED")
        kid = header.get("kid")
        jwks = self.jwks()
        key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if key is None:
            jwks = self.jwks(force=True)
            key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if key is None:
            raise OidcError("unknown signing key", "OIDC_KEY_UNKNOWN")
        try:
            pub = RSAAlgorithm.from_jwk(json.dumps(key))
            claims = jwt.decode(
                id_token, pub, algorithms=["RS256"], audience=self.settings.oidc_client_id,
                issuer=disc.issuer, options={"require": ["exp", "iat", "iss", "aud", "sub"], "leeway": 30},
            )
        except jwt.ExpiredSignatureError as exc:
            raise OidcError("id_token expired", "OIDC_ID_TOKEN_EXPIRED") from exc
        except jwt.InvalidTokenError as exc:
            raise OidcError(f"id_token invalid: {exc}", "OIDC_ID_TOKEN_INVALID") from exc
        if not expected_nonce or claims.get("nonce") != expected_nonce:
            raise OidcError("id_token nonce mismatch", "OIDC_NONCE_MISMATCH")
        return claims

    def end_session_url(self, post_logout_redirect_uri: str, id_token_hint: str | None = None) -> str | None:
        disc = self.discovery()
        if not disc.end_session_endpoint:
            return None
        params = {"post_logout_redirect_uri": post_logout_redirect_uri, "client_id": self.settings.oidc_client_id}
        if id_token_hint:
            params["id_token_hint"] = id_token_hint
        return disc.end_session_endpoint + "?" + httpx.QueryParams(params).__str__()

    def verify_logout_token(self, logout_token: str) -> dict:
        """Back-channel logout token validation (OIDC Back-Channel Logout 1.0)."""
        disc = self.discovery()
        try:
            header = jwt.get_unverified_header(logout_token)
            key = next((k for k in self.jwks().get("keys", []) if k.get("kid") == header.get("kid")), None)
            if key is None:
                raise OidcError("unknown signing key", "OIDC_KEY_UNKNOWN")
            pub = RSAAlgorithm.from_jwk(json.dumps(key))
            claims = jwt.decode(logout_token, pub, algorithms=["RS256"], audience=self.settings.oidc_client_id,
                                issuer=disc.issuer, options={"require": ["iat", "iss", "aud", "jti"], "leeway": 30})
        except OidcError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise OidcError(f"logout token invalid: {type(exc).__name__}", "OIDC_LOGOUT_TOKEN_INVALID") from exc
        events = claims.get("events") or {}
        if "http://schemas.openid.net/event/backchannel-logout" not in events:
            raise OidcError("missing backchannel-logout event", "OIDC_LOGOUT_EVENT_MISSING")
        if claims.get("nonce"):
            raise OidcError("logout token must not contain nonce", "OIDC_LOGOUT_TOKEN_INVALID")
        return claims
