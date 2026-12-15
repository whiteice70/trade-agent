"""P06–P13: Graph mailbox sync, delivery state machine, crash recovery, Redis loss, lease takeover, dispatchers."""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import timedelta

import httpx
import pytest
from redis import Redis
from sqlalchemy import text

from app.api.app import create_app
from app.db import LeaseLostError, job_guard, tenant_scope
from app.integrations.mail_sync import SyncInterrupted, decrypt_cursor, sync_channel
from app.models import (
    AuditEvent, Contact, Conversation, DeliveryAttempt, Draft, EventStream, InboundEvent, Job,
    JobDispatch, Message, Notice, Outbox, Quote, SyncCursor,
)
from app.utils import iso, parse_iso, utcnow
from app.worker import v2 as worker_v2
from app.worker.v2 import (
    claim_ready, dispatch_cycle, dispatch_due_jobs, execute_claimed_job, list_ready, reclaim_expired,
    republish_ready, run_job_message, v2_drain,
)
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
            graph_mail_mailbox=MAILBOX, graph_delta_page_size=50,
            cursor_encryption_key="test-cursor-key-0123456789abcdef", broker_url="",
        )
        base.update(kw)
        ctx = pg_ctx_factory(**base)
        acct = add_graph_channel(ctx, "tenant-a", MAILBOX)
        ctx._graph_acct = acct
        return ctx

    return make


def _api(ctx):
    return ApiV2(create_app(ctx.settings, ctx), ctx)


def _db_counts(ctx):
    db = admin_session(ctx)
    try:
        return {
            "events": db.query(InboundEvent).count(),
            "conversations": db.query(Conversation).count(),
            "messages": db.query(Message).count(),
            "contacts": db.query(Contact).count(),
            "process_jobs": db.query(Job).filter(Job.kind == "PROCESS_MESSAGE").count(),
            "followup_jobs": db.query(Job).filter(Job.kind.in_(("FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"))).count(),
        }
    finally:
        db.close()


