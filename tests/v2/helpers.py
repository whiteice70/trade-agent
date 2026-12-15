"""v2 test helpers: API + PostgreSQL dispatcher/worker drain (v1 helpers operate on SQLite runner)."""
from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.models import ChannelAccount, Contact, Conversation, Outbox, Tenant
from app.worker.v2 import v2_drain
from tests.helpers import Api, detail


class ApiV2(Api):
    def __init__(self, app, ctx):
        super().__init__(app)
        self.ctx = ctx

    def login(self, alias: str) -> dict:
        return super().login(alias)

    def raw_get(self, path: str, alias: str = "alice_a", headers: dict | None = None):
        if not path.startswith("/api/"):
            path = "/api/v2" + path
        h = dict(self.headers(alias))
        h.update(headers or {})
        return self.c.get(path, headers=h)


def drain(ctx, **kw):
    return v2_drain(ctx, **kw)


def tenant_id_of(ctx, slug: str) -> str:
    with tenant_scope_admin(ctx) as db:
        return db.query(Tenant).filter(Tenant.slug == slug).one().id


def tenant_scope_admin(ctx):
    from sqlalchemy.orm import sessionmaker

    return ctx.db.session()


def admin_session(ctx):
    """Owner-role session for test fixtures (bypasses RLS as superuser; never used by app code)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    if not hasattr(ctx, "_admin_engine"):
        ctx._admin_engine = create_engine(ctx.settings.admin_database_url)
    return sessionmaker(bind=ctx._admin_engine, expire_on_commit=False, future=True)()


def add_graph_channel(ctx, tenant_slug: str, mailbox: str = "sales@demo.example") -> dict:
    db = admin_session(ctx)
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == tenant_slug).one()
        acct = (db.query(ChannelAccount)
                .filter(ChannelAccount.tenant_id == tenant.id, ChannelAccount.account_key == mailbox).first())
        if acct is None:
            acct = ChannelAccount(tenant_id=tenant.id, account_key=mailbox, channel="graph_mail", active=True)
            db.add(acct)
            db.commit()
            db.refresh(acct)
        return {"id": acct.id, "tenant_id": tenant.id, "account_key": acct.account_key, "channel": acct.channel}
    finally:
        db.close()


def send_inbound_v2(api: ApiV2, ctx, mid: str, body: str, *, alias: str = "alice_a", thread: str = "thread_001",
                    account: str = "sales@demo.example", contact: str = "buyer_001", contact_name: str = "Hans Mueller",
                    timezone: str | None = "Europe/Berlin", occurred_at: str | None = None, idem: str | None = None,
                    drain_after: bool = True, graph: bool = True) -> dict:
    payload = {
        "channel_account": account, "external_thread_id": thread, "external_message_id": f"{thread}__{mid}",
        "external_contact_id": contact, "body": body, "contact_name": contact_name,
        "contact_email": f"{contact}@buyers.example",
    }
    if timezone is not None:
        payload["timezone"] = timezone
    if occurred_at is not None:
        payload["occurred_at"] = occurred_at
    r = api.post("/inbound", payload, alias=alias,
                 idem=idem or f"in-{thread}-{mid}-{hashlib.md5(body.encode('utf-8')).hexdigest()[:8]}", expect=202)
    data = r.json()
    if drain_after:
        v2_drain(ctx)
    return data


def two_turns_v2(api: ApiV2, ctx, *, thread: str = "thread_001", contact: str = "buyer_001",
                 account: str = "sales@demo.example", qty: int = 600, timezone: str | None = "Europe/Berlin") -> str:
    send_inbound_v2(api, ctx, "m_001", f"Hi, could you quote {qty} black 500 ml stainless bottles?", thread=thread,
                    contact=contact, account=account, timezone=timezone)
    send_inbound_v2(api, ctx, "m_002", "Standard individual boxes, shipping to Germany. Please send a formal quote.",
                    thread=thread, contact=contact, account=account, timezone=timezone)
    r = api.get("/conversations", alias="alice_a", params={"limit": 100})
    convs = [c for c in r.json()["items"] if c["external_thread_id"] == thread]
    assert len(convs) == 1, f"expected one conversation for thread {thread}, got {len(convs)}"
    return convs[0]["id"]


def create_and_issue(api: ApiV2, ctx, conv_id: str, alias: str = "alice_a") -> dict:
    d = detail(api, conv_id, alias)
    r = api.post(f"/conversations/{conv_id}/quotes",
                 {"revision": d["requirements_revision"], "policy_version": d["quote_preview"]["policy"]["version"]},
                 alias=alias)
    assert r.status_code == 201, r.text
    q = r.json()["quote"]
    r = api.post(f"/quotes/{q['id']}/approve", {"content_hash": q["commercial_hash"], "expected_version": q["version"]},
                 alias=alias)
    assert r.status_code == 200, r.text
    q = r.json()["quote"]
    r = api.post(f"/quotes/{q['id']}/issue", {"expected_version": q["version"]}, alias=alias)
    assert r.status_code == 200, r.text
    return r.json()


def approve_dispatch_v2(api: ApiV2, ctx, draft: dict, alias: str = "alice_a", *, drain_after: bool = True,
                        idem: str | None = None, expect=(200, 202)) -> dict:
    r = api.post(f"/drafts/{draft['id']}/approve",
                 {"content_hash": draft["content_hash"], "expected_version": draft["version"], "reason": "ok"},
                 alias=alias)
    assert r.status_code == 200, r.text
    body = {"content_hash": draft["content_hash"], "expected_version": draft["version"]}
    r = api.post(f"/drafts/{draft['id']}/dispatch", body, alias=alias, idem=idem)
    assert r.status_code in (expect if isinstance(expect, tuple) else (expect,)), r.text
    data = r.json()
    if drain_after:
        v2_drain(ctx)
        db = admin_session(ctx)
        try:
            ob = db.get(Outbox, data["outbox"]["id"])
            data["outbox"].update({"status": ob.status, "delivery_status": ob.delivery_status, "attempts": ob.attempts,
                                   "sent_at": ob.sent_at.isoformat() + "Z" if ob.sent_at else None,
                                   "accepted_at": ob.accepted_at.isoformat() + "Z" if ob.accepted_at else None,
                                   "delivered_at": ob.delivered_at.isoformat() + "Z" if ob.delivered_at else None,
                                   "unknown_reason": ob.unknown_reason, "blocked_reason": ob.blocked_reason})
        finally:
            db.close()
    return data
