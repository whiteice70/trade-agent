"""P20 SSE cursor/reconnect/withdrawal, observability redaction, allowlist + tenant/global pause (local levels)."""
from __future__ import annotations

import json
import time
import uuid

import httpx
import pytest
from sqlalchemy import text

from app.api.app import create_app
from app.db import tenant_scope
from app.models import DeliveryAttempt, EventStream, Job, Outbox, Tenant
from app.observability.tracing import recorded_spans
from app.utils import utcnow
from tests.v2.helpers import (
    ApiV2, admin_session, add_graph_channel, approve_dispatch_v2, create_and_issue, send_inbound_v2, two_turns_v2,
)

MAILBOX = "sales@demo.example"


@pytest.fixture
def graph_ctx(pg_ctx_factory, graph_stub, graph_admin):
    def make(**kw):
        base = dict(
            outbound_mode="graph", outbound_enabled=True, outbound_recipient_allowlist="buyers.example",
            graph_mail_base_url=graph_stub["url"], graph_mail_token="graph-stub-token-1234567890",
            graph_mail_mailbox=MAILBOX, graph_delta_page_size=50, cursor_encryption_key="test-cursor-key-0123456789abcdef",
            broker_url="",
        )
        base.update(kw)
        ctx = pg_ctx_factory(**base)
        ctx._graph_acct = add_graph_channel(ctx, "tenant-a", MAILBOX)
        return ctx

    return make


def _api(ctx):
    return ApiV2(create_app(ctx.settings, ctx), ctx)


def _parse_sse(text: str) -> list[dict]:
    events = []
    cur = {}
    for line in text.splitlines():
        if line.startswith("id: "):
            cur["id"] = int(line[3:])
        elif line.startswith("event: "):
            cur["event"] = line[7:]
        elif line.startswith("data: "):
            cur["data"] = json.loads(line[6:])
        elif line == "" and cur:
            events.append(cur)
            cur = {}
    return events


# ------------------------------------------------------------------ P20
def test_P20_sse_cursor_reconnect_resync_and_no_content_leak(pg_ctx_factory):
    ctx = pg_ctx_factory(event_retention_seconds=3600)
    api = _api(ctx)
    send_inbound_v2(api, ctx, "m20_1", "Hi, could you quote 600 black 500 ml stainless bottles?",
                    thread="t20", contact="buyer20", account="demo_mail_a")
    r = api.raw_get("/api/v2/events?once=1", alias="alice_a")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    evs = _parse_sse(r.text)
    assert any(e["event"] == "conversation.updated" for e in evs), r.text
    first = evs[-1]
    assert first["id"] > 0 and first["data"]["object_type"] == "conversation"
    # only references/versions are streamed: no customer body, email, subject or secrets
    for needle in ("stainless", "buyer20@", "buyers.example", "600 black", "Hans", "sk-"):
        assert needle not in r.text
    assert set(first["data"].keys()) == {"id", "type", "object_type", "object_id", "version", "payload", "created_at"}
    assert set(first["data"]["payload"].keys()) <= {"stage", "control_mode", "next_action", "priority_score", "version", "status", "delivery_status"}

    # reconnect with Last-Event-ID: only newer events are returned
    send_inbound_v2(api, ctx, "m20_2", "Standard individual boxes, shipping to Germany. Please send a formal quote.",
                    thread="t20", contact="buyer20", account="demo_mail_a")
    r2 = api.raw_get("/api/v2/events?once=1", alias="alice_a", headers={"Last-Event-ID": str(first["id"])})
    evs2 = _parse_sse(r2.text)
    assert evs2 and all(e["id"] > first["id"] for e in evs2)
    assert any(e["event"] == "conversation.updated" for e in evs2)
    # no new events -> explicit empty heartbeat comment (client can keep waiting / fall back to polling)
    last_id = evs2[-1]["id"]
    r3 = api.raw_get("/api/v2/events?once=1", alias="alice_a", headers={"Last-Event-ID": str(last_id)})
    assert r3.text.strip() == ": no-events"

    # cursor expired (events newer than the client's cursor are older than retention) -> resync signal
    db = admin_session(ctx)
    db.execute(text("UPDATE event_stream SET created_at = :old WHERE id > :fid"),
               {"old": utcnow().replace(year=utcnow().year - 1), "fid": first["id"]})
    db.commit()
    db.close()
    r4 = api.raw_get("/api/v2/events?once=1", alias="alice_a", headers={"Last-Event-ID": str(first["id"])})
    evs4 = _parse_sse(r4.text)
    assert evs4 and evs4[0]["event"] == "resync" and evs4[0]["data"]["reason"] == "cursor_expired"

    # tenant isolation: tenant-b users never receive tenant-a's events; SSE identity is still required
    assert _parse_sse(api.raw_get("/api/v2/events?once=1", alias="bob_b").text) == []
    from fastapi.testclient import TestClient

    assert TestClient(api.app).get("/api/v2/events?once=1").status_code == 401

    # concurrent edit conflict: stale expected_version -> 409 with next_action, current state not overwritten
    d = api.get(f"/api/v2/conversations/{[e for e in evs][0]['data']['object_id']}").json()
    rev = d["version"]
    okpatch = api.patch(f"/conversations/{d['id']}/requirements",
                        {"field": "packaging", "value": "standard_box", "reason": "manual",
                         "expected_version": rev}, alias="manager_a")
    assert okpatch.status_code == 200, okpatch.text
    stale = api.patch(f"/conversations/{d['id']}/requirements",
                      {"field": "packaging", "value": "bulk", "reason": "stale edit",
                       "expected_version": rev}, alias="manager_a")
    assert stale.status_code == 409
    assert stale.json()["code"] in ("STALE_VERSION", "VERSION_CONFLICT", "STALE_VERSION_CONFLICT") or "STALE" in stale.json()["code"]
    fresh = api.get(f"/api/v2/conversations/{d['id']}").json()
    assert fresh["requirement"]["fields"]["packaging"] == "standard_box"  # stale edit did not overwrite newer value


