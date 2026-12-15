"""OIDC browser helper driving the test double IdP and the app's cookie session (real HTTP semantics)."""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient


class OidcBrowser:
    def __init__(self, app, stub_url: str):
        self.app = app
        self.stub_url = stub_url.rstrip("/")
        self.c = TestClient(app)
        self.me: dict | None = None

    def login(self, sub: str = "alice_a") -> dict:
        r = self.c.get("/auth/login?next=/workbench", follow_redirects=False)
        assert r.status_code == 302, r.text
        loc = r.headers["location"]
        q = parse_qs(urlparse(loc).query)
        form = {k: q[k][0] for k in ("client_id", "redirect_uri", "response_type", "scope", "state", "nonce",
                                     "code_challenge", "code_challenge_method")}
        form["sub"] = sub
        rr = httpx.post(self.stub_url + "/authorize", data=form, trust_env=False, follow_redirects=False)
        assert rr.status_code == 302, rr.text
        cb = rr.headers["location"].replace("http://127.0.0.1:8080", "")
        r2 = self.c.get(cb, follow_redirects=False)
        assert r2.status_code == 302, r2.text[:300]
        me = self.c.get("/api/v2/me")
        assert me.status_code == 200, me.text
        self.me = me.json()
        return self.me

    def _csrf(self, csrf: str | None) -> dict:
        token = csrf if csrf is not None else (self.me or {}).get("csrf_token")
        return {"X-CSRF-Token": token or ""}

    def get(self, path: str, params=None):
        if not path.startswith("/api/"):
            path = "/api/v2" + path
        return self.c.get(path, params=params)

    def post(self, path: str, body=None, *, csrf: str | None = None, expect=None, idem: str | None = None):
        if not path.startswith("/api/") and not path.startswith("/auth/"):
            path = "/api/v2" + path
        headers = self._csrf(csrf)
        if idem:
            headers["Idempotency-Key"] = idem
        r = self.c.post(path, json=body if body is not None else {}, headers=headers)
        if expect is not None:
            assert r.status_code == expect, f"POST {path} -> {r.status_code}: {r.text[:300]}"
        return r

    def raw_get(self, path: str, params=None, headers: dict | None = None):
        if not path.startswith("/api/"):
            path = "/api/v2" + path
        return self.c.get(path, params=params, headers=headers or {})

    def logout(self):
        return self.post("/auth/logout")


def login_oidc_api(app, stub_url: str, sub: str = "alice_a") -> OidcBrowser:
    b = OidcBrowser(app, stub_url)
    b.login(sub)
    return b
