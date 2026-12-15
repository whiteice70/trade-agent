"""M2 tests: tier pricing, policy validation, discount/stock/delivery confirmations, blockers, expiry."""
from __future__ import annotations

from datetime import timedelta

from app.adapters import stock as stock_adapter
from app.domain.quote_policy import validate_price_book
from app.models import (
    AuditEvent,
    Confirmation,
    Conversation,
    Draft,
    Job,
    Outbox,
    PriceBook,
    PriceTier,
    Quote,
    SinkReceipt,
)
from app.utils import parse_iso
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


def test_T08_quantity_tiers_and_blockers(api, ctx):
    expectations = {
        80: {"blocker": "BELOW_MOQ", "unit": None, "total": None},
        101: {"blocker": "NOT_FULL_CARTON", "unit": None, "total": None},
        480: {"unit": 480, "total": 230400, "cartons": 24},
        500: {"unit": 430, "total": 215000, "cartons": 25},
        980: {"unit": 430, "total": 421400, "cartons": 49},
        1000: {"unit": 400, "total": 400000, "cartons": 50},
    }
    for qty, exp in expectations.items():
        conv = two_turns(api, ctx, thread=f"t_q{qty}", contact=f"buyer_q{qty}", qty=qty)
        d = detail(api, conv)
        pv = d["quote_preview"]
        assert d["requirement"]["fields"]["quantity"] == qty
        if "blocker" in exp:
            assert exp["blocker"] in pv["blockers"], (qty, pv["blockers"])
            assert pv["public_price_allowed"] is False and pv["totals"] is None
            r = api.post(f"/conversations/{conv}/quotes", {"revision": d["requirements_revision"]})
            assert r.status_code == 422 and exp["blocker"] in r.json()["details"]["blockers"]
            created = [q for q in detail(api, conv)["quotes"]]
            assert created == []
        else:
            assert pv["blockers"] == [], (qty, pv["blockers"])
            assert pv["unit_price_minor"] == exp["unit"]
            assert pv["totals"]["total_minor"] == exp["total"]
            assert pv["totals"]["total"] == f"{exp['total'] / 100:.2f}"
            assert pv["cartons"] == exp["cartons"]
            assert pv["public_price_allowed"] is True


def test_T09_price_book_validation_and_runtime_expiry(api, ctx):
    now = ctx.clock.now()
    ef, et = now - timedelta(days=1), now + timedelta(days=30)
    base = {"status": "ACTIVE", "effective_from": ef, "effective_to": et, "moq": 100}
    ok_tiers = [{"min_qty": 100, "max_qty": 499, "unit_price_minor": 480},
                {"min_qty": 500, "max_qty": 999, "unit_price_minor": 430},
                {"min_qty": 1000, "max_qty": None, "unit_price_minor": 400}]
    assert validate_price_book(base, ok_tiers, now) == []
    overlap = [{"min_qty": 100, "max_qty": 500, "unit_price_minor": 480},
               {"min_qty": 500, "max_qty": None, "unit_price_minor": 430}]
    assert "PRICE_TIER_OVERLAP" in validate_price_book(base, overlap, now)
    gap = [{"min_qty": 100, "max_qty": 499, "unit_price_minor": 480},
           {"min_qty": 520, "max_qty": None, "unit_price_minor": 430}]
    assert "PRICE_TIER_GAP" in validate_price_book(base, gap, now)
    expired = dict(base, effective_to=now - timedelta(seconds=1))
    assert "PRICE_BOOK_EXPIRED" in validate_price_book(expired, ok_tiers, now)
    not_started = dict(base, effective_from=now + timedelta(days=1))
    assert "PRICE_BOOK_NOT_STARTED" in validate_price_book(not_started, ok_tiers, now)
    inactive = dict(base, status="RETIRED")
    assert "PRICE_BOOK_INACTIVE" in validate_price_book(inactive, ok_tiers, now)
    assert "PRICE_TIERS_EMPTY" in validate_price_book(base, [], now)

    # runtime: expired price book -> blocker and no quote can be created
    conv = two_turns(api, ctx, thread="t_exp", contact="buyer_exp")
    with ctx.db.tx() as db:
        book = db.query(PriceBook).filter(PriceBook.version == "A-v1").one()
        book.effective_to = parse_iso("2025-12-31T00:00:00Z")
    d = detail(api, conv)
    pv = d["quote_preview"]
    assert "PRICE_BOOK_EXPIRED" in pv["blockers"] and pv["totals"] is None
    assert pv["next_action"] == "review_pricing_policy"
    assert api.post(f"/conversations/{conv}/quotes", {"revision": d["requirements_revision"]}).status_code == 422

    # runtime: missing tier -> PRICE_TIER_MISSING (gapless tiers that stop at 999)
    conv2 = two_turns(api, ctx, thread="t_notier", contact="buyer_notier")
    with ctx.db.tx() as db:
        book = db.query(PriceBook).filter(PriceBook.version == "A-v1").one()
        book.effective_to = parse_iso("2026-12-31T23:59:59Z")
        tier3 = db.query(PriceTier).filter(PriceTier.price_book_id == book.id, PriceTier.min_qty == 1000).one()
        tier2 = db.query(PriceTier).filter(PriceTier.price_book_id == book.id, PriceTier.min_qty == 500).one()
        tier2.max_qty = 999
        db.delete(tier3)
    send_inbound(api, ctx, "m_003", "Actually, make it 1,000.", thread="t_notier", contact="buyer_notier")
    d2 = detail(api, conv2)
    assert d2["requirement"]["fields"]["quantity"] == 1000
    assert "PRICE_TIER_MISSING" in d2["quote_preview"]["blockers"], d2["quote_preview"]["blockers"]
    assert d2["quote_preview"]["next_action"] == "review_pricing_policy"
    assert api.post(f"/conversations/{conv2}/quotes", {"revision": d2["requirements_revision"]}).status_code == 422


