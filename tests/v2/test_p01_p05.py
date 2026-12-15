"""P01–P05: lossless migration, RLS tenant isolation, revocation, production startup guard."""
from __future__ import annotations

import copy
import json
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import dbutil
from app.api.app import create_app
from app.config import ConfigError, Settings
from app.migration_tool import MigrationAbort, migrate
from app.models import Contact, Conversation, DeliveryAttempt, Draft, Job, Membership, Outbox, Quote, Tenant
from app.v2.oidc_stub import STATE as OIDC_STATE
from tests.conftest import make_ctx
from tests.helpers import Api, approve_dispatch, create_and_issue, send_inbound, two_turns
from tests.v2 import pg_utils
from tests.v2.helpers import admin_session, add_graph_channel
from tests.v2.test_support import OidcBrowser, login_oidc_api


# ------------------------------------------------------------------ P01 / P02
@pytest.fixture(scope="module")
def source_snapshot(tmp_path_factory):
    """A real v1 SQLite database produced by driving the v1 app (main line + denial), then snapshotted."""
    tmp = tmp_path_factory.mktemp("src")
    ctx = make_ctx(tmp / "src")
    api = Api(create_app(ctx.settings, ctx))
    conv_id = two_turns(api, ctx, thread="t_mig", contact="buyer_mig", qty=600)
    issued = create_and_issue(api, ctx, conv_id)
    approve_dispatch(api, ctx, issued["draft"])
    send_inbound(api, ctx, "m_003", "Please stop contacting me.", thread="t_mig", contact="buyer_mig")
    db_path = ctx.settings.db_path
    # add an abnormal row directly in the source to exercise row isolation (bad JSON in a JSON column)
    import sqlite3

    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO feedback (id, tenant_id, decision_id, actor_id, label, note, created_at) VALUES (?,?,?,?,?,?,?)",
                ("badrow0000000000000000001", "missing-tenant", "missing-decision", "u1", "x", "y", "2026-01-05 09:00:00"))
    con.commit()
    con.close()
    out = {"path": db_path, "conv_id": conv_id, "quote_id": issued["quote"]["id"]}
    ctx.close()
    return out


def _fresh_pg(tmp_path: Path):
    name = pg_utils.create_pg_database()
    s = pg_utils.pg_settings(tmp_path, name)
    dbutil.upgrade_db(s, "head")
    return name, s


def test_P01_import_twice_is_idempotent(source_snapshot, tmp_path):
    name, s = _fresh_pg(tmp_path)
    try:
        r1 = migrate(source_snapshot["path"], s.admin_database_url, artifact_dir=tmp_path / "m1")
        assert r1["ok"] is True, r1["errors"][:3]
        assert all(c["ok"] for c in r1["checks"].values()), {k: v for k, v in r1["checks"].items() if not v["ok"]}
        assert r1["total_rows"] > 60
        # source counts vs target counts identical for every copied table (bad row is isolated & reported)
        assert any(e["entity"] == "feedback" for e in r1["errors"])
        r2 = migrate(source_snapshot["path"], s.admin_database_url, artifact_dir=tmp_path / "m2")
        assert r2["ok"] is True
        assert sum(t["inserted"] for t in r2["tables"].values()) == 0
        assert sum(t["skipped_existing"] for t in r2["tables"].values()) == r1["total_rows"]
        # counts / totals / hashes / do-not-contact / quarantine are identical across runs
        for key in ("row_counts", "quotes_amount_hash", "tenant_quote_totals", "message_order_preserved",
                    "do_not_contact_preserved", "manual_control_preserved", "jobs_quarantined", "outbox_inert"):
            assert r1["checks"][key]["ok"] is True and r2["checks"][key] == r1["checks"][key]
        # id map persisted and stable
        from sqlalchemy import create_engine

        eng = create_engine(s.admin_database_url)
        with eng.connect() as conn:
            n_map = conn.execute(text("SELECT COUNT(*) FROM migration_id_map")).scalar()
            n_jobs_active = conn.execute(text("SELECT COUNT(*) FROM jobs WHERE state IN ('PENDING','READY','RUNNING')")).scalar()
            ob = conn.execute(text("SELECT delivery_status FROM outbox")).fetchall()
            denied = conn.execute(text("SELECT COUNT(*) FROM contacts WHERE do_not_contact")).scalar()
        eng.dispose()
        assert n_map == r1["total_rows"]
        assert int(n_jobs_active) == 0
        assert all(row[0] in ("MIGRATED_SIMULATED_SENT", "CANCELLED_MIGRATED", "UNKNOWN", "FAILED") for row in ob)
        assert int(denied) == 1
        # imported simulated SENT must NOT be treated as verified SENT, so no follow-up plans can fire
        eng = create_engine(s.admin_database_url)
        with eng.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM outbox WHERE delivery_status = 'SENT'")).scalar() == 0
        eng.dispose()
    finally:
        pg_utils.drop_pg_database(name)


