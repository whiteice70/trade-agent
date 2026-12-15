"""M1 tests: first inquiry, bilingual extraction, corrections, locks, high-intent handoff, takeover."""
from __future__ import annotations

from app.models import Conversation, Draft, Handoff, Job, Outbox, Quote, User
from tests.helpers import (
    advance,
    approve_dispatch,
    create_and_issue,
    detail,
    quote_delivered,
    send_inbound,
    two_turns,
)


def test_T01_mainline_first_turn(api, ctx):
    r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?")
    d = detail(api, r["conversation_id"])
    f = d["requirement"]["fields"]
    assert (f["quantity"], f["capacity_ml"], f["color"], f["sku"]) == (600, 500, "black", "BTL-500")
    assert d["missing"] == ["packaging", "destination_country"]
    assert d["priority_score"] == 35 and d["stage"] == "DISCOVERY"
    assert d["control_mode"] == "AUTO"
    drafts = [x for x in d["drafts"] if x["purpose"] == "clarification" and x["status"] == "PENDING_APPROVAL"]
    assert len(drafts) == 1
    txt = drafts[0]["content"].lower()
    assert "boxes" in txt and "country" in txt
    assert "how many" not in txt and "capacity" not in txt  # only asks the missing fields
    assert not any(x["purpose"] in ("quote_delivery", "followup_1", "followup_2") for x in d["drafts"])
    ev = {(e["field"], e["message_ref"]) for e in d["evidence"] if e["message_ref"]}
    assert ("quantity", "M1") in ev and ("capacity_ml", "M1") in ev
    # clarification is only a pending draft: nothing was sent without approval
    assert d["outbox"] == []


def test_T02_mainline_second_turn(api, ctx):
    conv_id = two_turns(api, ctx)
    d = detail(api, conv_id)
    f = d["requirement"]["fields"]
    assert (f["quantity"], f["capacity_ml"], f["color"], f["sku"], f["packaging"], f["destination_country"]) == (
        600, 500, "black", "BTL-500", "standard_box", "DE")
    assert d["priority_score"] == 75 and d["priority_band"] == "high" and d["stage"] == "QUALIFIED"
    assert d["missing"] == []
    pv = d["quote_preview"]
    assert pv["blockers"] == [] and pv["public_price_allowed"] is True
    assert pv["totals"]["total_minor"] == 258000 and pv["totals"]["total"] == "2580.00"
    assert pv["totals"]["currency"] == "USD" and pv["cartons"] == 30 and pv["unit_price_minor"] == 430
    with ctx.db.session() as db:
        convs = db.query(Conversation).filter(Conversation.external_thread_id == "thread_001").all()
        assert len(convs) == 1
        cards = db.query(Handoff).filter(Handoff.conversation_id == convs[0].id).all()
        assert len(cards) == 1 and cards[0].status == "OPEN" and cards[0].priority == "high"
        owner = db.get(User, cards[0].owner_id)
        assert owner.alias == "alice_a"
        assert "2,580.00" in cards[0].summary and "30 箱" in cards[0].summary
        assert "M1" in cards[0].summary and "M2" in cards[0].summary
        assert "尚未确认现货或交期" in cards[0].summary
        refs = {e["ref"] for e in cards[0].evidence}
        assert {"M1", "M2"}.issubset(refs)
    # previous clarification draft was cancelled by the new inbound and is not restored
    assert not any(x["purpose"] == "clarification" and x["status"] == "PENDING_APPROVAL" for x in d["drafts"])


def _fields(api, ctx, text, thread):
    r = send_inbound(api, ctx, "m_001", text, thread=thread, contact=f"buyer_{thread}")
    return detail(api, r["conversation_id"])["requirement"]["fields"]