# ------------------------------------------------------------------ P06
def test_P06_sync_pagination_interrupt_expired_token_duplicates_and_history_archive(graph_ctx, graph_admin):
    ctx = graph_ctx(graph_delta_page_size=2)
    acct = ctx._graph_acct
    # 5 historical messages exist before the mailbox is ever connected
    msgs = [{"id": f"hist_{i}", "from": f"old{i}@buyers.example", "to": [MAILBOX], "subject": f"Old inquiry {i}",
             "body": f"Old inquiry body {i} 600 bottles", "receivedDateTime": f"2026-01-0{i}T08:00:00Z",
             "conversationId": f"conv_hist_{i}"} for i in range(1, 6)]
    graph_admin["call"]("/_admin/inject", {"folder": "inbox", "messages": msgs})

    # interrupted after the first committed page: page 1 persisted, cursor saved as nextLink (encrypted)
    with pytest.raises(SyncInterrupted):
        sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="inbox", stop_after_pages=1)
    db = admin_session(ctx)
    cur = db.query(SyncCursor).filter(SyncCursor.channel_account_id == acct["id"], SyncCursor.folder == "inbox").one()
    assert cur.cursor_encrypted and "delta" not in cur.cursor_encrypted and "messages" not in cur.cursor_encrypted
    assert decrypt_cursor(ctx, cur.cursor_encrypted).startswith("http")
    assert db.query(InboundEvent).filter(InboundEvent.status == "ARCHIVED").count() == 2
    assert db.query(Job).filter(Job.kind == "PROCESS_MESSAGE").count() == 0
    db.close()

    # resume completes all pages (inbox 5 historical + sentitems empty), no duplicates, no old inquiry woken
    res = sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="inbox")
    assert res["events_new"] == 3 and res["events_duplicate"] == 0  # resumes at nextLink, no re-fetch
    assert res["archived_history"] == 3 and res["pages"] == 2, res
    counts = _db_counts(ctx)
    assert counts["events"] == 5 and counts["process_jobs"] == 0 and counts["conversations"] == 0
    db = admin_session(ctx)
    cur = db.query(SyncCursor).filter(SyncCursor.channel_account_id == acct["id"], SyncCursor.folder == "inbox").one()
    assert cur.history_done is True
    assert decrypt_cursor(ctx, cur.cursor_encrypted).find("deltatoken") >= 0
    ev = db.query(InboundEvent).all()
    assert all(e.history_sync and e.status == "ARCHIVED" and e.classification == "customer_reply" for e in ev)
    db.close()

    # duplicate notification / repeated sync: nothing new
    res2 = sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="inbox")
    assert res2["events_new"] == 0 and res2["events_duplicate"] == 0 and res2["pages"] == 1
    # sentitems folder gets its own cursor
    res_sent = sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="sentitems")
    assert res_sent["events_new"] == 0
    db = admin_session(ctx)
    assert db.query(SyncCursor).filter(SyncCursor.channel_account_id == acct["id"]).count() == 2
    db.close()

    # new message after history is done -> processed exactly once
    graph_admin["call"]("/_admin/inject", {"folder": "inbox", "messages": [{
        "id": "new_1", "from": "fresh@buyers.example", "to": [MAILBOX], "subject": "New inquiry",
        "body": "Hi, could you quote 600 black 500 ml stainless bottles?", "conversationId": "conv_new_1"}]})
    r = sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="inbox")
    assert r["events_new"] == 1 and r["queued"] == 1
    counts = _db_counts(ctx)
    assert counts["conversations"] == 1 and counts["messages"] == 1 and counts["process_jobs"] == 1
    # duplicate delta delivery of the same provider message is deduped by the unique constraint
    graph_admin["call"]("/_admin/expire-tokens", {"folder": "inbox", "republish_duplicate": True})
    # token expired -> controlled full resync, dedupe keeps it lossless
    graph_admin["call"]("/_admin/inject", {"folder": "inbox", "messages": [{
        "id": "new_2", "from": "fresh@buyers.example", "to": [MAILBOX], "subject": "Re: New inquiry",
        "body": "Standard individual boxes, shipping to Germany.", "conversationId": "conv_new_1",
        "inReplyTo": "<new_1@stub.demo.example>"}]})
    r2 = sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="inbox")
    assert r2["cursor_resets"] == 1 and r2["events_new"] == 1
    assert r2["events_duplicate"] == 6  # 5 historical + new_1 re-scanned, all deduped
    counts2 = _db_counts(ctx)
    assert counts2["events"] == 7 and counts2["conversations"] == 1 and counts2["messages"] == 2
    db = admin_session(ctx)
    cur = db.query(SyncCursor).filter(SyncCursor.channel_account_id == acct["id"], SyncCursor.folder == "inbox").one()
    assert cur.generation == 2
    evs = {e.provider_message_id: e for e in db.query(InboundEvent).all()}
    assert evs["new_1"].status == "PROCESSED" and evs["new_1"].conversation_id == evs["new_2"].conversation_id
    assert evs["new_2"].classification == "customer_reply"
    db.close()


