"""M3 tests: follow-up cadence, local windows, timezone, callback, stop-contact, unknown delivery, in-flight block."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError, OperationalError

from app.context import AppContext
from app.models import (
    Contact,
    Conversation,
    Draft,
    Job,
    Notice,
    Outbox,
    Quote,
    SinkReceipt,
)
from app.utils import parse_iso
from app.worker.runner import drain, run_one_job
from tests.helpers import (
    advance,
    approve_dispatch,
    create_and_issue,
    detail,
    quote_delivered,
    send_inbound,
    two_turns,
)

D = 86400


def test_T19_24h_one_pending_followup_and_no_send_without_approval(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_f19", contact="buyer_f19")
    conv_id = flow["conv_id"]
    advance(api, ctx, D)  # +24h
    d = detail(api, conv_id)
    fu = [x for x in d["drafts"] if x["purpose"] == "followup_1"]
    assert len(fu) == 1 and fu[0]["status"] == "PENDING_APPROVAL"
    assert "Q1" in fu[0]["content"] and "received" in fu[0]["content"].lower()
    # repeated scans must not create a second draft or any delivery
    drain(ctx)
    drain(ctx)
    d = detail(api, conv_id)
    assert len([x for x in d["drafts"] if x["purpose"] == "followup_1"]) == 1
    with ctx.db.session() as db:
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id, Outbox.status == "SENT").count() == 1
    # dispatching an unapproved draft is rejected
    r = api.post(f"/drafts/{fu[0]['id']}/dispatch", {"content_hash": fu[0]["content_hash"]})
    assert r.status_code == 422 and r.json()["code"] == "DRAFT_NOT_APPROVED"
    # approve + dispatch -> second delivered message; follow-up starts after receipt
    approve_dispatch(api, ctx, fu[0])
    d = detail(api, conv_id)
    fu2 = next(x for x in d["drafts"] if x["id"] == fu[0]["id"])
    assert fu2["status"] == "SENT" and fu2["outbox"]["status"] == "SENT"
    with ctx.db.session() as db:
        keys = [o.idempotency_key for o in db.query(Outbox).filter(Outbox.conversation_id == conv_id).all()]
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key.in_(keys)).count() == 2


def test_T20_at_most_two_followups_then_stops(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_f20", contact="buyer_f20")
    conv_id = flow["conv_id"]
    advance(api, ctx, D)  # T0+24h
    d = detail(api, conv_id)
    fu1 = [x for x in d["drafts"] if x["purpose"] == "followup_1"][0]
    approve_dispatch(api, ctx, fu1)  # delivered at T1 = T0+24h
    advance(api, ctx, 2 * D)  # now T0+72h (gap from T1 = 48h >= 24h)
    d = detail(api, conv_id)
    fu2 = [x for x in d["drafts"] if x["purpose"] == "followup_2"]
    assert len(fu2) == 1 and fu2[0]["status"] == "PENDING_APPROVAL"
    body = fu2[0]["content"].lower()
    assert "quantity" in body and "packaging" in body and "Q1" in fu2[0]["content"]
    assert "urgent" not in body and "last chance" not in body and "%" not in body
    approve_dispatch(api, ctx, fu2[0])
    # further time passes without reply: no third follow-up
    advance(api, ctx, 3 * D)
    drain(ctx)
    d = detail(api, conv_id)
    follow_drafts = [x for x in d["drafts"] if x["purpose"].startswith("followup")]
    assert len(follow_drafts) == 2 and all(x["status"] == "SENT" for x in follow_drafts)
    with ctx.db.session() as db:
        pending_fu = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN",
                                          Job.state == "PENDING").count()
        assert pending_fu == 0
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id, Outbox.status == "SENT").count() == 3


def test_T20b_second_followup_respects_24h_gap_after_late_first(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_f20b", contact="buyer_f20b")
    conv_id = flow["conv_id"]
    issued_q = flow["quote"]
    # first follow-up draft is created at T0+24h but only delivered much later (T0+60h)
    advance(api, ctx, D)
    d = detail(api, conv_id)
    fu1 = [x for x in d["drafts"] if x["purpose"] == "followup_1"][0]
    advance(api, ctx, 26 * 3600)  # now T0+50h (Wed 12:00 Berlin, inside local window); +72h scan not due yet
    res = approve_dispatch(api, ctx, fu1)
    t1 = parse_iso(res["outbox"]["delivered_at"])
    advance(api, ctx, 22 * 3600)  # now T0+72h: scan #2 fires, gap is only 22h -> reschedule to T1+24h
    d = detail(api, conv_id)
    assert not any(x["purpose"] == "followup_2" for x in d["drafts"])
    with ctx.db.session() as db:
        job2 = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN",
                                    Job.state == "PENDING").all()
        assert len(job2) == 1 and job2[0].due_at == t1 + timedelta(hours=24), [(j.due_at, j.state) for j in job2]
    advance(api, ctx, 2 * 3600)  # now T1+24h (T0+74h, Thu 12:00 Berlin) -> draft #2 created
    d = detail(api, conv_id)
    assert len([x for x in d["drafts"] if x["purpose"] == "followup_2"]) == 1


def test_T21a_weekend_window_shifts_to_next_weekday_9am_local(api, ctx):
    # Friday 2026-01-09 16:00 UTC == 17:00 Europe/Berlin (outside 09:00-17:00 window)
    with ctx.db.tx() as db:
        ctx.clock.set_now(db, datetime(2026, 1, 9, 16, 0, 0))
    flow = quote_delivered(api, ctx, thread="t_wknd", contact="buyer_wknd")
    conv_id = flow["conv_id"]
    advance(api, ctx, D)  # Sat 16:00 UTC = Sat 17:00 Berlin
    d = detail(api, conv_id)
    assert not any(x["purpose"] == "followup_1" for x in d["drafts"])
    with ctx.db.session() as db:
        jobs = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN").all()
        job = next(j for j in jobs if (j.payload or {}).get("step") == 1)
        assert job.state == "PENDING"
        # next Monday 09:00 Europe/Berlin == Monday 08:00 UTC
        assert job.due_at == datetime(2026, 1, 12, 8, 0, 0), job.due_at
        assert job.due_at.weekday() == 0
    advance(api, ctx, 40 * 3600)  # reaches Monday 08:00 UTC
    d = detail(api, conv_id)
    fu = [x for x in d["drafts"] if x["purpose"] == "followup_1"]
    assert len(fu) == 1 and fu[0]["status"] == "PENDING_APPROVAL"


def test_T21b_unknown_timezone_only_internal_reminder(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_tz", contact="buyer_tz", timezone=None)
    conv_id = flow["conv_id"]
    advance(api, ctx, D)
    d = detail(api, conv_id)
    assert not any(x["purpose"].startswith("followup") for x in d["drafts"])
    assert any(n["kind"] == "followup_no_timezone" for n in d["notices"])
    with ctx.db.session() as db:
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id, Outbox.status == "SENT").count() == 1
        assert db.query(Notice).filter(Notice.conversation_id == conv_id, Notice.kind == "followup_no_timezone").count() == 1
    advance(api, ctx, 3 * D)
    d = detail(api, conv_id)
    assert not any(x["purpose"].startswith("followup") for x in d["drafts"])


def test_T21c_callback_request_cancels_old_plan_and_asks_confirmation(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_cb", contact="buyer_cb")
    conv_id = flow["conv_id"]
    advance(api, ctx, D)  # followup_1 draft pending, step2 job scheduled
    d = detail(api, conv_id)
    fu1 = [x for x in d["drafts"] if x["purpose"] == "followup_1"][0]
    assert fu1["status"] == "PENDING_APPROVAL"
    send_inbound(api, ctx, "m_003", "下周二再联系吧", thread="t_cb", contact="buyer_cb")
    d = detail(api, conv_id)
    assert d["next_action"] == "confirm_callback_time"
    assert d["requirement"]["fields"]["callback_text"] == "下周二再联系"
    assert any(n["kind"] == "callback_time" for n in d["notices"])
    fu_after = next(x for x in d["drafts"] if x["id"] == fu1["id"])
    assert fu_after["status"] == "CANCELLED"
    assert not any(x["purpose"].startswith("followup") and x["status"] in ("PENDING_APPROVAL", "APPROVED") for x in d["drafts"])
    with ctx.db.session() as db:
        assert db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN",
                                    Job.state == "PENDING").count() == 0
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id, Outbox.status == "SENT").count() == 1
    # advancing the clock creates no old-plan follow-ups
    advance(api, ctx, 3 * D)
    d = detail(api, conv_id)
    assert not any(x["purpose"].startswith("followup") and x["status"] == "SENT" for x in d["drafts"])


def test_T22_stop_contact_blocks_everything_and_survives_release(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_stop", contact="buyer_stop")
    conv_id = flow["conv_id"]
    advance(api, ctx, D)
    d = detail(api, conv_id)
    fu1 = [x for x in d["drafts"] if x["purpose"] == "followup_1"][0]
    # approve and queue the follow-up, but do not let the worker send it yet
    queued = approve_dispatch(api, ctx, fu1, drain_after=False)
    assert queued["outbox"]["status"] == "QUEUED"
    assert queued["job_id"]
    # explicit stop arrives: cancels all pending work including queued outbox and deliver jobs
    send_inbound(api, ctx, "m_003", "Please stop contacting me.", thread="t_stop", contact="buyer_stop")
    d = detail(api, conv_id)
    assert d["contact"]["do_not_contact"] is True and d["control_mode"] == "BLOCKED"
    assert d["next_action"] == "blocked_no_contact"
    with ctx.db.session() as db:
        conv = db.get(Conversation, conv_id)
        contact = db.get(Contact, conv.contact_id)
        assert contact.do_not_contact and contact.do_not_contact_at is not None
        assert db.query(Job).filter(Job.tenant_id == conv.tenant_id, Job.conversation_id == conv_id,
                                    Job.state == "PENDING").count() == 0
        ob = db.get(Outbox, queued["outbox"]["id"])
        assert ob.status == "CANCELLED" and ob.blocked_reason == "CONTACT_DO_NOT_CONTACT"
        assert db.get(Draft, fu1["id"]).status == "CANCELLED"
        keys = [o.idempotency_key for o in db.query(Outbox).filter(Outbox.conversation_id == conv_id).all()]
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id, Outbox.status == "SENT").count() == 1
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key.in_(keys)).count() == 1
    # release cannot clear do_not_contact
    r = api.post(f"/conversations/{conv_id}/release", {"reason": "尝试解除", "expected_version": d["version"]})
    assert r.status_code == 200 and r.json()["control_mode"] == "BLOCKED"
    d = detail(api, conv_id)
    assert d["contact"]["do_not_contact"] is True and d["control_mode"] == "BLOCKED"
    # repeated inbound / new drafts cannot bypass the block
    send_inbound(api, ctx, "m_004", "Can you quote 600 black 500 ml bottles? Standard boxes to Germany, formal quote.", thread="t_stop", contact="buyer_stop")
    d = detail(api, conv_id)
    assert d["control_mode"] == "BLOCKED"
    assert all(x["status"] in ("CANCELLED", "SENT", "STALE", "FAILED") for x in d["drafts"])
    r = api.post(f"/drafts/{fu1['id']}/dispatch", {"content_hash": fu1["content_hash"]})
    assert r.status_code in (409, 422)
    # Chinese stop phrase variant
    send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_stop_zh", contact="buyer_stop_zh")
    send_inbound(api, ctx, "m_002", "不要再发了", thread="t_stop_zh", contact="buyer_stop_zh")
    r = api.get("/conversations", params={"limit": 100})
    conv_zh = next(c for c in r.json()["items"] if c["external_thread_id"] == "t_stop_zh")
    d_zh = detail(api, conv_zh["id"])
    assert d_zh["contact"]["do_not_contact"] is True and d_zh["control_mode"] == "BLOCKED"
    assert not any(x["purpose"] == "clarification" and x["status"] == "PENDING_APPROVAL" for x in d_zh["drafts"])


def test_T25_accept_then_timeout_reconciled_by_original_key_after_restart(api, ctx):
    conv = two_turns(api, ctx, thread="t_unk", contact="buyer_unk")
    issued = create_and_issue(api, ctx, conv)
    res = approve_dispatch(api, ctx, issued["draft"], simulate="accept_then_timeout", drain_after=False)
    outbox_id = res["outbox"]["id"]
    # process only the DELIVER job: receiver stored the message, caller sees a timeout
    assert run_one_job(ctx, "worker_sim_1") is True
    with ctx.db.session() as db:
        ob = db.get(Outbox, outbox_id)
        assert ob.status == "UNKNOWN" and ob.unknown_reason == "ACCEPT_THEN_TIMEOUT"
        assert ob.attempts == 1
        assert db.get(Quote, issued["quote"]["id"]).status == "ISSUED"
        assert db.get(Draft, issued["draft"]["id"]).status == "UNKNOWN"
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key == ob.idempotency_key).count() == 1
        key = ob.idempotency_key
    # simulate a process restart: a brand-new context reconciles via the existing receipt, never re-sends
    ctx2 = AppContext(ctx.settings)
    try:
        stats = drain(ctx2)
        with ctx2.db.session() as db:
            ob = db.get(Outbox, outbox_id)
            assert ob.status == "SENT" and ob.attempts == 1 and ob.receipt_status == "delivered"
            q = db.get(Quote, issued["quote"]["id"])
            assert q.status == "SENT"
            assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key == key).count() == 1
            assert db.query(Job).filter(Job.conversation_id == conv, Job.kind == "DELIVER").count() == 1
            assert db.query(Outbox).filter(Outbox.conversation_id == conv).count() == 1
            from app.models import Message

            assert db.query(Message).filter(Message.conversation_id == conv, Message.direction == "outbound").count() == 1
    finally:
        ctx2.close()
    # manual reconcile on an already-delivered outbox is a no-op and creates no new receipt
    r = api.post(f"/outbox/{outbox_id}/reconcile", {"reason": "人工复核"})
    assert r.status_code == 200 and r.json()["result"]["reconciled"] is False
    with ctx.db.session() as db:
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key == key).count() == 1


def test_T26_new_inbound_before_send_authorization_blocks_old_outbox(api, ctx):
    conv = two_turns(api, ctx, thread="t_race", contact="buyer_race")
    issued = create_and_issue(api, ctx, conv)
    res = approve_dispatch(api, ctx, issued["draft"], drain_after=False)
    outbox_id = res["outbox"]["id"]
    assert res["outbox"]["status"] == "QUEUED"
    # customer replies before the worker is allowed to send the queued message
    send_inbound(api, ctx, "m_003", "Before you send anything: can you make it white?", thread="t_race", contact="buyer_race")
    d = detail(api, conv)
    obs = {o["id"]: o for o in d["outbox"]}
    ob = obs[outbox_id]
    assert ob["status"] == "BLOCKED" and ob["blocked_reason"] == "CONVERSATION_CHANGED"
    with ctx.db.session() as db:
        old = db.get(Outbox, outbox_id)
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key == old.idempotency_key).count() == 0
        q = db.get(Quote, issued["quote"]["id"])
        assert q.status == "SUPERSEDED"  # color changed -> key requirement change invalidates Q1
        assert db.get(Draft, issued["draft"]["id"]).status == "CANCELLED"
        assert db.query(Outbox).filter(Outbox.conversation_id == conv, Outbox.status == "SENT").count() == 0
    assert d["requirement"]["fields"]["color"] == "white"
    assert d["next_action"] in ("create_quote", "review_quote_preview", "review_clarification")


def test_T33c_late_older_message_does_not_overwrite_newer_value(api, ctx):
    conv = two_turns(api, ctx, thread="t_late", contact="buyer_late")
    d = detail(api, conv)
    assert d["requirement"]["fields"]["quantity"] == 600 and d["quote_preview"]["public_price_allowed"] is True
    # newer correction happened later in real time
    send_inbound(api, ctx, "m_003", "Actually, make it 1,000, not 600.", thread="t_late", contact="buyer_late",
                 occurred_at="2026-01-05T09:10:00Z")
    d = detail(api, conv)
    assert d["requirement"]["fields"]["quantity"] == 1000
    # a late-arriving message that occurred BEFORE the correction carries an outdated value
    send_inbound(api, ctx, "m_004", "Actually, make it 600 pcs. Standard boxes to Germany, formal quote.", thread="t_late",
                 contact="buyer_late", occurred_at="2026-01-05T09:05:00Z")
    d = detail(api, conv)
    assert d["requirement"]["fields"]["quantity"] == 1000  # newer confirmed value kept
    lc = [c for c in d["conflicts"] if c["type"] == "late_message"]
    assert lc and lc[0]["incoming"] == 600 and lc[0]["existing"] == 1000
    assert d["control_mode"] == "REVIEW_REQUIRED"
    assert d["next_action"] == "review_late_message"
    assert "LATE_MESSAGE_CONFLICT" in d["quote_preview"]["blockers"]
    assert d["handoff"] is not None and "late_message" in d["handoff"]["reasons"]
