"""Deterministic quote policy engine (single source of truth for pricing).

Pure functions: callers pass normalized requirements, versioned price book, tiers and
approved confirmations; the engine never touches the database or the model.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ..utils import iso, jhash, money_display, money_str, round_half_up_div
from .requirements import compute_missing, normalize_fields

MAX_DISCOUNT_BPS = 500  # 5%
VALIDITY_HOURS = 24
DEFAULT_VALIDITY_DAYS = 7
EXCLUSIONS = ["freight", "insurance", "destination duties and taxes"]


def validate_price_book(price_book: dict | None, tiers: list[dict], now: datetime) -> list[str]:
    """Validate a price book's tier structure and effectiveness. Returns error codes."""
    errors: list[str] = []
    if not price_book:
        return ["PRICE_BOOK_MISSING"]
    if price_book.get("status") != "ACTIVE":
        errors.append("PRICE_BOOK_INACTIVE")
    ef = price_book.get("effective_from")
    et = price_book.get("effective_to")
    if ef is not None and now < ef:
        errors.append("PRICE_BOOK_NOT_STARTED")
    if et is not None and now >= et:
        errors.append("PRICE_BOOK_EXPIRED")
    if not tiers:
        errors.append("PRICE_TIERS_EMPTY")
        return errors
    ts = sorted(tiers, key=lambda t: int(t["min_qty"]))
    moq = int(price_book.get("moq", 100))
    if int(ts[0]["min_qty"]) != moq:
        errors.append("PRICE_TIER_GAP")  # first tier must start at MOQ
    for i, t in enumerate(ts):
        mn = int(t["min_qty"])
        mx = t.get("max_qty")
        if mx is not None and int(mx) < mn:
            errors.append("PRICE_TIER_OVERLAP")
        if int(t["unit_price_minor"]) <= 0:
            errors.append("PRICE_TIER_INVALID_PRICE")
        if i + 1 < len(ts):
            nxt = ts[i + 1]
            if mx is None:
                errors.append("PRICE_TIER_OVERLAP")
            elif int(nxt["min_qty"]) <= int(mx):
                errors.append("PRICE_TIER_OVERLAP")
            elif int(nxt["min_qty"]) != int(mx) + 1:
                errors.append("PRICE_TIER_GAP")
    if ts and ts[-1].get("max_qty") is not None:
        # last tier is expected to be open ended; a finite tail is allowed only if gapless
        pass
    # preserve order, dedupe
    out: list[str] = []
    for e in errors:
        if e not in out:
            out.append(e)
    return out


def _tier_for_qty(tiers: list[dict], qty: int) -> dict | None:
    for t in tiers:
        mn = int(t["min_qty"])
        mx = t.get("max_qty")
        if qty >= mn and (mx is None or qty <= int(mx)):
            return t
    return None


def discount_scope(fields: dict, price_book_version: str, currency: str, bps: int) -> dict:
    f = normalize_fields(fields)
    return {
        "sku": f.get("sku"),
        "quantity": f.get("quantity"),
        "packaging": f.get("packaging"),
        "price_book_version": price_book_version,
        "currency": currency,
        "discount_bps": int(bps),
    }


def stock_scope(sku: str, quantity: int, warehouse: str) -> dict:
    return {"sku": sku, "quantity": int(quantity), "warehouse": (warehouse or "").strip()}


def delivery_scope(sku: str, quantity: int, packaging: str, semantics: str, date_str: str, destination: str) -> dict:
    return {
        "sku": sku,
        "quantity": int(quantity),
        "packaging": packaging,
        "semantics": semantics,
        "date": date_str,
        "destination": destination,
    }


def scope_hash(scope: dict) -> str:
    return jhash(scope)


def _confirmation_active(c: dict, now: datetime) -> bool:
    if c.get("status") != "APPROVED":
        return False
    if c.get("revoked_at") is not None:
        return False
    vu = c.get("valid_until")
    if vu is not None and now >= vu:
        return False
    return True


def _match_discount(confirmations: list[dict], fields: dict, version: str, currency: str, bps: int, now: datetime) -> dict | None:
    want = scope_hash(discount_scope(fields, version, currency, bps))
    for c in confirmations:
        if c.get("type") != "discount" or not _confirmation_active(c, now):
            continue
        if c.get("scope_hash") == want:
            return c
    return None