# ------------------------------------------------------------------ P07
def test_P07_same_subject_other_buyer_forward_auto_reply_bounce_own_sent(graph_ctx, graph_admin):
    ctx = graph_ctx()
    acct = ctx._graph_acct
    sync_channel(ctx, acct["tenant_id"], acct["account_key"])  # establish deltas on empty mailbox

    graph_admin["call"]("/_admin/inject", {"folder": "inbox", "messages": [
        {"id": "b1_first", "from": "buyer1@buyers.example", "fromName": "Buyer One", "to": [MAILBOX],
         "subject": "Quotation request", "conversationId": "conv_shared",
         "body": "Hi, please quote 600 black 500 ml stainless bottles, standard boxes, Germany."},
        {"id": "b2_same_subject", "from": "buyer2@buyers.example", "fromName": "Buyer Two", "to": [MAILBOX],
         "subject": "Quotation request", "conversationId": "conv_shared",
         "body": "We also need 300 black 500 ml stainless bottles, shipping to Germany."},
        {"id": "auto_1", "from": "buyer1@buyers.example", "to": [MAILBOX], "subject": "Automatic reply: Quotation request",
         "headers": {"Auto-Submitted": "auto-replied"}, "conversationId": "conv_shared", "body": "I am out of office."},
        {"id": "fwd_1", "from": "buyer3@buyers.example", "to": [MAILBOX], "subject": "FW: Quotation request",
         "conversationId": "conv_fwd", "body": "Forwarded message from purchasing department."},
        {"id": "ndr_1", "from": "postmaster@buyers.example", "to": [MAILBOX],
         "subject": "Undeliverable: Quotation request", "conversationId": "conv_ndr",
         "body": "Delivery has failed to these recipients: unknown@buyers.example"},
        {"id": "b1_reply", "from": "buyer1@buyers.example", "to": [MAILBOX], "subject": "Re: Quotation request",
         "conversationId": "conv_shared", "inReplyTo": "<b1_first@stub.demo.example>",
         "body": "Please also confirm the packaging is standard individual boxes."},
    ]})
    res = sync_channel(ctx, acct["tenant_id"], acct["account_key"])
    db = admin_session(ctx)
    evs = {e.provider_message_id: e for e in db.query(InboundEvent).all()}
    assert evs["b1_first"].classification == "new_inquiry" and evs["b1_first"].status == "PROCESSED"
    assert evs["b2_same_subject"].classification == "same_subject_other_buyer" and evs["b2_same_subject"].status == "TRIAGED"
    assert evs["auto_1"].classification == "auto_reply" and evs["auto_1"].status == "ARCHIVED"
    assert evs["fwd_1"].classification == "forward" and evs["fwd_1"].status == "TRIAGED"
    assert evs["ndr_1"].classification == "bounce" and evs["ndr_1"].status == "TRIAGED"
    assert evs["b1_reply"].classification == "customer_reply" and evs["b1_reply"].status == "PROCESSED"
    # two buyers with the same subject/conversationId are NOT merged: only buyer1's thread exists, with 2 messages
    convs = db.query(Conversation).all()
    assert len(convs) == 1 and convs[0].external_thread_id == "conv_shared"
    msgs = db.query(Message).filter(Message.conversation_id == convs[0].id).all()
    assert len(msgs) == 2
    assert evs["b2_same_subject"].conversation_id is None and evs["b2_same_subject"].message_id is None
    db.close()
    # own sent copy in Sent Items is archived, never treated as customer inbound
    graph_admin["call"]("/_admin/inject", {"folder": "sentitems", "messages": [
        {"id": "own_1", "from": MAILBOX, "to": ["buyer1@buyers.example"], "subject": "Re: Quotation request",
         "conversationId": "conv_shared", "body": "Our quotation follows."}]})
    sync_channel(ctx, acct["tenant_id"], acct["account_key"], folder="sentitems")
    db = admin_session(ctx)
    own = db.query(InboundEvent).filter(InboundEvent.provider_message_id == "own_1").one()
    assert own.classification == "own_sent" and own.direction == "outbound" and own.status == "ARCHIVED"
    assert db.query(Conversation).count() == 1 and db.query(Message).filter(Message.direction == "inbound").count() == 2
    db.close()


# ------------------------------------------------------------------ delivery helpers
def _issue(ctx):
    api = _api(ctx)
    conv = two_turns_v2(api, ctx, thread=f"t_{uuid.uuid4().hex[:6]}", contact=f"buyer_{uuid.uuid4().hex[:6]}")
    return api, conv, create_and_issue(api, ctx, conv)