def test_T03_bilingual_capacity_vs_quantity(api, ctx):
    f_en = _fields(api, ctx, "500 ml, 600 pcs", "t_en")
    f_zh = _fields(api, ctx, "600个，容量0.5L", "t_zh")
    for f in (f_en, f_zh):
        assert f["quantity"] == 600 and f["capacity_ml"] == 500
        assert f["quantity"] != f["capacity_ml"]
    assert f_en["quantity"] == f_zh["quantity"] and f_en["capacity_ml"] == f_zh["capacity_ml"]
    r = send_inbound(api, ctx, "m_002", "600个，容量0.5L，不锈钢水瓶，黑色，标准独立盒，发往德国，请发正式报价", thread="t_zh2", contact="buyer_zh2")
    d = detail(api, r["conversation_id"])
    f = d["requirement"]["fields"]
    assert f["quantity"] == 600 and f["capacity_ml"] == 500 and f["sku"] == "BTL-500"
    assert f["color"] == "black" and f["packaging"] == "standard_box" and f["destination_country"] == "DE"
    assert d["quote_preview"]["totals"]["total_minor"] == 258000


def test_T04_cartons_conversion(api, ctx):
    # packaging confirmed in the same message -> 30 cartons * 20 = 600 pcs
    r = send_inbound(api, ctx, "m_001", "We need 30 cartons, standard individual boxes, shipping to Germany.", thread="t_a", contact="buyer_a")
    d = detail(api, r["conversation_id"])
    f = d["requirement"]["fields"]
    assert f["packaging"] == "standard_box" and f["cartons"] == 30 and f["quantity"] == 600
    qev = next(e for e in d["evidence"] if e["field"] == "quantity" and e["status"] == "confirmed")
    assert qev["confidence"] == "inferred" and "30 cartons" in (qev["span"] or "")
    # packaging unknown -> cartons kept, no conversion
    r2 = send_inbound(api, ctx, "m_001", "We need 30 cartons, shipping to Germany.", thread="t_b", contact="buyer_b")
    d2 = detail(api, r2["conversation_id"])
    f2 = d2["requirement"]["fields"]
    assert f2["cartons"] == 30 and f2["quantity"] is None
    assert "quantity" in d2["missing"] and "packaging" in d2["missing"]
    assert "NOT_FULL_CARTON" not in d2["quote_preview"]["blockers"]


def test_T05_ambiguous_quantity_candidates(api, ctx):
    r = send_inbound(api, ctx, "m_001",
                     "Hi, please quote 500 or 1,000 depending on price, black 500 ml stainless bottles, standard boxes, shipping to Germany.",
                     thread="t_amb", contact="buyer_amb")
    conv_id = r["conversation_id"]
    d = detail(api, conv_id)
    f = d["requirement"]["fields"]
    assert f["quantity"] is None and f["quantity_candidates"] == [500, 1000]
    assert any(c["type"] == "quantity_ambiguous" and c["values"] == [500, 1000] for c in d["conflicts"])
    pv = d["quote_preview"]
    assert "QUANTITY_AMBIGUOUS" in pv["blockers"] and pv["public_price_allowed"] is False and pv["totals"] is None
    resp = api.post(f"/conversations/{conv_id}/quotes", {"revision": d["requirements_revision"]})
    assert resp.status_code == 422
    assert "QUANTITY_AMBIGUOUS" in resp.json()["details"]["blockers"]
    assert d["priority_score"] < 70  # ambiguous quantity does not earn the confirmed-quantity points
    # clarify with customer resolves the ambiguity
    send_inbound(api, ctx, "m_002", "Let's go with 1,000 pcs.", thread="t_amb", contact="buyer_amb")
    d2 = detail(api, conv_id)
    assert d2["requirement"]["fields"]["quantity"] == 1000 and d2["requirement"]["fields"]["quantity_candidates"] == []
    assert not any(c["type"] == "quantity_ambiguous" for c in d2["conflicts"])