def test_P02_interrupted_import_resumes_without_duplicates_or_active_send(source_snapshot, tmp_path):
    name, s = _fresh_pg(tmp_path)
    try:
        with pytest.raises(MigrationAbort):
            migrate(source_snapshot["path"], s.admin_database_url, artifact_dir=tmp_path / "m1", crash_after=25)
        # partial import exists but no active outbound/jobs
        from sqlalchemy import create_engine

        eng = create_engine(s.admin_database_url)
        with eng.connect() as conn:
            partial = conn.execute(text("SELECT COUNT(*) FROM migration_id_map")).scalar()
            active_jobs = conn.execute(text("SELECT COUNT(*) FROM jobs WHERE state IN ('PENDING','READY','RUNNING')")).scalar()
            active_ob = conn.execute(text("SELECT COUNT(*) FROM outbox WHERE COALESCE(delivery_status,'') IN ('QUEUED','SUBMITTING','ACCEPTED')")).scalar()
        eng.dispose()
        assert partial == 25 and int(active_jobs) == 0 and int(active_ob) == 0
        # resume (mode=resume) completes; no duplicate rows; malformed row isolated; counts equal source
        r = migrate(source_snapshot["path"], s.admin_database_url, artifact_dir=tmp_path / "m2", mode="resume")
        assert r["ok"] is True, r["errors"][:3]
        assert sum(t["inserted"] for t in r["tables"].values()) == r["total_rows"]
        assert all(c["ok"] for c in r["checks"].values()), {k: v for k, v in r["checks"].items() if not v["ok"]}
        # feedback: one valid source row? none valid -> 0 imported, 1 isolated
        assert r["tables"]["feedback"]["source"] == 1 and r["tables"]["feedback"]["errors"] == 1
        assert any(e["entity"] == "feedback" and e["old_id"] == "badrow0000000000000000001" for e in r["errors"])
        # every imported job is quarantined and can never be picked by the dispatcher
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from app.config import Settings as S2
        from app.context import AppContext
        from app.worker.v2 import dispatch_due_jobs

        admin_ctx = AppContext(replace(S2(base_dir=Path(__file__).resolve().parents[2]), app_env="demo",
                                       database_url=s.admin_database_url, database_admin_url=s.admin_database_url))
        try:
            assert dispatch_due_jobs(admin_ctx, "t", publish=False) == []
        finally:
            admin_ctx.close()
    finally:
        pg_utils.drop_pg_database(name)