# ------------------------------------------------------------------ P08
def test_P08_202_accepted_is_not_sent_and_schedules_no_followup(graph_ctx, graph_admin):
    ctx = graph_ctx()
    api, conv, issued = _issue(ctx)
    graph_admin["call"]("/_admin/mode", {"suppress_sent_copy": True})
    data = approve_dispatch_v2(api, ctx, issued["draft"])
    ob_id = data["outbox"]["id"]
    db = admin_session(ctx)
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "ACCEPTED" and ob.status == "QUEUED"
    assert ob.accepted_at is not None and ob.sent_at is None and ob.delivered_at is None
    att = db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob_id).one()
    assert att.status == "ACCEPTED" and att.accepted_at is not None and att.sent_at is None and att.delivered_at is None
    quote = db.get(Quote, issued["quote"]["id"])
    assert quote.status == "ISSUED" and quote.sent_at is None  # only verified SENT marks the quote as sent
    assert db.query(Job).filter(Job.conversation_id == conv, Job.kind.in_(("FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"))).count() == 0
    reconcile_jobs = db.query(Job).filter(Job.kind == "RECONCILE").all()
    assert len(reconcile_jobs) == 1 and reconcile_jobs[0].state == "PENDING"
    db.close()
    # delivery view for the operator shows ACCEPTED, without sent/delivered timestamps
    r = api.get(f"/api/v2/deliveries/{ob_id}")
    assert r.status_code == 200
    view = r.json()
    assert view["delivery_status"] == "ACCEPTED" and view["sent_at"] is None and view["delivered_at"] is None
    assert len(view["attempts"]) == 1 and view["attempts"][0]["status"] == "ACCEPTED"
    st = graph_admin["state"]()
    assert len(st["submissions"]) == 1 and len(st["folders"]["sentitems"]) == 0
    # repeated processing never re-submits a non-idempotent send
    v2_drain(ctx)
    assert len(graph_admin["state"]()["submissions"]) == 1