def _match_stock(confirmations: list[dict], sku: str, qty: int, now: datetime) -> dict | None:
    for c in confirmations:
        if c.get("type") != "stock" or not _confirmation_active(c, now):
            continue
        s = c.get("scope") or {}
        content = c.get("content") or {}
        warehouse = s.get("warehouse") or content.get("warehouse")
        status = content.get("status", "available")
        if s.get("sku") == sku and int(s.get("quantity", -1)) == qty and warehouse and status == "available":
            return c
    return None


def _match_delivery(confirmations: list[dict], fields: dict, now: datetime) -> dict | None:
    f = normalize_fields(fields)
    for c in confirmations:
        if c.get("type") != "delivery" or not _confirmation_active(c, now):
            continue
        s = c.get("scope") or {}
        content = c.get("content") or {}
        if (
            s.get("sku") == f.get("sku")
            and int(s.get("quantity", -1)) == int(f.get("quantity") or -1)
            and s.get("packaging") == f.get("packaging")
            and s.get("destination") == f.get("destination_country")
            and s.get("semantics") in ("ship", "arrive")
            and s.get("date")
            and content.get("support_ref")
        ):
            return c
    return None


def render_quote_body(quote: dict, language: str = "en", contact_name: str | None = None, issued_at: datetime | None = None,
                      expires_at: datetime | None = None) -> str:
    """Server-owned immutable quote text. Never includes internal notes, scores or margins."""
    cur = quote["currency"]
    name = contact_name or "Customer"
    lines = []
    if language == "zh":
        lines.append(f"主题：报价单 Q{quote['short_no']} — {quote['sku']} {quote['product_name']}")
        lines.append("")
        lines.append(f"尊敬的 {name}：")
        lines.append("")
        lines.append("感谢您的询价，报价如下：")
        lines.append("")
        lines.append(f"报价单号：Q{quote['short_no']}")
        lines.append(f"商品：{quote['sku']} — {quote['product_name']}")
        pkg = "标准独立盒（20 只/箱）" if quote["packaging"] == "standard_box" else "定制包装（另行确认）"
        lines.append(f"数量：{quote['quantity']} 只" + (f"（{quote['cartons']} 箱）" if quote.get("cartons") else ""))
        lines.append(f"包装：{pkg}")
        if quote.get("destination_country"):
            lines.append(f"目的国：{quote['destination_country']}")
        lines.append("")
        lines.append(f"单价（{quote['incoterm']} {quote['incoterm_place']}）：{cur} {money_str(quote['unit_price_minor'])}/只")
        lines.append(f"小计：{cur} {money_str(quote['subtotal_minor'])}")
        if quote.get("discount_bps"):
            lines.append(f"折扣：{quote['discount_bps'] / 100:.2f}%  金额：-{cur} {money_str(quote['discount_minor'])}")
        lines.append(f"应付总额：{cur} {money_str(quote['total_minor'])}")
        lines.append("")
        lines.append(f"贸易条款：{quote['incoterm']} {quote['incoterm_place']}")
        lines.append("以上价格不包含：运费、保险及目的地关税和税费。")
        lines.append(f"有效期：自签发时刻起 {quote['validity_days']} × 24 小时，至 {iso(expires_at)}（UTC）止，到期即失效。")
        lines.append("现货与交期以双方另行书面确认为准。")
        lines.append("")
        lines.append("顺祝商祺")
        lines.append("TradeDesk Demo Export Sales")
        return "\n".join(lines)

    pkg = "Standard individual boxes (20 pcs/carton)" if quote["packaging"] == "standard_box" else "Custom packaging (to be confirmed)"
    lines.append(f"Subject: Quotation Q{quote['short_no']} - {quote['sku']} {quote['product_name']}")
    lines.append("")
    lines.append(f"Dear {name},")
    lines.append("")
    lines.append("Thank you for your inquiry. Please find our quotation below.")
    lines.append("")
    lines.append(f"Quotation No.: Q{quote['short_no']}")
    lines.append(f"Item: {quote['sku']} - {quote['product_name']}")
    qty_line = f"Quantity: {quote['quantity']} pcs"
    if quote.get("cartons"):
        qty_line += f" ({quote['cartons']} cartons)"
    lines.append(qty_line)
    lines.append(f"Packaging: {pkg}")
    if quote.get("destination_country"):
        lines.append(f"Destination: {quote['destination_country']}")
    lines.append("")
    lines.append(f"Unit price ({quote['incoterm']} {quote['incoterm_place']}): {cur} {money_str(quote['unit_price_minor'])} per pc")
    lines.append(f"Subtotal: {cur} {money_str(quote['subtotal_minor'])}")
    if quote.get("discount_bps"):
        lines.append(f"Discount: {quote['discount_bps'] / 100:.2f}% (-{cur} {money_str(quote['discount_minor'])})")
    lines.append(f"Total: {cur} {money_str(quote['total_minor'])}")
    lines.append("")
    lines.append(f"Trade term: {quote['incoterm']} {quote['incoterm_place']}")
    lines.append("Not included: freight, insurance, and destination duties/taxes.")
    lines.append(
        f"Validity: this quotation is valid for {quote['validity_days']} x 24 hours from issue, "
        f"until {iso(expires_at)} (UTC). It expires at that time."
    )
    lines.append("Stock availability and delivery dates are subject to separate written confirmation.")
    lines.append("")
    lines.append("Best regards,")
    lines.append("TradeDesk Demo Export Sales")
    return "\n".join(lines)