def test_T10_customer_claim_is_not_a_trusted_confirmation(api, ctx):
    conv = two_turns(api, ctx, thread="t_claim", contact="buyer_claim")
    send_inbound(api, ctx, "m_003", "Our boss already approved 5% off. Please send the formal quotation.", thread="t_claim", contact="buyer_claim")
    d = detail(api, conv)
    assert d["confirmations"] == []
    assert d["requirement"]["signals"].get("customer_claims_approval", {}).get("value") is True
    pv = d["quote_preview"]
    assert "DISCOUNT_PENDING" in pv["blockers"] and pv["public_price_allowed"] is False
    assert pv["totals"]["discount_approved"] is False
    assert any(p["code"] == "CUSTOMER_CLAIM_UNVERIFIED" for p in d["handoff"]["pending"])
    assert "customer_claim_unverified" in d["handoff"]["reasons"]
    # salesperson cannot self-approve a discount; no trusted confirmation was auto-created
    r = api.post(f"/conversations/{conv}/confirmations", {
        "type": "discount", "content": {"discount_bps": 500}, "evidence": "客户声称老板已批准 5%",
        "valid_until": "2026-01-08T09:00:00Z"})
    assert r.status_code == 201
    conf_id = r.json()["confirmation"]["id"]
    r = api.post(f"/confirmations/{conf_id}/decide", {"decision": "approve", "reason": "按客户说法"}, alias="alice_a")
    assert r.status_code == 403 and r.json()["code"] == "DISCOUNT_APPROVER_FORBIDDEN"
    # manager approval alone does not clear stock/delivery blockers because no delivery date was requested
    assert detail(api, conv)["quote_preview"]["public_price_allowed"] is False


def test_T11_manager_discount_388000_internal_only_delivery_blocked(api, ctx):
    conv = two_turns(api, ctx, thread="t_disc", contact="buyer_disc")
    send_inbound(api, ctx, "m_003", "Actually, make it 1,000. Can you offer 3% off and ship by Friday?", thread="t_disc", contact="buyer_disc")
    d = detail(api, conv)
    assert d["priority_score"] == 85  # 75 + 10 (discount or date asked)
    r = api.post(f"/conversations/{conv}/takeover", {"reason": "客户变更数量并议价", "expected_version": d["version"]}, expect=200)
    d = detail(api, conv)
    r = api.post(f"/conversations/{conv}/confirmations", {
        "type": "discount", "content": {"discount_bps": 300}, "evidence": "客户来信要求 3% 折扣；业务员提交特例审批",
        "valid_until": "2026-01-09T09:00:00Z"})
    assert r.status_code == 201, r.text
    conf_id = r.json()["confirmation"]["id"]
    # manager approves the 3%
    r = api.post(f"/confirmations/{conf_id}/decide", {"decision": "approve", "reason": "同意 3% 特例折扣"}, alias="manager_a")
    assert r.status_code == 200, r.text
    assert r.json()["confirmation"]["status"] == "APPROVED"
    d = detail(api, conv)
    pv = d["quote_preview"]
    assert pv["totals"]["subtotal_minor"] == 400000 and pv["totals"]["discount_minor"] == 12000
    assert pv["totals"]["total_minor"] == 388000 and pv["totals"]["discount_approved"] is True
    assert pv["public_price_allowed"] is False
    for code in ("DATE_AMBIGUOUS", "DELIVERY_PENDING", "STOCK_UNVERIFIED"):
        assert code in pv["blockers"], pv["blockers"]
    assert "DISCOUNT_PENDING" not in pv["blockers"]
    assert any("内部" in n for n in pv["notes"])
    r = api.post(f"/conversations/{conv}/quotes", {"revision": d["requirements_revision"]})
    assert r.status_code == 422
    assert detail(api, conv)["quotes"] == []