# ------------------------------------------------------------------ P03
def test_P03_rls_blocks_cross_tenant_and_missing_context_on_shared_pool(pg_ctx_factory):
    ctx = pg_ctx_factory()
    db = admin_session(ctx)
    ta = db.query(Tenant).filter(Tenant.slug == "tenant-a").one().id
    tb = db.query(Tenant).filter(Tenant.slug == "tenant-b").one().id
    # add distinct contacts/messages per tenant
    db.add(Contact(tenant_id=ta, external_contact_id="a1", name="A buyer", email="a@buyers.example"))
    db.add(Contact(tenant_id=tb, external_contact_id="b1", name="B buyer", email="b@buyers.example"))
    db.commit()
    db.close()

    from app.db import tenant_scope

    # alternate A/B on the SAME pooled connection repeatedly; no residual context
    for _ in range(6):
        with tenant_scope(ta):
            with ctx.db.session() as s:
                names = [c.name for c in s.query(Contact).all()]
                assert names == ["A buyer"], names
                s.execute(text("SELECT 1"))
        with tenant_scope(tb):
            with ctx.db.session() as s:
                names = [c.name for c in s.query(Contact).all()]
                assert names == ["B buyer"], names
    # missing tenant context: reads see nothing, writes violate WITH CHECK
    from sqlalchemy.exc import ProgrammingError

    with tenant_scope(None):
        with ctx.db.session() as s:
            assert s.query(Contact).count() == 0
            assert s.query(Conversation).count() == 0
            with pytest.raises(ProgrammingError):
                s.add(Contact(tenant_id=ta, external_contact_id="x", name="X", email="x@x.example"))
                s.flush()
            s.rollback()
    # cross-tenant write inside tenant B context is rejected by WITH CHECK
    with tenant_scope(tb):
        with ctx.db.session() as s:
            with pytest.raises(ProgrammingError):
                s.add(Contact(tenant_id=ta, external_contact_id="y", name="Y", email="y@y.example"))
                s.flush()
            s.rollback()
    # runtime role is neither superuser nor bypassrls nor table owner
    with tenant_scope(None):
        with ctx.db.session() as s:
            row = s.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one()
            assert tuple(row) == (False, False)
            owner = s.execute(text("SELECT tableowner FROM pg_tables WHERE tablename='conversations'")).scalar()
            assert owner != "trade_app"