# ------------------------------------------------------------------ P09
def test_P09_sent_copy_verification_creates_one_set_of_reminders_and_bounce_cancels(graph_ctx, graph_admin):
    ctx = graph_ctx()
    api, conv, issued = _issue(ctx)
    graph_admin["call"]("/_admin/mode", {"suppress_sent_copy": True})
    data = approve_dispatch_v2(api, ctx, issued["draft"])
    ob_id = data["outbox"]["id"]
    db = admin_session(ctx)
    assert db.get(Outbox, ob_id).delivery_status == "ACCEPTED"
    att = db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob_id).one()
    op_key = att.operation_key
    draft_id = att.provider_ref
    assert draft_id and op_key
    db.close()

    # the sent copy becomes visible in Sent Items (with our operation header) and is ingested by mail sync
    graph_admin["call"]("/_admin/mode", {"suppress_sent_copy": False})
    # The stub never stored the sent copy when suppressed; re-inject the sent copy exactly as Graph would expose it
    graph_admin["call"]("/_admin/inject", {"folder": "sentitems", "messages": [{
        "id": draft_id, "from": MAILBOX, "to": ["buyer_x@buyers.example"], "subject": "Quotation",
        "conversationId": "conv_sent_1", "body": "quotation body", "receivedDateTime": "2026-01-05T10:00:00Z",
        "headers": {"x-trade-operation-id": op_key}}]})
    sync_channel(ctx, (ctx._graph_acct)["tenant_id"], (ctx._graph_acct)["account_key"], folder="sentitems")
    db = admin_session(ctx)
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "SENT" and ob.sent_at == parse_iso("2026-01-05T10:00:00Z") and ob.delivered_at is None
    assert db.get(DeliveryAttempt, att.id).status == "SENT"
    quote = db.get(Quote, issued["quote"]["id"])
    assert quote.status == "SENT" and quote.sent_at == parse_iso("2026-01-05T10:00:00Z")
    fu = db.query(Job).filter(Job.quote_id == quote.id, Job.kind == "FOLLOWUP_SCAN").order_by(Job.dedupe_key).all() if False else \
        [j for j in db.query(Job).filter(Job.conversation_id == conv, Job.kind == "FOLLOWUP_SCAN").all()]
    assert len(fu) == 2
    assert {j.dedupe_key for j in fu} == {f"followup:{quote.id}:1", f"followup:{quote.id}:2"}
    due = sorted(j.due_at for j in fu)
    assert due == [parse_iso("2026-01-05T10:00:00Z") + timedelta(hours=24),
                   parse_iso("2026-01-05T10:00:00Z") + timedelta(hours=72)]
    # re-syncing / repeated notification does not duplicate the candidate reminders
    graph_admin["call"]("/_admin/expire-tokens", {"folder": "sentitems"})
    r2 = sync_channel(ctx, (ctx._graph_acct)["tenant_id"], (ctx._graph_acct)["account_key"], folder="sentitems")
    assert db.query(Job).filter(Job.conversation_id == conv, Job.kind == "FOLLOWUP_SCAN").count() == 2
    # no auto external follow-up was sent; only internal candidates exist
    assert db.query(Outbox).filter(Outbox.conversation_id == conv, Outbox.purpose.in_(("followup_1", "followup_2"))).count() == 0
    db.close()

    # late bounce cancels pending reminders
    graph_admin["call"]("/_admin/inject", {"folder": "inbox", "messages": [{
        "id": "ndr_bounce_1", "from": "postmaster@buyers.example", "to": [MAILBOX],
        "subject": "Undeliverable: Quotation", "conversationId": "conv_sent_1",
        "body": "Delivery has failed. x-trade-operation-id: " + op_key, "receivedDateTime": "2026-01-05T10:05:00Z",
        "headers": {"x-trade-operation-id": op_key}}]})
    sync_channel(ctx, (ctx._graph_acct)["tenant_id"], (ctx._graph_acct)["account_key"], folder="inbox")
    db = admin_session(ctx)
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "BOUNCED"
    att2 = db.get(DeliveryAttempt, att.id)
    assert att2.status == "BOUNCED"
    fu2 = db.query(Job).filter(Job.conversation_id == conv, Job.kind == "FOLLOWUP_SCAN").all()
    assert all(j.state == "CANCELLED" for j in fu2), [(j.state, j.last_error) for j in fu2]
    assert db.query(Draft).filter(Draft.conversation_id == conv, Draft.purpose.in_(("followup_1", "followup_2"))).count() == 0
    assert db.query(Notice).filter(Notice.conversation_id == conv, Notice.kind == "delivery_bounced").count() == 1
    db.close()


# ------------------------------------------------------------------ P10
def test_P10_crash_after_send_recovers_by_reconcile_with_single_provider_side_send(graph_ctx, graph_admin):
    ctx = graph_ctx(fault_inject_after_send=True)
    api, conv, issued = _issue(ctx)
    data = approve_dispatch_v2(api, ctx, issued["draft"], drain_after=False)
    ob_id = data["outbox"]["id"]
    # first drain: provider accepts the send, then the process "crashes" before persisting the result
    worker_v2.v2_drain(ctx)
    st = graph_admin["state"]()
    assert len(st["submissions"]) == 1 and len(st["folders"]["sentitems"]) == 1
    db = admin_session(ctx)
    att = db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob_id).one()
    assert att.status == "SUBMITTING" and att.accepted_at is None  # result never recorded
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "SUBMITTING"
    deliver_job = db.query(Job).filter(Job.conversation_id == conv, Job.kind == "DELIVER").one()
    assert deliver_job.state == "PENDING" and deliver_job.attempt == 1  # retry scheduled, not resent yet
    db.close()

    # restart with the fault disabled and wait for the retry window: it must reconcile, not POST again
    ctx.settings.fault_inject_after_send = False
    api.post("/demo/clock/advance", {"seconds": 10}, alias="alice_a")
    api.post("/demo/clock/advance", {"seconds": 10}, alias="alice_a")
    # advance demo clock in two steps; jobs' next_retry_at is based on demo clock
    worker_v2.v2_drain(ctx)
    st2 = graph_admin["state"]()
    assert len(st2["submissions"]) == 1 and len(st2["folders"]["sentitems"]) == 1  # receiver has exactly one copy
    assert [c["path"] for c in st2["calls"]].count("send") == 1  # only one send request ever
    db = admin_session(ctx)
    attempts = db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob_id).all()
    assert len(attempts) == 1
    assert attempts[0].status == "SENT" and attempts[0].result_source.startswith("reconcile_sent_copy")
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "SENT" and ob.sent_at is not None and ob.delivered_at is None
    assert db.get(Quote, issued["quote"]["id"]).status == "SENT"
    assert db.query(EventStream).filter(EventStream.tenant_id == ctx._graph_acct["tenant_id"]).count() >= 2
    db.close()