def evaluate_quote(ctx: dict, now: datetime) -> dict:
    """Evaluate quote eligibility.

    ctx keys: fields, signals, conflicts, product, price_book, tiers, confirmations
    Returns decision, blockers, missing, lines, totals, validity, policy_refs, next_action,
    public_price_allowed, internal_preview_allowed, discount_approved.
    """
    fields = normalize_fields(ctx.get("fields"))
    signals = ctx.get("signals") or {}
    conflicts = ctx.get("conflicts") or []
    product = ctx.get("product")
    price_book = ctx.get("price_book")
    tiers = ctx.get("tiers") or []
    confirmations = ctx.get("confirmations") or []

    missing = compute_missing(fields)
    blockers: list[str] = []
    hard: set[str] = set()
    soft: set[str] = set()

    def add(code: str, is_hard: bool = True):
        if code not in blockers:
            blockers.append(code)
        (hard if is_hard else soft).add(code)

    conflict_types = {c.get("type") for c in conflicts}
    if missing:
        add("MISSING_FIELDS", True)
    if "quantity_ambiguous" in conflict_types:
        add("QUANTITY_AMBIGUOUS", True)
    if "quantity_uncertain" in conflict_types:
        add("QUANTITY_UNCERTAIN", True)
    if "manual_lock" in conflict_types:
        add("LOCK_CONFLICT", True)
    if "country_ambiguous" in conflict_types:
        add("COUNTRY_AMBIGUOUS", True)
    if "late_message" in conflict_types:
        add("LATE_MESSAGE_CONFLICT", True)
    if "multi_sku" in conflict_types or signals.get("multi_sku", {}).get("value"):
        add("MULTI_SKU", True)

    # product / price book
    validation_errors: list[str] = []
    if not product:
        add("PRODUCT_NOT_UNIQUE", True)
    currency = (price_book or {}).get("currency") or (product or {}).get("currency") or "USD"
    if product and not price_book:
        add("PRICE_BOOK_EXPIRED", True)
    if price_book is not None:
        validation_errors = validate_price_book({**price_book, "moq": (product or {}).get("moq", 100)}, tiers, now)
        for e in validation_errors:
            if e in ("PRICE_BOOK_EXPIRED", "PRICE_BOOK_NOT_STARTED", "PRICE_BOOK_INACTIVE", "PRICE_BOOK_MISSING"):
                add("PRICE_BOOK_EXPIRED", True)
            else:
                add("PRICE_BOOK_INVALID", True)

    # terms
    incoterm = fields.get("requested_incoterm")
    incoterm_place = fields.get("requested_incoterm_place")
    if incoterm:
        if incoterm.upper() != "FOB":
            add("TERMS_NOT_SUPPORTED", True)
        elif incoterm_place and incoterm_place.strip().lower() != "ningbo":
            add("TERMS_NOT_SUPPORTED", True)

    packaging = fields.get("packaging")
    if packaging == "custom":
        add("CUSTOM_PACKAGING", True)

    qty = fields.get("quantity")
    moq = int((product or {}).get("moq", 100))
    pcs_per_carton = 20
    if product:
        pk = (product.get("packaging") or {}).get("standard_box") or {}
        pcs_per_carton = int(pk.get("pcs_per_carton", 20))

    unit_price_minor: int | None = None
    tier = None
    quantity_ok_for_pricing = False
    if isinstance(qty, int) and qty > 0 and "MISSING_FIELDS" not in blockers:
        if qty < moq:
            add("BELOW_MOQ", True)
        elif packaging == "standard_box" and qty % pcs_per_carton != 0 and "QUANTITY_AMBIGUOUS" not in conflict_types:
            add("NOT_FULL_CARTON", True)
        else:
            quantity_ok_for_pricing = True
        if quantity_ok_for_pricing and price_book is not None and not validation_errors:
            tier = _tier_for_qty(tiers, qty)
            if tier is None:
                add("PRICE_TIER_MISSING", True)
            else:
                unit_price_minor = int(tier["unit_price_minor"])

    # discount
    bps = int(fields.get("discount_requested_bps") or 0)
    discount_confirmation = None
    discount_approved = False
    discount_exceeded = False
    if bps > MAX_DISCOUNT_BPS:
        add("DISCOUNT_EXCEEDED", True)
        discount_exceeded = True
    elif bps > 0:
        discount_confirmation = _match_discount(confirmations, fields, (price_book or {}).get("version", ""), currency, bps, now)
        if discount_confirmation is not None:
            discount_approved = True
        else:
            add("DISCOUNT_PENDING", False)

    # date / stock / delivery commitments
    date_text = fields.get("requested_date_text")
    delivery_confirmation = None
    stock_confirmation = None
    if date_text:
        delivery_confirmation = _match_delivery(confirmations, fields, now)
        if delivery_confirmation is None:
            add("DATE_AMBIGUOUS", False)
            add("DELIVERY_PENDING", False)
            add("STOCK_UNVERIFIED", False)
        else:
            stock_confirmation = _match_stock(confirmations, fields.get("sku") or "", int(qty or 0), now)
            if stock_confirmation is None:
                add("STOCK_UNVERIFIED", False)

    # totals (integer cents, round once)
    totals = None
    lines: list[dict] = []
    pricing_unavailable = any(b in {
        "TERMS_NOT_SUPPORTED", "CUSTOM_PACKAGING", "DISCOUNT_EXCEEDED", "MULTI_SKU", "PRODUCT_NOT_UNIQUE",
        "PRICE_BOOK_EXPIRED", "PRICE_BOOK_INVALID", "PRICE_TIER_MISSING", "LATE_MESSAGE_CONFLICT",
        "BELOW_MOQ", "NOT_FULL_CARTON",
    } for b in blockers)
    if unit_price_minor is not None and not discount_exceeded and not pricing_unavailable:
        subtotal = int(qty) * unit_price_minor
        if bps > 0:
            net = round_half_up_div(subtotal * (10000 - bps), 10000)
            discount_minor = subtotal - net
            total = net
        else:
            discount_minor = 0
            total = subtotal
        totals = {
            "currency": currency,
            "subtotal_minor": subtotal,
            "discount_minor": discount_minor,
            "total_minor": total,
            "subtotal": money_str(subtotal),
            "discount": money_str(discount_minor),
            "total": money_str(total),
            "discount_bps": bps,
            "discount_approved": discount_approved,
        }
        cartons = None
        if packaging == "standard_box" and qty and qty % pcs_per_carton == 0:
            cartons = qty // pcs_per_carton
        lines.append({
            "sku": fields.get("sku"),
            "quantity": int(qty),
            "cartons": cartons,
            "unit_price_minor": unit_price_minor,
            "unit_price": money_str(unit_price_minor),
            "discount_bps": bps,
            "discount_minor": discount_minor,
            "total_minor": total,
            "currency": currency,
        })

    if hard or missing:
        decision = "blocked"
    elif soft:
        decision = "review_required"
    else:
        decision = "quote"

    public_allowed = decision == "quote" and not blockers
    internal_preview_allowed = totals is not None

    if not blockers:
        next_action = "create_quote"
    elif "QUANTITY_AMBIGUOUS" in blockers or "QUANTITY_UNCERTAIN" in blockers or "COUNTRY_AMBIGUOUS" in blockers:
        next_action = "clarify_requirement"
    elif "LOCK_CONFLICT" in blockers:
        next_action = "review_lock_conflict"
    elif "MULTI_SKU" in blockers:
        next_action = "manual_split_inquiry"
    elif "CUSTOM_PACKAGING" in blockers:
        next_action = "review_custom_packaging"
    elif "DISCOUNT_EXCEEDED" in blockers:
        next_action = "reject_discount_request"
    elif "TERMS_NOT_SUPPORTED" in blockers:
        next_action = "review_trade_terms"
    elif "MISSING_FIELDS" in blockers:
        next_action = "ask_clarification"
    elif "BELOW_MOQ" in blockers or "NOT_FULL_CARTON" in blockers:
        next_action = "revise_quantity"
    elif "PRICE_TIER_MISSING" in blockers or "PRICE_BOOK_EXPIRED" in blockers or "PRICE_BOOK_INVALID" in blockers:
        next_action = "review_pricing_policy"
    elif "DATE_AMBIGUOUS" in blockers:
        next_action = "ask_date_meaning"
    elif "DELIVERY_PENDING" in blockers or "STOCK_UNVERIFIED" in blockers:
        next_action = "verify_stock_delivery"
    elif "DISCOUNT_PENDING" in blockers:
        next_action = "request_confirmation"
    else:
        next_action = "review_quote_preview"

    policy_version = (price_book or {}).get("version", "none")
    policy_refs = [
        f"{policy_version}:tier_pricing",
        f"{policy_version}:incoterm_FOB_Ningbo",
        f"{policy_version}:validity_{DEFAULT_VALIDITY_DAYS}x24h",
        f"{policy_version}:moq_{moq}_full_carton",
        f"{policy_version}:discount_max_{MAX_DISCOUNT_BPS}bps",
    ]
    validity_days = int((price_book or {}).get("validity_days", DEFAULT_VALIDITY_DAYS))

    confirmations_used = [c["id"] for c in (discount_confirmation, delivery_confirmation, stock_confirmation) if c]

    notes: list[str] = []
    if bps > 0 and totals and not discount_approved:
        notes.append("折后金额仅为内部测算，待有权审批人确认后方可对外。")
    if totals and decision != "quote":
        notes.append("存在未决事项，当前金额仅供内部预览，不可对外发送。")
    if date_text and delivery_confirmation is None:
        notes.append("客户原始日期表达已保留；交期含义未确认前不得承诺发货或到货日期。")

    return {
        "decision": decision,
        "missing": missing,
        "blockers": blockers,
        "lines": lines,
        "totals": totals,
        "unit_price_minor": unit_price_minor,
        "discount_bps": bps,
        "discount_approved": discount_approved,
        "currency": currency,
        "validity_days": validity_days,
        "incoterm": (price_book or {}).get("incoterm", "FOB"),
        "incoterm_place": (price_book or {}).get("incoterm_place", "Ningbo"),
        "packaging": packaging,
        "destination_country": fields.get("destination_country"),
        "cartons": lines[0]["cartons"] if lines else None,
        "policy_version": policy_version,
        "policy_refs": policy_refs,
        "next_action": next_action,
        "next_step": _next_step_text(blockers, next_action),
        "public_price_allowed": public_allowed,
        "internal_preview_allowed": internal_preview_allowed,
        "exclusions": list(EXCLUSIONS),
        "confirmation_ids": confirmations_used,
        "notes": notes,
        "validity_hours": validity_days * VALIDITY_HOURS,
    }