# ------------------------------------------------------------------ P23 (local subset: metrics/traces/log redaction)
def test_P23_metrics_traces_and_logs_contain_no_customer_content(pg_ctx_factory, tmp_path):
    ctx = pg_ctx_factory(tracing_enabled=True, metrics_enabled=True, release_version="v2-test",
                         max_external_cost_usd_per_day=0.9)
    api = _api(ctx)
    secret_body = "CONFIDENTIAL-BODY-9f3a please quote 600 black 500 ml stainless bottles"
    send_inbound_v2(api, ctx, "m23", secret_body, thread="t23", contact="buyer23", account="demo_mail_a",
                    drain_after=True)
    # Prometheus endpoint: business counters/histograms present, no body/email/secret, bounded labels
    m = api.c.get("/metrics")
    assert m.status_code == 200 and "text/plain" in m.headers["content-type"]
    mt = m.text
    for metric in ("trade_http_requests_total", "trade_http_request_duration_seconds", "trade_inbound_received_total",
                   "trade_inbound_to_next_action_seconds", "trade_jobs_total"):
        assert metric in mt, metric
    for needle in ("CONFIDENTIAL-BODY", "buyer23", "buyers.example", "stainless", "sk-", "tenant-a"):
        assert needle not in mt, needle
    # OpenTelemetry spans recorded in memory (tracing enabled): attrs whitelisted, no customer text
    spans = recorded_spans()
    assert any(s["name"] == "job.execute" for s in spans), spans
    blob = json.dumps(spans, ensure_ascii=False, default=str)
    for needle in ("CONFIDENTIAL-BODY", "buyer23", "buyers.example", "stainless", "600 black"):
        assert needle not in blob, needle
    for s in spans:
        for k in s["attributes"]:
            assert k in ("job_id", "kind", "tenant_ref", "trace_id", "error.type", "status_code", "method", "route_group")
    # structured logs: contain trace_id + durations but never bodies/emails/keys
    log_dir = ctx.settings.log_dir
    raw_logs = "".join(p.read_text(encoding="utf-8", errors="ignore") for p in log_dir.glob("*") if p.is_file()) if log_dir.exists() else ""
    assert "CONFIDENTIAL-BODY" not in raw_logs and "buyer23" not in raw_logs and "stainless" not in raw_logs
    assert "trace_id" in raw_logs
    # alert condition exposed through budget ledger: 80% threshold computed from exact micros
    from app.v2.usage import BudgetV2

    db = admin_session(ctx)
    ta = db.query(Tenant).filter(Tenant.slug == "tenant-a").one().id
    db.close()
    b = BudgetV2(ctx, ta, 1_000_000)
    b.reserve("alert-op", 800_000)
    st = b.status()
    assert st["used_pct"] == 80.0 and st["alert_80"] is True and st["alert"] == "80% 提醒"