def test_T06_customer_correction_supersedes_quote_and_followups(api, ctx):
    flow = quote_delivered(api, ctx, thread="t_corr")
    conv_id = flow["conv_id"]
    q1_id = flow["quote"]["id"]
    advance(api, ctx, 24 * 3600)  # creates followup_1 draft (pending approval)
    d = detail(api, conv_id)
    fu = [x for x in d["drafts"] if x["purpose"] == "followup_1"]
    assert len(fu) == 1 and fu[0]["status"] == "PENDING_APPROVAL"

    send_inbound(api, ctx, "m_003", "Actually, make it 1,000, not 600.", thread="t_corr")
    d = detail(api, conv_id)
    f = d["requirement"]["fields"]
    assert f["quantity"] == 1000
    q_ev = [e for e in d["evidence"] if e["field"] == "quantity" and e["op"] == "correct"]
    assert len(q_ev) == 1 and q_ev[0]["normalized_value"] == 1000 and q_ev[0]["message_ref"] == "M3"
    assert q_ev[0]["raw_value"] == "1,000" and q_ev[0]["supersedes_id"]
    old_ev = [e for e in d["evidence"] if e["field"] == "quantity" and e["normalized_value"] == 600]
    assert old_ev and old_ev[-1]["status"] == "superseded"
    assert d["stage"] == "NEGOTIATING"
    with ctx.db.session() as db:
        q1 = db.get(Quote, q1_id)
        assert q1.status == "SUPERSEDED" and q1.total_minor == 258000  # snapshot preserved
        assert q1.body_text and "2,580.00" in q1.body_text.replace("2580.00", "2,580.00") or "2580.00" in q1.body_text
        d1 = db.get(Draft, fu[0]["id"])
        assert d1.status == "CANCELLED"
        pending_fu_jobs = db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "FOLLOWUP_SCAN",
                                               Job.state == "PENDING").count()
        assert pending_fu_jobs == 0
    pv = d["quote_preview"]
    # new quantity 1,000 falls into the 1,000+ tier: 1,000 x 400 = 400000 cents; old Q1 remains superseded
    assert pv["totals"]["total_minor"] == 400000 and pv["unit_price_minor"] == 400
    assert "DISCOUNT_PENDING" not in pv["blockers"]


def test_T07_uncertain_and_manual_lock_conflicts(api, ctx):
    # (a) "Maybe 800" keeps confirmed 600 and pauses issuance
    conv_id = two_turns(api, ctx, thread="t_maybe")
    send_inbound(api, ctx, "m_003", "Maybe 800, please send the formal quote.", thread="t_maybe")
    d = detail(api, conv_id)
    assert d["requirement"]["fields"]["quantity"] == 600
    assert any(c["type"] == "quantity_uncertain" for c in d["conflicts"])
    pv = d["quote_preview"]
    assert "QUANTITY_UNCERTAIN" in pv["blockers"] and pv["public_price_allowed"] is False
    assert api.post(f"/conversations/{conv_id}/quotes", {"revision": d["requirements_revision"]}).status_code == 422

    # (b) manual lock conflict
    conv2 = two_turns(api, ctx, thread="t_lock")
    d2 = detail(api, conv2)
    r = api.patch(f"/conversations/{conv2}/requirements", {
        "field": "quantity", "value": 600, "reason": "客户电话确认 600 只", "expected_version": d2["version"],
    })
    assert r.status_code == 200, r.text
    d2 = detail(api, conv2)
    q_ev = [e for e in d2["evidence"] if e["field"] == "quantity"]
    assert q_ev[-1]["locked"] is True and q_ev[-1]["confidence"] == "manual" and q_ev[-1]["reason"]

    send_inbound(api, ctx, "m_003", "Actually, make it 1,000.", thread="t_lock")
    d2 = detail(api, conv2)
    assert d2["requirement"]["fields"]["quantity"] == 600  # locked value kept, no silent overwrite
    lc = [c for c in d2["conflicts"] if c["type"] == "manual_lock"]
    assert len(lc) == 1 and lc[0]["existing"] == 600 and lc[0]["incoming"] == 1000
    assert d2["control_mode"] == "REVIEW_REQUIRED" and d2["next_action"] == "review_lock_conflict"
    assert d2["handoff"] is not None and "manual_lock" in d2["handoff"]["reasons"]
    assert "LOCK_CONFLICT" in d2["quote_preview"]["blockers"]
    assert api.post(f"/conversations/{conv2}/quotes", {"revision": d2["requirements_revision"]}).status_code == 422