# ------------------------------------------------------------------ P04
def test_P04_revoked_member_loses_detail_export_sse_and_queued_delivery(pg_ctx_factory, oidc_stub, tmp_path):
    ctx = pg_ctx_factory(app_env="demo", auth_mode="oidc", demo_routes_enabled=False,
                         oidc_issuer=oidc_stub["url"], oidc_client_id="trade-agent-web",
                         oidc_client_secret="stub-oidc-secret-change-me-123456",
                         oidc_redirect_uri="http://127.0.0.1:8080/auth/oidc/callback",
                         oidc_allowed_domains="demo.example", oidc_jit_provisioning=True,
                         clock_mode="demo")
    # demo app is started with OIDC only; seed identities are reused via verified-email JIT links
    acct = add_graph_channel(ctx, "tenant-a")
    app = create_app(ctx.settings, ctx)
    alice = OidcBrowser(app, oidc_stub["url"])
    me = alice.login("alice_a")
    assert me["auth_method"] == "oidc" and me["role"] == "salesperson"
    csrf = me["csrf_token"]
    # a verified inbound (service path; /api/v1/inbound is a disabled demo route in OIDC-only mode)
    from app.db import tenant_scope
    from app.services.inbound import receive_inbound
    from app.worker.v2 import v2_drain

    with tenant_scope(acct["tenant_id"]):
        r = receive_inbound(ctx, {"channel_account": acct["account_key"], "external_thread_id": "t_rev",
                                  "external_message_id": "rev_m1", "external_contact_id": "buyer_rev",
                                  "body": "Hi, could you quote 600 black 500 ml stainless bottles?",
                                  "contact_name": "Rev Buyer", "contact_email": "buyer_rev@buyers.example",
                                  "timezone": "Europe/Berlin"})
    v2_drain(ctx)
    conv_id = r["conversation_id"]
    # demo-only routes are not merely hidden: they return 404 even for an authenticated OIDC user
    assert alice.post("/api/v1/inbound", {}, csrf=csrf).status_code == 404
    # queue a delivery approved by alice, but do not let the worker run yet
    d = alice.get(f"/api/v2/conversations/{conv_id}").json()
    assert "stage" in d, d
    assert d["stage"] in ("DISCOVERY", "QUALIFIED")
    # use services inside tenant context to build an issued quote + queued draft (keeps the test focused on revocation)
    from app.db import tenant_scope
    from app.models import Requirement
    from tests.v2.helpers import create_and_issue as _unused  # noqa: F401

    # second inbound for complete requirements (verified channel path)
    with tenant_scope(acct["tenant_id"]):
        receive_inbound(ctx, {"channel_account": acct["account_key"], "external_thread_id": "t_rev",
                              "external_message_id": "rev_m2", "external_contact_id": "buyer_rev",
                              "body": "Standard individual boxes, shipping to Germany. Please send a formal quote.",
                              "contact_name": "Rev Buyer", "contact_email": "buyer_rev@buyers.example",
                              "timezone": "Europe/Berlin"})
    v2_drain(ctx)
    d = alice.get(f"/api/v2/conversations/{conv_id}").json()
    rq = alice.post(f"/api/v1/conversations/{conv_id}/quotes",
                    {"revision": d["requirements_revision"], "policy_version": d["quote_preview"]["policy"]["version"]},
                    csrf=csrf, expect=201)
    q = rq.json()["quote"]
    q = alice.post(f"/api/v1/quotes/{q['id']}/approve", {"content_hash": q["commercial_hash"], "expected_version": q["version"]}, csrf=csrf, expect=200).json()["quote"]
    issued = alice.post(f"/api/v1/quotes/{q['id']}/issue", {"expected_version": q["version"]}, csrf=csrf, expect=200).json()
    draft = issued["draft"]
    alice.post(f"/api/v1/drafts/{draft['id']}/approve", {"content_hash": draft["content_hash"], "expected_version": draft["version"], "reason": "ok"}, csrf=csrf, expect=200)
    disp = alice.post(f"/api/v1/drafts/{draft['id']}/dispatch", {"content_hash": draft["content_hash"], "expected_version": draft["version"]}, csrf=csrf, expect=202).json()
    outbox_id = disp["outbox"]["id"]
    # sanity: alice can read detail, export, SSE before revocation
    assert alice.get(f"/api/v2/conversations/{conv_id}").status_code == 200
    csv_r = alice.raw_get("/api/v1/export/conversations.csv")
    assert csv_r.status_code == 200 and "buyer_rev" in csv_r.text or "Rev Buyer" in csv_r.text
    sse = alice.raw_get("/api/v2/events?once=1")
    assert sse.status_code == 200 and "event:" in sse.text

    # admin disables alice's membership (revokes every session)
    admin = OidcBrowser(app, oidc_stub["url"])
    ame = admin.login("admin_a")
    with ctx.db.session() as s:
        pass
    alice_m = admin.get("/api/v2/me").json()
    # find alice membership id from admin-side directory (no tenant body; membership table only)
    db = admin_session(ctx)
    m = (db.query(Membership).filter(Membership.user_id == me["user"]["id"], Membership.enabled == True).one())
    mid = m.id
    db.close()
    rr = admin.post(f"/api/v2/memberships/{mid}/disable", {"reason": "离职停权演练"}, csrf=ame["csrf_token"])
    assert rr.status_code == 200 and rr.json()["revoked_sessions"] >= 1

    # 1) detail blocked with 401 (session revoked / membership disabled)
    r1 = alice.get(f"/api/v2/conversations/{conv_id}")
    assert r1.status_code == 401 and r1.json()["code"] in ("SESSION_EXPIRED", "MEMBERSHIP_DISABLED")
    # 2) export blocked
    r2 = alice.raw_get("/api/v1/export/conversations.csv")
    assert r2.status_code == 401
    # 3) SSE blocked
    r3 = alice.raw_get("/api/v2/events?once=1")
    assert r3.status_code == 401
    # 4) queued delivery approved by alice is blocked at final authorization (no external call)
    ctx.settings.outbound_mode = "graph"
    ctx.settings.outbound_enabled = True
    ctx.settings.graph_mail_base_url = "http://127.0.0.1:9"  # must never be contacted
    ctx.settings.graph_mail_token = "x"
    ctx.settings.outbound_recipient_allowlist = "buyers.example"
    v2_drain(ctx)
    db = admin_session(ctx)
    ob = db.get(Outbox, outbox_id)
    jobs = db.query(Job).filter(Job.kind.in_(("DELIVER", "RECONCILE"))).all()
    db.close()
    assert ob.delivery_status == "CANCELLED" and ob.blocked_reason in ("AUTHORIZER_DISABLED", "APPROVER_DISABLED")
    assert db_attempts_empty(ctx, outbox_id)
    # 5) admin cannot read customer conversation detail either (no default customer-content access)
    assert admin.get(f"/api/v2/conversations/{conv_id}").status_code == 403