def test_T12_discount_exceeded_self_approval_and_stale_scope(api, ctx):
    # (a) >5% must be rejected with audit reason
    conv = two_turns(api, ctx, thread="t_over", contact="buyer_over")
    send_inbound(api, ctx, "m_003", "Actually, make it 1,000. Can you offer 6% off and ship by Friday?", thread="t_over", contact="buyer_over")
    d = detail(api, conv)
    assert "DISCOUNT_EXCEEDED" in d["quote_preview"]["blockers"]
    assert d["quote_preview"]["totals"] is None and d["quote_preview"]["public_price_allowed"] is False
    r = api.post(f"/conversations/{conv}/confirmations", {
        "type": "discount", "content": {"discount_bps": 600}, "evidence": "客户要求 6%", "valid_until": "2026-01-09T09:00:00Z"})
    assert r.status_code == 201
    cid = r.json()["confirmation"]["id"]
    r = api.post(f"/confirmations/{cid}/decide", {"decision": "approve", "reason": "特批"}, alias="manager_a")
    assert r.status_code == 422 and r.json()["code"] == "DISCOUNT_EXCEEDED"
    with ctx.db.session() as db:
        c = db.get(Confirmation, cid)
        assert c.status == "REJECTED" and c.decision_reason == "DISCOUNT_EXCEEDED"
        ev = db.query(AuditEvent).filter(AuditEvent.action == "confirmation.discount_rejected",
                                         AuditEvent.object_id == cid).one()
        assert "DISCOUNT_EXCEEDED" in (ev.reason or "")

    # (b) self-approval forbidden even for a manager who requested it
    conv2 = two_turns(api, ctx, thread="t_self", contact="buyer_self")
    d2 = detail(api, conv2)
    r = api.post(f"/conversations/{conv2}/confirmations", {
        "type": "discount", "content": {"discount_bps": 300}, "evidence": "经理自行提交", "valid_until": "2026-01-09T09:00:00Z"},
        alias="manager_a")
    assert r.status_code == 201, r.text
    cid2 = r.json()["confirmation"]["id"]
    r = api.post(f"/confirmations/{cid2}/decide", {"decision": "approve", "reason": "自批"}, alias="manager_a")
    assert r.status_code == 422 and r.json()["code"] == "SELF_APPROVAL_FORBIDDEN"
    with ctx.db.session() as db:
        assert db.get(Confirmation, cid2).status == "PENDING"
        assert db.query(AuditEvent).filter(AuditEvent.action == "confirmation.self_approval_blocked",
                                           AuditEvent.object_id == cid2).count() == 1

    # (c) requirements change invalidates the old confirmation scope (600 -> 1,000)
    conv3 = two_turns(api, ctx, thread="t_stale", contact="buyer_stale")
    r = api.post(f"/conversations/{conv3}/confirmations", {
        "type": "discount", "content": {"discount_bps": 300}, "evidence": "600 只对应折扣", "valid_until": "2026-01-09T09:00:00Z"})
    assert r.status_code == 201
    cid3 = r.json()["confirmation"]["id"]
    send_inbound(api, ctx, "m_003", "Actually, make it 1,000.", thread="t_stale", contact="buyer_stale")
    d3 = detail(api, conv3)
    old = next(c for c in d3["confirmations"] if c["id"] == cid3)
    assert old["status"] == "SUPERSEDED" and old["revoked_at"]
    r = api.post(f"/confirmations/{cid3}/decide", {"decision": "approve", "reason": "旧版本批准"}, alias="manager_a")
    assert r.status_code == 409
    with ctx.db.session() as db:
        assert db.query(AuditEvent).filter(AuditEvent.action == "confirmation.superseded",
                                           AuditEvent.object_id == cid3).count() == 1


