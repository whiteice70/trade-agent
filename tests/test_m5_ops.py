"""M5 tests: tenant isolation (T29), fresh-DB migration/seed/backup/restore (T34), logs/trace/export (T36)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from app import dbutil
from app.agent.knowledge import search_knowledge
from app.config import BASE_DIR, Settings
from app.api.app import create_app
from app.context import AppContext
from app.seed import seed_demo
from app.worker.runner import drain
from tests.conftest import make_ctx
from tests.helpers import (
    Api,
    advance,
    approve_dispatch,
    create_and_issue,
    detail,
    send_inbound,
    two_turns,
)

D = 86400


def test_T29_tenant_isolation_api_and_retrieval(api, ctx):
    # tenant A conversation with issued quote + delivered outbox
    conv_a = two_turns(api, ctx, thread="t_iso_a", contact="buyer_iso_a")
    issued = create_and_issue(api, ctx, conv_a)
    qa, draft_a = issued["quote"], issued["draft"]
    res_a = approve_dispatch(api, ctx, draft_a)
    outbox_a = res_a["outbox"]["id"]
    da = detail(api, conv_a)
    job_a = da["jobs"][0]["id"]
    handoff_a = da["handoff"]["id"]
    decision_a = da["decisions"][0]["id"]
    assert da["quote_preview"]["totals"]["total_minor"] == 258000 and qa["total_minor"] == 258000

    # tenant B: same SKU, own price book (500-999 -> USD 6.10)
    api.login("bob_b")
    conv_b = two_turns(api, ctx, thread="t_iso_b", contact="buyer_iso_b", alias="bob_b", account="demo_mail_b")
    db_ = detail(api, conv_b, alias="bob_b")
    assert db_["quote_preview"]["totals"]["total_minor"] == 366000  # 600 x 610
    assert db_["quote_preview"]["unit_price_minor"] == 610
    assert db_["quote_preview"]["policy"]["version"] == "B-v1"
    # B's activity does not affect tenant A
    da2 = detail(api, conv_a, alias="alice_a")
    assert da2["quote_preview"]["totals"]["total_minor"] == 258000 and da2["priority_score"] == 75

    # cross-tenant access returns 404 (existence is not disclosed)
    checks = [
        ("get", f"/conversations/{conv_a}", None, "bob_b"),
        ("get", f"/quotes/{qa['id']}", None, "bob_b"),
        ("post", f"/conversations/{conv_a}/quote-preview", {}, "bob_b"),
        ("patch", f"/conversations/{conv_a}/requirements", {"field": "quantity", "value": 1000, "reason": "x"}, "bob_b"),
        ("post", f"/conversations/{conv_a}/takeover", {"reason": "x"}, "bob_b"),
        ("post", f"/conversations/{conv_a}/quotes", {"revision": 2}, "bob_b"),
        ("post", f"/quotes/{qa['id']}/approve", {"content_hash": qa["commercial_hash"]}, "bob_b"),
        ("post", f"/drafts/{draft_a['id']}/approve", {"content_hash": draft_a["content_hash"]}, "bob_b"),
        ("get", f"/jobs/{job_a}", None, "bob_b"),
        ("post", f"/handoffs/{handoff_a}/close", {"resolution": "won", "reason": "x"}, "bob_b"),
        ("post", f"/outbox/{outbox_a}/reconcile", {"reason": "x"}, "bob_b"),
        ("post", f"/decisions/{decision_a}/feedback", {"label": "wrong"}, "bob_b"),
        ("get", f"/conversations/{conv_b}", None, "alice_a"),
        ("get", f"/conversations/{conv_b}", None, "manager_a"),
    ]
    for method, path, body, alias in checks:
        if method == "get":
            r = api.get(path, alias=alias)
        elif method == "patch":
            r = api.patch(path, body, alias=alias)
        else:
            r = api.post(path, body, alias=alias)
        assert r.status_code == 404, (method, path, alias, r.status_code, r.text[:200])
    # lists only show own tenant's conversations; handoffs/outbox scoped too
    assert [c["id"] for c in api.get("/conversations", alias="bob_b", params={"limit": 100}).json()["items"]] == [conv_b]
    convs_a = [c["id"] for c in api.get("/conversations", alias="alice_a", params={"limit": 100}).json()["items"]]
    assert conv_a in convs_a and conv_b not in convs_a
    assert len(api.get("/outbox", alias="bob_b").json()["items"]) == 0
    assert len(api.get("/outbox", alias="alice_a").json()["items"]) == 1
    assert api.get(f"/jobs/{job_a}", alias="alice_a").status_code == 200
    # inbound with another tenant's channel account is rejected
    r = api.post("/inbound", {"channel_account": "demo_mail_a", "external_thread_id": "x", "external_message_id": "x1",
                              "external_contact_id": "x", "body": "hi"}, alias="bob_b")
    assert r.status_code == 404

    # knowledge isolation: tenant B doc with TENANT_B_ONLY never appears for tenant A
    kb_b = api.get("/knowledge", alias="bob_b").json()["items"]
    assert kb_b and any("TENANT_B_ONLY" in d["body"] for d in kb_b)
    kb_a = api.get("/knowledge", alias="alice_a").json()["items"]
    assert kb_a and all("TENANT_B_ONLY" not in d["body"] for d in kb_a)
    with ctx.db.session() as db:
        from app.models import Tenant

        ta = db.query(Tenant).filter(Tenant.slug == "tenant-a").one().id
        tb = db.query(Tenant).filter(Tenant.slug == "tenant-b").one().id
        now = ctx.clock.now(db)
        assert all("TENANT_B_ONLY" not in d["body"] for d in search_knowledge(db, ta, "BTL-500 packaging TENANT_B_ONLY", "BTL-500", "en", now)["docs"])
        b_docs = search_knowledge(db, tb, "BTL-500 packaging TENANT_B_ONLY", "BTL-500", "en", now)["docs"]
        assert b_docs and any("TENANT_B_ONLY" in d["body"] for d in b_docs)
        # B docs are not returned to A even with include_internal (tenant filter first)
        assert all("TENANT_B_ONLY" not in d["body"] for d in search_knowledge(db, ta, "packaging", "BTL-500", "en", now, include_internal=True)["docs"])

    # role boundaries: editors/admins have no conversation body access; metrics are per tenant
    api.login("editor_a")
    assert api.get(f"/conversations/{conv_a}", alias="editor_a").status_code == 403
    assert api.get("/conversations", alias="editor_a").status_code == 403
    api.login("admin_a")
    assert api.get(f"/conversations/{conv_a}", alias="admin_a").status_code == 403
    assert api.get("/audit", alias="admin_a").status_code == 200
    ma = api.get("/metrics/summary", alias="manager_a").json()
    mb = api.get("/metrics/summary", alias="manager_b").json()
    assert ma["funnel"]["quotes_sent"] == 1 and ma["funnel"]["quotes_total"] == 1
    assert mb["funnel"]["quotes_total"] == 0
    # bob's feedback/attack attempts never created confirmations or quotes in A
    assert api.get(f"/quotes/{qa['id']}", alias="alice_a").json()["quote"]["status"] == "SENT"


def _cli(args: list[str], db_url: str | None = None, timeout: int = 120):
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env["APP_ENV"] = "test"
    env["MODEL_MODE"] = "rules"
    env["CLOCK_MODE"] = "demo"
    if db_url:
        env["DATABASE_URL"] = db_url
    p = subprocess.run([sys.executable, "-m", "app", *args], cwd=str(BASE_DIR), env=env,
                       capture_output=True, text=True, timeout=timeout)
    return p


def _json_stdout(p):
    try:
        return json.loads(p.stdout)
    except Exception:
        raise AssertionError(f"non-JSON stdout (rc={p.returncode}): {p.stdout!r}\nSTDERR: {p.stderr[-800:]}")


def test_T34_fresh_migration_seed_backup_restore(tmp_path):
    work = tmp_path / "cli_db"
    work.mkdir()
    db_file = work / "fresh.sqlite3"
    url = "sqlite:///" + db_file.as_posix()

    # doctor before migrate: fails with the exact next command
    p = _cli(["doctor", "--json", "--db", url])
    data = _json_stdout(p)
    assert p.returncode == 1 and data["ok"] is False
    mig = next(c for c in data["checks"] if c["name"] == "database_migrations")
    assert mig["ok"] is False and mig["next_command"] == "python -m app migrate"

    # migrate + seed twice (idempotent)
    p = _cli(["migrate", "--json", "--db", url])
    assert p.returncode == 0, p.stderr
    assert _json_stdout(p)["revision"] == "0003_v2_worker"
    s1 = _json_stdout(_cli(["seed", "--dataset", "trade_demo", "--json", "--db", url]))
    assert s1["created"]["tenants"] == 2 and s1["created"]["users"] == 6
    p = _cli(["seed", "--dataset", "trade_demo", "--json", "--db", url])
    assert p.returncode == 0
    s2 = _json_stdout(p)
    assert all(v == 0 for v in s2["created"].values()), s2
    p = _cli(["doctor", "--json", "--db", url])
    assert p.returncode == 0, p.stdout

    # create real operational data through the same business services
    cfg = Settings.from_env()
    cfg.base_dir = BASE_DIR
    cfg.app_env = "test"
    cfg.database_url = url
    cfg.var_dir_override = tmp_path / "var"
    cfg.clock_mode = "demo"
    cfg.model_mode = "rules"
    ctx = AppContext(cfg)
    from app.api.app import create_app

    api = Api(create_app(cfg, ctx))
    conv_id = two_turns(api, ctx, thread="t_backup", contact="buyer_backup")
    issued = create_and_issue(api, ctx, conv_id)
    approve_dispatch(api, ctx, issued["draft"])
    advance(api, ctx, D)  # followup_1 draft pending
    before = _snapshot(ctx)
    assert before["quotes"] == 1 and before["quote_total"] == 258000 and before["conversations"] == 1
    assert before["followup1_drafts"] == 1 and before["audit"] > 5 and before["outbox_sent"] == 1
    ctx.close()

    backup = work / "backup.sqlite3"
    p = _cli(["backup", "--out", str(backup), "--json", "--db", url])
    assert p.returncode == 0 and backup.exists(), p.stderr
    assert _json_stdout(p)["ok"] is True and backup.stat().st_size > 0

    restored = work / "restored.sqlite3"
    p = _cli(["restore", "--from", str(backup), "--to", str(restored), "--json"])
    assert p.returncode == 0 and restored.exists()
    p = _cli(["restore", "--from", str(backup), "--to", str(restored), "--json"])
    assert p.returncode != 0  # refuses to overwrite without --force

    rcfg = Settings.from_env()
    rcfg.base_dir = BASE_DIR
    rcfg.app_env = "test"
    rcfg.database_url = "sqlite:///" + restored.as_posix()
    rcfg.var_dir_override = tmp_path / "var_restored"
    rcfg.clock_mode = "demo"
    rcfg.model_mode = "rules"
    rctx = AppContext(rcfg)
    after = _snapshot(rctx)
    assert after == before
    # restored database still serves conversations/audit and can run the worker
    rapi = Api(create_app(rcfg, rctx))
    d = detail(rapi, conv_id)
    assert d["quotes"][0]["total_minor"] == 258000 and d["quotes"][0]["status"] == "SENT"
    assert any(e["field"] == "quantity" for e in d["evidence"])
    audit_r = rapi.get("/audit", alias="manager_a", params={"limit": 100})
    assert audit_r.status_code == 200 and audit_r.json()["total"] >= before["audit"]
    assert any(a["action"] == "quote.sent" for a in audit_r.json()["items"])
    drain(rctx)
    rctx.close()

    # migration upgrade/downgrade/upgrade cycle on another fresh database
    url2 = "sqlite:///" + (work / "cycle.sqlite3").as_posix()
    assert _cli(["migrate", "--json", "--db", url2]).returncode == 0
    p = _cli(["migrate", "--downgrade", "--json", "--db", url2])
    assert p.returncode == 0 and _json_stdout(p)["revision"] is None
    with __import__("sqlite3").connect(work / "cycle.sqlite3") as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "conversations" not in tables and "quotes" not in tables
    assert _cli(["migrate", "--json", "--db", url2]).returncode == 0
    with __import__("sqlite3").connect(work / "cycle.sqlite3") as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"conversations", "quotes", "outbox", "alembic_version"}.issubset(tables)


def _snapshot(ctx) -> dict:
    from app.models import AuditEvent, Contact, Conversation, Draft, Job, Message, Outbox, Quote, SinkReceipt, Tenant, User

    with ctx.db.session() as db:
        return {
            "tenants": db.query(Tenant).count(),
            "users": db.query(User).count(),
            "conversations": db.query(Conversation).count(),
            "messages": db.query(Message).count(),
            "quotes": db.query(Quote).count(),
            "quote_total": sum(q.total_minor for q in db.query(Quote).all()),
            "quote_statuses": sorted(q.status for q in db.query(Quote).all()),
            "followup1_drafts": db.query(Draft).filter(Draft.purpose == "followup_1", Draft.status == "PENDING_APPROVAL").count(),
            "drafts": db.query(Draft).count(),
            "jobs": db.query(Job).count(),
            "jobs_pending": db.query(Job).filter(Job.state == "PENDING").count(),
            "outbox_sent": db.query(Outbox).filter(Outbox.status == "SENT").count(),
            "receipts": db.query(SinkReceipt).count(),
            "contacts": db.query(Contact).count(),
            "audit": db.query(AuditEvent).count(),
        }


def test_T35b_pages_and_assets_served(api, ctx):
    r = api.c.get("/")
    assert r.status_code == 200 and "TradeDesk Agent" in r.text and "identity-cards" in r.text
    js = api.c.get("/static/app.js")
    css = api.c.get("/static/app.css")
    assert js.status_code == 200 and "function init" in js.text
    assert css.status_code == 200 and ".layout" in css.text
    # v2: unsafe production config (demo routes, demo clock, sqlite) is refused at startup; with demo routes
    # explicitly disabled the endpoints do not exist at all (404, not just hidden)
    s = make_ctx(tmp_path=Path(__import__("tempfile").mkdtemp()), app_env="production", clock_mode="system")
    try:
        from app.config import ConfigError as _CE

        raised = False
        try:
            create_app(s.settings, s)
        except _CE:
            raised = True
        assert raised
    finally:
        s.close()
    s = make_ctx(tmp_path=Path(__import__("tempfile").mkdtemp()), app_env="demo", clock_mode="demo",
                 demo_routes_enabled=False)
    try:
        papi = Api(create_app(s.settings, s))
        r = papi.c.post("/api/v1/demo/session", json={"alias": "alice_a"})
        assert r.status_code == 404
        r = papi.c.get("/api/v1/demo/identities")
        assert r.status_code == 404
    finally:
        s.close()
    # config guard: demo clock forbidden outside demo/test
    from app.config import ConfigError

    old = os.environ.get("APP_ENV")
    os.environ["APP_ENV"] = "production"
    os.environ["CLOCK_MODE"] = "demo"
    try:
        try:
            Settings.from_env()
            raise AssertionError("expected ConfigError for demo clock in production")
        except ConfigError:
            pass
    finally:
        if old is None:
            os.environ.pop("APP_ENV", None)
        else:
            os.environ["APP_ENV"] = old


def test_T36_logs_no_body_or_secrets_trace_and_csv_formula_safety(api, ctx):
    conv_id = two_turns(api, ctx, thread="t_obs", contact="buyer_obs")
    issued = create_and_issue(api, ctx, conv_id)
    approve_dispatch(api, ctx, issued["draft"])
    d = detail(api, conv_id)
    decision_trace = d["decisions"][0]["trace_id"]
    assert decision_trace

    log_file = ctx.settings.log_dir / "app.jsonl"
    assert log_file.exists()
    raw_logs = log_file.read_text(encoding="utf-8")
    # no customer bodies, names, emails, phones or secrets in runtime logs
    needles = ["stainless bottles", "Standard individual boxes", "buyers.example", "Hans Mueller", "sk-test", "api_key"]
    for needle in needles:
        assert needle not in raw_logs, f"leaked content in logs: {needle}"
    lines = [json.loads(x) for x in raw_logs.splitlines() if x.strip()]
    assert lines and all("timestamp" in l and "level" in l and "step" in l for l in lines)
    assert any(l.get("step") == "http" and l.get("path") == "/api/v1/inbound" for l in lines)

    # trace API: manager sees own tenant chain; salesperson forbidden; other tenant gets no records
    r = api.get(f"/traces/{decision_trace}", alias="manager_a")
    assert r.status_code == 200
    body = r.json()
    assert body["decisions"] and body["decisions"][0]["trace_id"] == decision_trace
    assert all(l.get("tenant_ref") == ctx_tenant_id(ctx)[:8] for l in body["logs"])
    assert len(body["logs"]) >= 1
    assert api.get(f"/traces/{decision_trace}", alias="alice_a").status_code == 403
    r_b = api.get(f"/traces/{decision_trace}", alias="manager_b")
    assert r_b.status_code == 200 and r_b.json()["decisions"] == [] and r_b.json()["logs"] == []

    # CLI trace command follows the chain
    p = _cli(["trace", "--trace-id", decision_trace, "--json", "--db", ctx.settings.resolved_database_url])
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["trace_id"] == decision_trace and out["decisions"] and out["runs"]

    # error envelope always carries trace_id + header
    r = api.get("/conversations/does-not-exist", alias="alice_a")
    assert r.status_code == 404 and r.json()["trace_id"] and r.headers.get("X-Trace-Id")
    r = api.post("/demo/clock/advance", {"seconds": -5}, alias="alice_a")
    assert r.status_code == 400 and r.json()["code"] == "INVALID_SECONDS" and r.json()["trace_id"]

    # CSV export neutralises spreadsheet formulas and omits full email addresses
    s2 = send_inbound(api, ctx, "m_001", "Hi, could you quote 100 white 500 ml bottles?",
                      thread="t_csv", contact="buyer_csv", contact_name="=cmd|' /C calc'!A0")
    r = api.get("/export/conversations.csv", alias="alice_a")
    assert r.status_code == 200 and "text/csv" in r.headers["content-type"]
    text = r.content.decode("utf-8")
    lines_csv = text.splitlines()
    assert lines_csv[0].startswith("conversation_id,contact_name")
    row = next(l for l in lines_csv if s2["conversation_id"] in l)
    assert "'=cmd" in row and ",=cmd" not in row
    assert "buyers.example" not in text
    # audit includes export event
    ar = api.get("/audit", alias="manager_a", params={"action": "export.conversations_csv"})
    assert ar.status_code == 200 and ar.json()["total"] >= 1


def ctx_tenant_id(ctx) -> str:
    from app.models import Tenant

    with ctx.db.session() as db:
        return db.query(Tenant).filter(Tenant.slug == "tenant-a").one().id