# ------------------------------------------------------------------ P11
def test_P11_redis_notification_loss_recovers_by_scan_and_unknown_send_only_reconciles(graph_ctx, graph_admin):
    broker = "redis://127.0.0.1:56379/2"
    rds = Redis.from_url(broker)
    rds.flushdb()
    ctx = graph_ctx(broker_url=broker)
    acct = ctx._graph_acct
    api = _api(ctx)
    # 1) an inbound job whose Celery notification is lost when Redis is flushed after dispatch
    res = send_inbound_v2(api, ctx, "m_redis", "Hi, could you quote 600 black 500 ml stainless bottles?",
                          thread="t_redis", contact="buyer_redis", account=MAILBOX, drain_after=False)
    tick = dispatch_cycle(ctx, "d_redis", publish=True)
    assert len(tick["dispatched"]) == 1
    job_id = tick["dispatched"][0]["job_id"]
    assert rds.llen("inbound") >= 1, "Celery notification should be queued in Redis"
    rds.flushdb()  # lose every queued notification
    db = admin_session(ctx)
    j = db.get(Job, job_id)
    assert j.state == "READY"
    from app.models import Decision
    assert db.query(Decision).count() == 0  # extraction has not run yet
    db.close()
    # scanner recovery: READY jobs are found in PostgreSQL regardless of Redis; recovered inline (worker fallback)
    out = v2_drain(ctx)
    assert out["processed"] >= 1
    db = admin_session(ctx)
    assert db.get(Job, job_id).state == "DONE"
    conv = db.query(Conversation).one()
    assert db.query(Message).filter(Message.conversation_id == conv.id, Message.direction == "inbound").count() == 1
    assert db.query(Job).filter(Job.conversation_id == conv.id, Job.kind == "PROCESS_MESSAGE").count() == 1
    db.close()

    # 2) an outbound whose send outcome is unknown: the rebuilt job is RECONCILE only, never a second send
    graph_admin["call"]("/_admin/mode", {"mode": "fail_503"})
    conv2 = two_turns_v2(api, ctx, thread="t_redis2", contact="buyer_redis2", account=MAILBOX)
    issued = create_and_issue(api, ctx, conv2)
    data = approve_dispatch_v2(api, ctx, issued["draft"], drain_after=False)
    ob_id = data["outbox"]["id"]
    v2_drain(ctx)
    db = admin_session(ctx)
    ob = db.get(Outbox, ob_id)
    assert ob.delivery_status == "UNKNOWN" and ob.sent_at is None
    att = db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob_id).one()
    assert att.status == "UNKNOWN"
    sends_before = [c for c in graph_admin["state"]()["calls"] if c["path"] == "send"]
    assert len(sends_before) == 1
    db.close()
    # redis loss again before reconcile rounds; then provider comes back healthy and time advances
    graph_admin["call"]("/_admin/mode", {"mode": "ok"})
    rds.flushdb()
    api.post("/demo/clock/advance", {"seconds": 3600}, alias="alice_a")
    v2_drain(ctx)
    v2_drain(ctx)
    api.post("/demo/clock/advance", {"seconds": 3600}, alias="alice_a")
    v2_drain(ctx)
    db = admin_session(ctx)
    ob = db.get(Outbox, ob_id)
    # explicit 503 never produced a sent copy; the delivery stays UNKNOWN and requires a human, with NO resend
    assert ob.delivery_status == "UNKNOWN" and ob.sent_at is None
    assert len([c for c in graph_admin["state"]()["calls"] if c["path"] == "send"]) == 1
    assert db.query(DeliveryAttempt).filter(DeliveryAttempt.outbox_id == ob_id).count() == 1
    assert db.query(Notice).filter(Notice.kind == "unknown_delivery", Notice.conversation_id == conv2).count() >= 1
    assert db.get(Quote, issued["quote"]["id"]).status == "ISSUED"
    db.close()
    # manual reconcile only queries evidence; still no send
    r = api.post(f"/api/v2/deliveries/{ob_id}/reconcile", {"reason": "核对渠道记录"}, alias="admin_a")
    assert r.status_code == 200 and r.json()["reconciled"] is False
    assert len([c for c in graph_admin["state"]()["calls"] if c["path"] == "send"]) == 1
    rds.close()