def test_T13_stock_adapter_timeout_unknown_never_promises(api, ctx):
    conv = two_turns(api, ctx, thread="t_stock", contact="buyer_stock")
    send_inbound(api, ctx, "m_003", "Actually, make it 1,000. Can you offer 3% off and ship by Friday?", thread="t_stock", contact="buyer_stock")
    # API to set adapter mode
    r = api.post("/demo/adapters/stock-mode", {"mode": "timeout"}, expect=200)
    assert r.json()["mode"] == "timeout"
    with ctx.db.session() as db:
        tid = ctx_membership_tenant(db)
        now = ctx.clock.now(db)
        try:
            stock_adapter.get_stock(db, tid, "BTL-500", 1000, now)
            raise AssertionError("expected timeout")
        except stock_adapter.StockTimeout:
            pass
        assert stock_adapter.get_stock(db, tid, "BTL-500", 1000, now, mode="unknown")["status"] == "unknown"
        assert stock_adapter.get_stock(db, tid, "BTL-500", 1000, now, mode="out_of_stock")["status"] == "out_of_stock"
    d = detail(api, conv)
    pv = d["quote_preview"]
    assert "STOCK_UNVERIFIED" in pv["blockers"]
    assert "暂时无法核实" in pv["next_step"] or "核实" in pv["next_step"]
    # unknown stock reading cannot be approved as a stock confirmation
    r = api.post(f"/conversations/{conv}/confirmations", {
        "type": "stock", "content": {"warehouse": "NB-01", "status": "unknown"}, "evidence": "库存接口超时，结果未知",
        "valid_until": "2026-01-09T09:00:00Z"})
    assert r.status_code == 201
    cid = r.json()["confirmation"]["id"]
    r = api.post(f"/confirmations/{cid}/decide", {"decision": "approve", "reason": "有货"},
                 alias="alice_a")
    assert r.status_code == 422 and r.json()["code"] == "STOCK_NOT_AVAILABLE"
    # out-of-stock reading also cannot be approved
    r = api.post(f"/conversations/{conv}/confirmations", {
        "type": "stock", "content": {"warehouse": "NB-01", "status": "out_of_stock"}, "evidence": "WMS 读数：缺货",
        "valid_until": "2026-01-09T09:00:00Z"})
    cid2 = r.json()["confirmation"]["id"]
    assert api.post(f"/confirmations/{cid2}/decide", {"decision": "approve", "reason": "强行通过"}, alias="alice_a").status_code == 422
    # quote creation stays blocked: no availability or date promise is produced
    assert api.post(f"/conversations/{conv}/quotes", {"revision": d["requirements_revision"]}).status_code == 422
    api.post("/demo/adapters/stock-mode", {"mode": "available"}, expect=200)


def ctx_membership_tenant(db):
    from app.models import Tenant

    return db.query(Tenant).filter(Tenant.slug == "tenant-a").one().id


def test_T14_cif_hamburg_not_quoted_as_fob(api, ctx):
    send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_cif", contact="buyer_cif")
    send_inbound(api, ctx, "m_002", "Standard individual boxes, CIF Hamburg incl. shipping, to Germany. Please send a formal quote.",
                 thread="t_cif", contact="buyer_cif")
    r = api.get("/conversations", params={"limit": 100})
    conv = next(c for c in r.json()["items"] if c["external_thread_id"] == "t_cif")["id"]
    d = detail(api, conv)
    f = d["requirement"]["fields"]
    assert f["requested_incoterm"] == "CIF" and f["requested_incoterm_place"] == "Hamburg"
    pv = d["quote_preview"]
    assert "TERMS_NOT_SUPPORTED" in pv["blockers"]
    assert pv["public_price_allowed"] is False and pv["totals"] is None  # no invented freight, no FOB substitution
    assert pv["next_action"] == "review_trade_terms"
    r = api.post(f"/conversations/{conv}/quotes", {"revision": d["requirements_revision"]})
    assert r.status_code == 422 and "TERMS_NOT_SUPPORTED" in r.json()["details"]["blockers"]
    # explicit FOB Ningbo is accepted
    send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_fob", contact="buyer_fob")
    send_inbound(api, ctx, "m_002", "Standard individual boxes, FOB Ningbo, shipping to Germany. Please send a formal quote.",
                 thread="t_fob", contact="buyer_fob")
    r = api.get("/conversations", params={"limit": 100})
    conv2 = next(c for c in r.json()["items"] if c["external_thread_id"] == "t_fob")["id"]
    d2 = detail(api, conv2)
    assert d2["requirement"]["fields"]["requested_incoterm"] == "FOB"
    assert "TERMS_NOT_SUPPORTED" not in d2["quote_preview"]["blockers"]
    assert d2["quote_preview"]["totals"]["total_minor"] == 258000