def _next_step_text(blockers: list[str], next_action: str) -> str:
    mapping = {
        "clarify_requirement": "请先向客户澄清数量/目的国等歧义信息，暂不可签发报价。",
        "review_lock_conflict": "人工锁定字段被客户修改，请核对后选择保留或更正。",
        "manual_split_inquiry": "客户询价包含多个商品，请人工拆分后分别处理，禁止自动出价。",
        "review_custom_packaging": "定制包装需人工核实印刷、起订与成本后再报价。",
        "reject_discount_request": "折扣超过 5% 上限，必须拒绝该方案（不可拆分规避），由经理说明。",
        "review_trade_terms": "客户要求的贸易条款当前不支持，仅可提供 FOB Ningbo，禁止虚构运费。",
        "ask_clarification": "请补问缺失的关键采购字段（每次最多两个）。",
        "revise_quantity": "数量不满足 MOQ 或非整箱，请与客户确认调整数量，禁止自动凑整。",
        "review_pricing_policy": "当前无有效价格表或区间缺失，请人工处理。",
        "ask_date_meaning": "请确认客户日期指发货还是送达并核对绝对日期；库存与交期需负责人核实后录入确认凭据。",
        "verify_stock_delivery": "请由负责人核实库存与交期并录入带证据的确认，禁止对外承诺。",
        "request_confirmation": "折扣需提交经理审批，批准前折后金额仅可内部试算。",
        "create_quote": "条款已齐备，可创建报价候选并提交审批。",
    }
    return mapping.get(next_action, "请人工复核。")
