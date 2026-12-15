"""Shared API test helpers."""
from __future__ import annotations

import hashlib

from fastapi.testclient import TestClient

from app.worker.runner import drain


class Api:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app)
        self.tokens: dict[str, str] = {}

    def login(self, alias: str) -> dict:
        r = self.c.post("/api/v1/demo/session", json={"alias": alias})
        assert r.status_code == 200, r.text
        data = r.json()
        self.tokens[alias] = data["token"]
        return data

    def headers(self, alias: str = "alice_a", idem: str | None = None) -> dict:
        if alias not in self.tokens:
            self.login(alias)
        h = {"Authorization": "Bearer " + self.tokens[alias]}
        if idem:
            h["Idempotency-Key"] = idem
        return h

    def get(self, path: str, alias: str = "alice_a", params=None):
        if not path.startswith("/api/"):
            path = "/api/v1" + path
        return self.c.get(path, headers=self.headers(alias), params=params)

    def post(self, path: str, body=None, alias: str = "alice_a", idem: str | None = None, expect=None):
        if not path.startswith("/api/"):
            path = "/api/v1" + path
        r = self.c.post(path, json=body if body is not None else {}, headers=self.headers(alias, idem))
        if expect is not None:
            assert r.status_code == expect, f"POST {path} -> {r.status_code}: {r.text}"
        return r

    def patch(self, path: str, body=None, alias: str = "alice_a", expect=None):
        if not path.startswith("/api/"):
            path = "/api/v1" + path
        r = self.c.patch(path, json=body if body is not None else {}, headers=self.headers(alias))
        if expect is not None:
            assert r.status_code == expect, f"PATCH {path} -> {r.status_code}: {r.text}"
        return r

    def get_raw(self, path: str, alias: str = "alice_a"):
        if not path.startswith("/api/"):
            path = "/api/v1" + path
        return self.c.get(path, headers=self.headers(alias))


def send_inbound(api: Api, ctx, mid: str, body: str, *, alias: str = "alice_a", thread: str = "thread_001",
                 account: str = "demo_mail_a", contact: str = "buyer_001", contact_name: str = "Hans Mueller",
                 timezone: str | None = "Europe/Berlin", occurred_at: str | None = None,
                 idem: str | None = None, drain_after: bool = True) -> dict:
    payload = {
        "channel_account": account, "external_thread_id": thread, "external_message_id": f"{thread}__{mid}",
        "external_contact_id": contact, "body": body,
        "contact_name": contact_name, "contact_email": f"{contact}@buyers.example",
    }
    if timezone is not None:
        payload["timezone"] = timezone
    if occurred_at is not None:
        payload["occurred_at"] = occurred_at
    r = api.post("/inbound", payload, alias=alias, idem=idem or f"in-{thread}-{mid}-{hashlib.md5(body.encode('utf-8')).hexdigest()[:8]}", expect=202)
    data = r.json()
    if drain_after:
        drain(ctx)
    return data


def detail(api: Api, conv_id: str, alias: str = "alice_a") -> dict:
    r = api.get(f"/conversations/{conv_id}", alias=alias)
    assert r.status_code == 200, r.text
    return r.json()


def advance(api: Api, ctx, seconds: int, alias: str = "alice_a", drain_after: bool = True) -> dict:
    r = api.post("/demo/clock/advance", {"seconds": seconds}, alias=alias, expect=200)
    if drain_after:
        drain(ctx)
    return r.json()


def two_turns(api: Api, ctx, *, thread: str = "thread_001", contact: str = "buyer_001",
              timezone: str | None = "Europe/Berlin", alias: str = "alice_a", account: str = "demo_mail_a",
              qty: int = 600) -> str:
    send_inbound(api, ctx, "m_001", f"Hi, could you quote {qty} black 500 ml stainless bottles?", thread=thread,
                 contact=contact, timezone=timezone, alias=alias, account=account)
    send_inbound(api, ctx, "m_002", "Standard individual boxes, shipping to Germany. Please send a formal quote.",
                 thread=thread, contact=contact, timezone=timezone, alias=alias, account=account)
    r = api.get("/conversations", alias=alias, params={"limit": 100})
    convs = [c for c in r.json()["items"] if c["external_thread_id"] == thread]
    assert len(convs) == 1, f"expected one conversation for thread {thread}, got {len(convs)}"
    return convs[0]["id"]


def create_and_issue(api: Api, ctx, conv_id: str, alias: str = "alice_a") -> dict:
    d = detail(api, conv_id, alias)
    r = api.post(f"/conversations/{conv_id}/quotes",
                 {"revision": d["requirements_revision"], "policy_version": d["quote_preview"]["policy"]["version"]},
                 alias=alias)
    assert r.status_code == 201, r.text
    q = r.json()["quote"]
    r = api.post(f"/quotes/{q['id']}/approve",
                 {"content_hash": q["commercial_hash"], "expected_version": q["version"]}, alias=alias)
    assert r.status_code == 200, r.text
    q = r.json()["quote"]
    r = api.post(f"/quotes/{q['id']}/issue", {"expected_version": q["version"]}, alias=alias)
    assert r.status_code == 200, r.text
    return r.json()


def approve_dispatch(api: Api, ctx, draft: dict, alias: str = "alice_a", simulate: str | None = None,
                     drain_after: bool = True, idem: str | None = None, expect=(200, 202)):
    r = api.post(f"/drafts/{draft['id']}/approve",
                 {"content_hash": draft["content_hash"], "expected_version": draft["version"], "reason": "ok"},
                 alias=alias)
    assert r.status_code == 200, r.text
    body = {"content_hash": draft["content_hash"], "expected_version": draft["version"]}
    if simulate:
        body["simulate"] = simulate
    r = api.post(f"/drafts/{draft['id']}/dispatch", body, alias=alias, idem=idem)
    if expect is not None:
        assert r.status_code in (expect if isinstance(expect, tuple) else (expect,)), r.text
    data = r.json()
    if drain_after:
        drain(ctx)
        # refresh the outbox snapshot from the database after the worker ran
        from app.models import Outbox
        from app.utils import iso

        with ctx.db.session() as db:
            ob = db.get(Outbox, data["outbox"]["id"])
            if ob is not None:
                snap = data["outbox"]
                snap.update({"status": ob.status, "attempts": ob.attempts, "delivered_at": iso(ob.delivered_at),
                             "unknown_reason": ob.unknown_reason, "blocked_reason": ob.blocked_reason,
                             "receipt_status": ob.receipt_status})
    return data


def quote_delivered(api: Api, ctx, *, thread: str = "thread_001", contact: str = "buyer_001",
                    timezone: str | None = "Europe/Berlin", alias: str = "alice_a",
                    account: str = "demo_mail_a") -> dict:
    conv_id = two_turns(api, ctx, thread=thread, contact=contact, timezone=timezone, alias=alias, account=account)
    issued = create_and_issue(api, ctx, conv_id, alias)
    res = approve_dispatch(api, ctx, issued["draft"], alias=alias)
    return {"conv_id": conv_id, "quote": issued["quote"], "draft": issued["draft"], "dispatch": res}