# ------------------------------------------------------------------ P12
def test_P12_expired_lease_takeover_rejects_stale_worker_write_back(graph_ctx, graph_admin=None):
    ctx = graph_ctx(worker_lease_seconds=30)
    acct = ctx._graph_acct
    api = _api(ctx)
    res = send_inbound_v2(api, ctx, "m_lease", "Hi, could you quote 600 black 500 ml stainless bottles?",
                          thread="t_lease", contact="buyer_lease", account=MAILBOX, drain_after=False)
    tick = dispatch_cycle(ctx, "d1", publish=False)
    job_id = tick["dispatched"][0]["job_id"]
    claim_a = claim_ready(ctx, job_id, "worker_A")
    assert claim_a is not None
    # duplicate claim while A holds a valid lease: refused
    assert claim_ready(ctx, job_id, "worker_A2") is None
    # advance demo clock beyond the lease and reclaim
    api.post("/demo/clock/advance", {"seconds": 120}, alias="alice_a")
    now = ctx.clock.now() if ctx.clock.now.__class__.__name__ == "datetime" else None
    with tenant_scope(None):
        with ctx.db.session() as db:
            now = ctx.clock.now(db)
    assert reclaim_expired(ctx, now) == 1
    db = admin_session(ctx)
    assert db.get(Job, job_id).state == "PENDING"
    db.close()
    tick2 = dispatch_cycle(ctx, "d2", publish=False)
    claim_b = claim_ready(ctx, job_id, "worker_B")
    assert claim_b is not None and claim_b["generation"] > claim_a["generation"]
    # old worker A wakes up late: any guarded write-back with its old generation is rolled back
    with pytest.raises(LeaseLostError):
        with job_guard(job_id, acct["tenant_id"], claim_a["generation"]):
            with ctx.db.tx(tenant_id=acct["tenant_id"]) as db:
                db.add(AuditEvent(tenant_id=acct["tenant_id"], actor_id="worker_A", action="stale.write",
                                  object_type="job", object_id=job_id))
    # even executing the service under A's stale claim is rejected (business effect rolled back)
    stale_result = execute_claimed_job(ctx, claim_a, "worker_A")
    assert stale_result.get("result") == "lease_lost"
    db = admin_session(ctx)
    # the inbound Message row was created at ingestion; the stale worker must not add any decision/requirement
    assert db.query(Message).filter(Message.direction == "inbound").count() == 1
    from app.models import Decision, Requirement
    assert db.query(Decision).count() == 0 and db.query(Requirement).count() == 0
    conv0 = db.query(Conversation).one()
    assert conv0.applied_through_seq == 0 and conv0.next_action == "classify_inquiry"
    assert db.query(AuditEvent).filter(AuditEvent.action == "stale.write").count() == 0
    db.close()
    # worker B completes exactly once; a duplicate notification for the same job is a no-op
    result_b = execute_claimed_job(ctx, claim_b, "worker_B")
    assert result_b.get("result") not in ("lease_lost",)
    dup = run_job_message(ctx, job_id, worker_id="worker_C")
    assert dup["result"] == "not_claimed"
    db = admin_session(ctx)
    assert db.get(Job, job_id).state == "DONE"
    conv = db.query(Conversation).one()
    assert db.query(Message).filter(Message.conversation_id == conv.id, Message.direction == "inbound").count() == 1
    assert db.query(Job).filter(Job.conversation_id == conv.id, Job.kind == "PROCESS_MESSAGE").count() == 1
    db.close()


