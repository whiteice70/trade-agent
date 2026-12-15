"""Concurrency tests: duplicate inbound (T23), two workers & double-click dispatch (T24)."""
from __future__ import annotations

import threading

from app.errors import ConflictError
from app.models import Decision, Job, Message, Outbox, SinkReceipt
from app.services.inbound import receive_inbound
from app.worker.runner import drain, run_one_job
from tests.helpers import Api, approve_dispatch, create_and_issue, detail, send_inbound, two_turns


def test_T23_ten_concurrent_identical_inbounds_create_one_message_and_one_result(api, ctx):
    payload = {
        "channel_account": "demo_mail_a", "external_thread_id": "t_conc", "external_message_id": "t_conc__m1",
        "external_contact_id": "buyer_conc", "body": "Hi, could you quote 600 black 500 ml stainless bottles?",
        "contact_name": "Hans Mueller", "timezone": "Europe/Berlin",
    }
    n = 10
    barrier = threading.Barrier(n)
    results: list = [None] * n
    errors: list = [None] * n

    def worker(i: int):
        barrier.wait()
        try:
            results[i] = receive_inbound(ctx, dict(payload))
        except Exception as exc:  # noqa: BLE001
            errors[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(e is None for e in errors), errors
    assert all(r is not None for r in results)
    assert len({r["message_id"] for r in results}) == 1
    assert len({r["job_id"] for r in results}) == 1
    assert len({r["conversation_id"] for r in results}) == 1
    assert sum(1 for r in results if not r["duplicate"]) == 1
    stats = drain(ctx)
    with ctx.db.session() as db:
        conv_id = results[0]["conversation_id"]
        assert db.query(Message).filter(Message.conversation_id == conv_id, Message.direction == "inbound").count() == 1
        assert db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "PROCESS_MESSAGE").count() == 1
        assert db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "PROCESS_MESSAGE").one().state == "DONE"
        assert db.query(Decision).filter(Decision.conversation_id == conv_id).count() == 1
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id).count() == 0
    # same external id with different content is rejected, original is not overwritten
    r = api.post("/inbound", {**payload, "body": "Something completely different"}, idem="diff-body")
    assert r.status_code == 409 and r.json()["code"] == "INBOUND_ID_CONFLICT"
    with ctx.db.session() as db:
        m = db.query(Message).filter(Message.conversation_id == results[0]["conversation_id"],
                                     Message.direction == "inbound").one()
        assert m.body == payload["body"]


def test_T24a_two_workers_racing_for_the_same_job(api, ctx):
    conv_id = two_turns(api, ctx, thread="t_w24", contact="buyer_w24")
    issued = create_and_issue(api, ctx, conv_id)
    # approve, then dispatch without draining so the DELIVER job stays pending
    res = approve_dispatch(api, ctx, issued["draft"], drain_after=False)
    outbox_id = res["outbox"]["id"]
    barrier = threading.Barrier(2)
    outcomes: list = [None, None]

    def worker(i: int):
        barrier.wait()
        outcomes[i] = run_one_job(ctx, f"worker_race_{i}")

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    assert sum(1 for o in outcomes if o) == 1, outcomes  # only one worker claimed the job
    with ctx.db.session() as db:
        ob = db.get(Outbox, outbox_id)
        assert ob.status == "SENT" and ob.attempts == 1
        job = db.query(Job).filter(Job.dedupe_key == f"deliver:{outbox_id}").one()
        assert job.state == "DONE" and job.attempt == 1
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key == ob.idempotency_key).count() == 1
        assert db.query(Message).filter(Message.conversation_id == conv_id, Message.direction == "outbound").count() == 1


def test_T24b_double_click_dispatch_single_business_effect(api, ctx):
    conv_id = two_turns(api, ctx, thread="t_click", contact="buyer_click")
    issued = create_and_issue(api, ctx, conv_id)
    r = api.post(f"/drafts/{issued['draft']['id']}/approve",
                 {"content_hash": issued["draft"]["content_hash"], "expected_version": issued["draft"]["version"]})
    assert r.status_code == 200, r.text
    body = {"content_hash": issued["draft"]["content_hash"], "expected_version": issued["draft"]["version"]}
    barrier = threading.Barrier(2)
    results: list = [None, None]

    def click(i: int):
        client = Api(api.app)
        client.tokens = dict(api.tokens)
        barrier.wait()
        resp = client.post(f"/drafts/{issued['draft']['id']}/dispatch", body)
        results[i] = (resp.status_code, resp.json())

    ts = [threading.Thread(target=click, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    codes = sorted(s for s, _ in results)
    assert codes == [200, 202], results
    outbox_ids = {b["outbox"]["id"] for _, b in results}
    assert len(outbox_ids) == 1
    assert sum(1 for _, b in results if b["duplicate"]) == 1
    with ctx.db.session() as db:
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id).count() == 1
        assert db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "DELIVER").count() == 1
        ob = db.query(Outbox).filter(Outbox.conversation_id == conv_id).one()
        key = ob.idempotency_key
    drain(ctx)
    with ctx.db.session() as db:
        ob = db.query(Outbox).filter(Outbox.idempotency_key == key).one()
        assert ob.status == "SENT"
        assert db.query(SinkReceipt).filter(SinkReceipt.delivery_key == key).count() == 1
        assert db.query(Message).filter(Message.conversation_id == conv_id, Message.direction == "outbound").count() == 1


def test_T24c_idempotency_key_replay_and_conflict(api, ctx):
    conv_id = two_turns(api, ctx, thread="t_idem", contact="buyer_idem")
    d = detail(api, conv_id)
    body = {"revision": d["requirements_revision"], "policy_version": d["quote_preview"]["policy"]["version"]}
    r1 = api.post(f"/conversations/{conv_id}/quotes", body, idem="quote-key-1")
    assert r1.status_code == 201, r1.text
    qid = r1.json()["quote"]["id"]
    r2 = api.post(f"/conversations/{conv_id}/quotes", body, idem="quote-key-1")
    assert r2.status_code == 201 and r2.json().get("idempotent_replay") is True
    assert r2.json()["quote"]["id"] == qid
    # same key with a different payload -> 409, no second quote
    r3 = api.post(f"/conversations/{conv_id}/quotes", {**body, "revision": 999}, idem="quote-key-1")
    assert r3.status_code == 409 and r3.json()["code"] == "IDEMPOTENCY_CONFLICT"
    with ctx.db.session() as db:
        from app.models import Quote

        assert db.query(Quote).filter(Quote.conversation_id == conv_id).count() == 1