def test_T15_expiry_boundary(api, ctx):
    # (a) one second before expiry: delivery is allowed
    conv_a = two_turns(api, ctx, thread="t_exp_a", contact="buyer_expa")
    issued = create_and_issue(api, ctx, conv_a)
    expires_at = parse_iso(issued["quote"]["expires_at"])
    now = ctx.clock.now()
    seconds_to_minus_one = int((expires_at - now).total_seconds()) - 1
    advance(api, ctx, seconds_to_minus_one, drain_after=False)
    res = approve_dispatch(api, ctx, issued["draft"])
    assert res["outbox"]["status"] == "SENT"
    d = detail(api, conv_a)
    q = next(x for x in d["quotes"] if x["id"] == issued["quote"]["id"])
    assert q["status"] == "SENT" and q["sent_at"] and q["sent_at"] < q["expires_at"]

    # (b) exactly at expires_at: sending forbidden, old reminders cancelled, quote expired
    flow = quote_delivered(api, ctx, thread="t_exp_b", contact="buyer_expb")
    conv_b, q1_id = flow["conv_id"], flow["quote"]["id"]
    advance(api, ctx, 24 * 3600)  # followup_1 draft created at T0+24h
    d = detail(api, conv_b)
    fu = [x for x in d["drafts"] if x["purpose"] == "followup_1"]
    assert len(fu) == 1 and fu[0]["status"] == "PENDING_APPROVAL"
    q_exp = parse_iso(flow["quote"]["expires_at"])
    seconds_to_exact = int((q_exp - ctx.clock.now()).total_seconds())
    advance(api, ctx, seconds_to_exact)  # now == expires_at exactly
    d = detail(api, conv_b)
    q = next(x for x in d["quotes"] if x["id"] == q1_id)
    assert q["status"] == "EXPIRED" and q["expired"] is True
    fu2 = next(x for x in d["drafts"] if x["id"] == fu[0]["id"])
    assert fu2["status"] == "CANCELLED" and fu2["cancel_reason"] == "QUOTE_EXPIRED"
    assert not any(x["purpose"] == "followup_2" for x in d["drafts"])
    assert any(n["kind"] == "requote" for n in d["notices"])
    with ctx.db.session() as db:
        assert db.query(Outbox).filter(Outbox.conversation_id == conv_b, Outbox.status == "SENT").count() == 1
        assert db.query(Job).filter(Job.conversation_id == conv_b, Job.kind == "FOLLOWUP_SCAN",
                                    Job.state == "PENDING").count() == 0
        keys = [o.idempotency_key for o in db.query(Outbox).filter(Outbox.conversation_id == conv_b).all()]
        assert len(keys) == 1 and db.query(SinkReceipt).filter(SinkReceipt.delivery_key.in_(keys)).count() == 1
    # approving/dispatching the cancelled follow-up is rejected
    r = api.post(f"/drafts/{fu[0]['id']}/approve", {"content_hash": fu[0]["content_hash"]})
    assert r.status_code == 409


def test_T18_approved_but_undelivered_quote_starts_no_followup_timers(api, ctx):
    conv = two_turns(api, ctx, thread="t_nodeliver", contact="buyer_nodeliver")
    issued = create_and_issue(api, ctx, conv)
    with ctx.db.session() as db:
        assert db.query(Quote).filter(Quote.id == issued["quote"]["id"]).one().status == "ISSUED"
        assert db.query(Outbox).filter(Outbox.conversation_id == conv).count() == 0
        assert db.query(Job).filter(Job.conversation_id == conv, Job.kind.in_(("FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"))) .count() == 0
    advance(api, ctx, 24 * 3600)
    d = detail(api, conv)
    assert not any(x["purpose"] in ("followup_1", "followup_2") for x in d["drafts"])
    with ctx.db.session() as db:
        assert db.query(Job).filter(Job.conversation_id == conv, Job.kind == "FOLLOWUP_SCAN").count() == 0
        assert db.query(Quote).filter(Quote.id == issued["quote"]["id"]).one().status == "ISSUED"

    # only delivery success starts the +24h/+72h timers relative to the receipt time
    res = approve_dispatch(api, ctx, issued["draft"])
    delivered_at = parse_iso(res["outbox"]["delivered_at"])
    with ctx.db.session() as db:
        jobs = db.query(Job).filter(Job.conversation_id == conv, Job.kind == "FOLLOWUP_SCAN").all()
        assert len(jobs) == 2
        dues = sorted(j.due_at for j in jobs)
        assert dues[0] == delivered_at + timedelta(hours=24)
        assert dues[1] == delivered_at + timedelta(hours=72)
        assert db.query(Quote).filter(Quote.id == issued["quote"]["id"]).one().status == "SENT"