# ------------------------------------------------------------------ P24 (local: allowlist + tenant pause/resume)
def test_P24_allowlist_blocks_non_test_recipient_and_tenant_pause_stops_new_submissions(graph_ctx, graph_admin):
    ctx = graph_ctx(outbound_recipient_allowlist="allowed-only.example")
    api = _api(ctx)
    conv = two_turns_v2(api, ctx, thread="t24a", contact="buyer24a", account=MAILBOX)
    issued = create_and_issue(api, ctx, conv)
    data = approve_dispatch_v2(api, ctx, issued["draft"])
    ob_id = data["outbox"]["id"]
    db = admin_session(ctx)
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "CANCELLED" and ob.blocked_reason == "RECIPIENT_NOT_ALLOWLISTED"
    assert db.query(DeliveryAttempt).count() == 0 and db.query(Outbox).filter(Outbox.status == "SENT").count() == 0
    db.close()
    assert len(graph_admin["state"]()["submissions"]) == 0

    # allowlist configured for the test domain: delivery succeeds normally
    ctx.settings.outbound_recipient_allowlist = "buyers.example"
    conv2 = two_turns_v2(api, ctx, thread="t24b", contact="buyer24b", account=MAILBOX)
    issued2 = create_and_issue(api, ctx, conv2)
    approve_dispatch_v2(api, ctx, issued2["draft"])
    db = admin_session(ctx)
    assert db.query(Outbox).filter(Outbox.status == "SENT", Outbox.delivery_status == "SENT").count() == 1
    db.close()
    assert len(graph_admin["state"]()["submissions"]) == 1

    # pause: only authorised tenant_admin may pause, with a reason; queued delivery is cancelled and never sent
    conv3 = two_turns_v2(api, ctx, thread="t24c", contact="buyer24c", account=MAILBOX)
    issued3 = create_and_issue(api, ctx, conv3)
    d3 = api.post(f"/drafts/{issued3['draft']['id']}/approve",
                  {"content_hash": issued3["draft"]["content_hash"], "expected_version": issued3["draft"]["version"],
                   "reason": "ok"}, alias="alice_a")
    assert d3.status_code == 200
    queued3 = api.post(f"/drafts/{issued3['draft']['id']}/dispatch",
                       {"content_hash": issued3["draft"]["content_hash"], "expected_version": issued3["draft"]["version"]},
                       alias="alice_a")
    assert queued3.status_code == 202
    ob3_id = queued3.json()["outbox"]["id"]
    # RBAC: salesperson cannot pause; tenant_admin cannot read conversation detail but can pause
    assert api.post("/api/v2/tenants/current/pause-outbound", {"reason": "not allowed"}, alias="alice_a").status_code == 403
    assert api.post("/api/v2/tenants/current/pause-outbound", {"reason": "x"}, alias="admin_a").status_code == 400
    pr = api.post("/api/v2/tenants/current/pause-outbound", {"reason": "演练：紧急停发"}, alias="admin_a")
    assert pr.status_code == 200 and pr.json()["outbound_enabled"] is False and pr.json()["cancelled_queued"] >= 1
    db = admin_session(ctx)
    ob3 = db.get(Outbox, ob3_id)
    assert ob3.delivery_status == "CANCELLED" and ob3.blocked_reason == "TENANT_OUTBOUND_PAUSED"
    # new approval+dispatch after pause: worker blocks before creating any delivery attempt / provider call
    conv4 = two_turns_v2(api, ctx, thread="t24d", contact="buyer24d", account=MAILBOX)
    issued4 = create_and_issue(api, ctx, conv4)
    submits_before = len(graph_admin["state"]()["submissions"])
    data4 = approve_dispatch_v2(api, ctx, issued4["draft"])
    ob4 = db.get(Outbox, data4["outbox"]["id"]) if False else None
    db.close()
    db = admin_session(ctx)
    ob4 = db.get(Outbox, data4["outbox"]["id"])
    assert ob4.delivery_status == "CANCELLED" and ob4.blocked_reason == "TENANT_OUTBOUND_PAUSED"
    assert db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob4.id).count() == 0
    db.close()
    assert len(graph_admin["state"]()["submissions"]) == submits_before  # no new provider submission

    # resume requires explicit confirmation; old backlog is NOT resent automatically
    assert api.post("/api/v2/tenants/current/resume-outbound", {"reason": "恢复"}, alias="admin_a").status_code == 400
    rr = api.post("/api/v2/tenants/current/resume-outbound", {"reason": "演练结束恢复", "confirm": True}, alias="admin_a")
    assert rr.status_code == 200 and rr.json()["outbound_enabled"] is True
    assert len(graph_admin["state"]()["submissions"]) == submits_before  # still nothing resent
    db = admin_session(ctx)
    assert db.get(Outbox, ob3_id).delivery_status in ("CANCELLED",)
    assert db.get(Outbox, ob4.id).delivery_status == "CANCELLED"
    db.close()
    # a fresh approval after resume flows normally
    conv5 = two_turns_v2(api, ctx, thread="t24e", contact="buyer24e", account=MAILBOX)
    issued5 = create_and_issue(api, ctx, conv5)
    approve_dispatch_v2(api, ctx, issued5["draft"])
    assert len(graph_admin["state"]()["submissions"]) == submits_before + 1