def db_attempts_empty(ctx, outbox_id):
    db = admin_session(ctx)
    try:
        return db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == outbox_id).count() == 0
    finally:
        db.close()


# ------------------------------------------------------------------ P05
def _prod_settings(tmp_path, **kw) -> Settings:
    base = dict(
        app_env="production", clock_mode="system", auth_mode="oidc", demo_routes_enabled=False,
        database_url="postgresql+psycopg://trade_app:StrongProdPass!2026@db.internal:5432/trade",
        oidc_issuer="https://idp.example.com", oidc_client_id="trade-web",
        oidc_client_secret="a-very-strong-oidc-secret-2026", outbound_enabled=False, outbound_mode="graph",
        require_human_approval=True, allow_external_model=False, model_mode="rules",
        mcp_tenant_token_secret="mcp-secret-strong-0123456789abcdef", cursor_encryption_key="cursor-key-strong-0123456789abcdef",
    )
    base.update(kw)
    s = Settings(base_dir=Path(__file__).resolve().parents[2], **base)
    return s


def test_P05_production_guard_rejects_demo_routes_and_default_credentials(tmp_path):
    _prod_settings(tmp_path).validate_environment()  # safe baseline passes
    bad_cases = [
        {"demo_routes_enabled": True},
        {"auth_mode": "demo"},
        {"clock_mode": "demo"},
        {"database_url": "sqlite:///./var/prod.sqlite3"},
        {"oidc_client_secret": "changeme"},
        {"database_url": "postgresql+psycopg://trade_app:trade_app_dev_password@db:5432/trade"},
        {"outbound_enabled": True, "outbound_recipient_allowlist": ""},
        {"outbound_enabled": True, "outbound_recipient_allowlist": "buyers.example", "require_human_approval": False},
        {"outbound_enabled": True, "outbound_recipient_allowlist": "buyers.example", "outbound_mode": "sink"},
        {"outbound_enabled": True, "outbound_recipient_allowlist": "*"},
        {"model_mode": "live", "model_api_key": "dev"},
        {"oidc_client_secret": ""},
    ]
    for kw in bad_cases:
        with pytest.raises(ConfigError):
            _prod_settings(tmp_path, **kw).validate_environment()
    # app factory refuses to start with an unsafe production config too
    with pytest.raises(ConfigError):
        create_app(_prod_settings(tmp_path, demo_routes_enabled=True))
    # legitimate controlled staging-like config with allowlist passes
    s = _prod_settings(tmp_path, outbound_enabled=True, outbound_recipient_allowlist="qa-test@demo.example")
    s.validate_environment()
    # demo route really returns 404 when disabled (not just hidden)
    ctx = make_ctx(tmp_path / "d", demo_routes_enabled=False)
    try:
        c = TestClient(create_app(ctx.settings, ctx))
        assert c.post("/api/v1/demo/session", json={"alias": "alice_a"}).status_code == 404
        assert c.get("/api/v1/demo/identities").status_code == 404
    finally:
        ctx.close()