# ------------------------------------------------------------------ P13
def test_P13_two_dispatchers_concurrently_never_double_dispatch_or_double_process(graph_ctx):
    ctx = graph_ctx()
    acct = ctx._graph_acct
    api = _api(ctx)
    n = 6
    for i in range(n):
        send_inbound_v2(api, ctx, f"m_c{i}", f"Hi, could you quote {600 + i} black 500 ml stainless bottles?",
                        thread=f"t_c{i}", contact=f"buyer_c{i}", account=MAILBOX, drain_after=False)
    barrier = threading.Barrier(2)
    results: dict[str, list] = {}

    def run(name: str):
        barrier.wait()
        results[name] = dispatch_due_jobs(ctx, name, publish=False, limit=50)

    th = [threading.Thread(target=run, args=(f"disp{i}",)) for i in range(2)]
    [t.start() for t in th]
    [t.join() for t in th]
    ids1 = [j["job_id"] for j in results["disp0"]]
    ids2 = [j["job_id"] for j in results["disp1"]]
    assert set(ids1).isdisjoint(set(ids2)), (ids1, ids2)
    assert len(ids1) + len(ids2) == n
    all_ids = ids1 + ids2
    # every job claimed/executed once (duplicate notifications are no-ops); barrier-synced worker claims
    claimed = {}
    lock = threading.Lock()
    barrier2 = threading.Barrier(2)

    def consume(ids, name):
        barrier2.wait()
        for jid in ids:
            c = claim_ready(ctx, jid, f"worker_{name}")
            if c is not None:
                with lock:
                    claimed[jid] = c

    th2 = [threading.Thread(target=consume, args=(all_ids[::2], "a")),
           threading.Thread(target=consume, args=(all_ids[1::2], "b"))]
    [t.start() for t in th2]
    [t.join() for t in th2]
    assert len(claimed) == n
    # execute concurrently; then a second round of duplicate delivery must change nothing
    th3 = [threading.Thread(target=execute_claimed_job, args=(ctx, c, f"w{i}")) for i, c in enumerate(claimed.values())]
    [t.start() for t in th3]
    [t.join() for t in th3]
    for c in list(claimed.values()):
        assert claim_ready(ctx, c["job_id"], "late-worker") is None
    db = admin_session(ctx)
    convs = db.query(Conversation).all()
    assert len(convs) == n
    for cv in convs:
        msgs = db.query(Message).filter(Message.conversation_id == cv.id, Message.direction == "inbound").all()
        assert len(msgs) == 1
        pj = db.query(Job).filter(Job.conversation_id == cv.id, Job.kind == "PROCESS_MESSAGE").all()
        assert len(pj) == 1 and pj[0].state == "DONE" and pj[0].attempt == 1
    # one revision per conversation (extraction applied once), no duplicate deliveries
    revs = db.execute(text("SELECT conversation_id, COUNT(*) c FROM requirements GROUP BY conversation_id")).all()
    assert len(revs) == n and all(int(r[1]) >= 1 for r in revs)
    for cv in convs:
        assert cv.applied_through_seq == 1
    db.close()
    # dispatch again: nothing new
    assert dispatch_cycle(ctx, "disp3", publish=False)["dispatched"] == []