def test_T16_high_intent_repeated_does_not_duplicate_handoff(api, ctx):
    conv_id = two_turns(api, ctx, thread="t_hi")
    d = detail(api, conv_id)
    h0 = d["handoff"]
    assert h0 and len(h0["reasons"]) >= 1 and h0["owner"]["alias"] == "alice_a"
    ev0 = len(h0["evidence"])
    send_inbound(api, ctx, "m_003", "Please send the formal quotation by email as well.", thread="t_hi")
    send_inbound(api, ctx, "m_004", "We are serious buyers, please send your official quotation today.", thread="t_hi")
    d = detail(api, conv_id)
    assert d["priority_score"] == 75  # recomputed, never accumulated
    with ctx.db.session() as db:
        cards = db.query(Handoff).filter(Handoff.conversation_id == conv_id).all()
        assert len(cards) == 1 and cards[0].status == "OPEN"
        assert db.get(User, cards[0].owner_id).alias == "alice_a"
        assert len(set(cards[0].reasons)) == len(cards[0].reasons)
        refs = {e["ref"] for e in cards[0].evidence}
        assert {"M1", "M2", "M3", "M4"}.issubset(refs)
    assert d["handoff"]["id"] == h0["id"]
    assert len(d["handoff"]["evidence"]) > ev0
    # takeover keeps the same card and transfers ownership to the acting user
    r = api.post(f"/conversations/{conv_id}/takeover", {"reason": "人工跟进", "expected_version": d["version"]})
    assert r.status_code == 200, r.text
    d = detail(api, conv_id)
    assert d["control_mode"] == "HUMAN" and d["handoff"]["owner_id"] == d["owner_id"]


def test_T17_takeover_blocks_auto_then_release_recomputes_without_restoring(api, ctx):
    r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_human")
    conv_id = r["conversation_id"]
    d = detail(api, conv_id)
    draft1 = [x for x in d["drafts"] if x["purpose"] == "clarification"][0]
    # takeover cancels the pending auto draft and switches control to HUMAN
    r = api.post(f"/conversations/{conv_id}/takeover", {"reason": "客户要求人工跟进", "expected_version": d["version"]})
    assert r.status_code == 200, r.text
    d = detail(api, conv_id)
    assert d["control_mode"] == "HUMAN" and d["owner"]["alias"] == "alice_a"
    d1 = next(x for x in d["drafts"] if x["id"] == draft1["id"])
    assert d1["status"] == "CANCELLED" and d1["outbox"] is None
    # new inbound during takeover: recorded, requirements updated, but no customer-facing draft/outbox is produced
    send_inbound(api, ctx, "m_002", "Standard individual boxes, shipping to Germany. Please send a formal quote.", thread="t_human")
    d = detail(api, conv_id)
    assert d["control_mode"] == "HUMAN"
    assert d["requirement"]["fields"]["packaging"] == "standard_box"
    assert d["next_action"] == "human_review_inbound"
    assert all(x["status"] != "PENDING_APPROVAL" for x in d["drafts"])
    assert d["outbox"] == []
    assert any(n["kind"] == "manual_reminder" for n in d["notices"])
    with ctx.db.session() as db:
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id).count() == 0
    # release: recompute, do not restore old plans/drafts
    r = api.post(f"/conversations/{conv_id}/release", {"reason": "客户已确认需求，交回系统", "expected_version": d["version"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["control_mode"] == "AUTO" and body["reevaluate_job_id"]
    from app.worker.runner import drain

    drain(ctx)
    d = detail(api, conv_id)
    assert d["control_mode"] == "AUTO" and d["stage"] == "QUALIFIED"
    assert d["next_action"] == "create_quote"
    assert all(x["status"] != "PENDING_APPROVAL" for x in d["drafts"])  # nothing old resumed
    old = next(x for x in d["drafts"] if x["id"] == draft1["id"])
    assert old["status"] == "CANCELLED"
    with ctx.db.session() as db:
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_id).count() == 0
        assert db.query(Job).filter(Job.conversation_id == conv_id, Job.kind == "REEVALUATE", Job.state == "DONE").count() == 1
