"""Sensitive confirmations: discount / stock / delivery with scope binding and role checks."""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy.orm import Session

from ..domain.quote_policy import (
    MAX_DISCOUNT_BPS,
    delivery_scope,
    discount_scope,
    scope_hash,
    stock_scope,
)
from ..errors import AppError, ConflictError, ForbiddenError, PreconditionError
from ..models import Confirmation, Contact, Conversation, Requirement
from ..utils import iso, parse_iso
from .audit import audit
from .common import build_quote_ctx

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _current_fields(db: Session, conv: Conversation) -> dict:
    req = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
    return (req.fields if req else {}) or {}


def _current_scope(db: Session, conv: Conversation, ctype: str, content: dict, now: datetime, price_book_version: str) -> dict:
    fields = _current_fields(db, conv)
    currency = "USD"
    if ctype == "discount":
        return discount_scope(fields, price_book_version, currency, int(content["discount_bps"]))
    if ctype == "stock":
        return stock_scope(fields["sku"], int(fields["quantity"]), content.get("warehouse", ""))
    if ctype == "delivery":
        return delivery_scope(fields["sku"], int(fields["quantity"]), fields.get("packaging"),
                              content["semantics"], content["date"], fields.get("destination_country"))
    raise AppError("unknown confirmation type", code="INVALID_CONFIRMATION_TYPE", status=400)


def create_confirmation(ctx, db: Session, conv: Conversation, actor_id: str, data: dict,
                        trace_id: str | None = None) -> Confirmation:
    now = ctx.clock.now(db)
    ctype = data.get("type")
    if ctype not in ("discount", "stock", "delivery"):
        raise AppError("confirmation type must be discount, stock or delivery", code="INVALID_CONFIRMATION_TYPE", status=400)
    evidence = (data.get("evidence") or "").strip()
    if not evidence:
        raise PreconditionError("确认凭据必须填写来源证据（如库存系统记录号/邮件编号）。", code="EVIDENCE_REQUIRED",
                                next_action="provide_evidence")
    try:
        valid_until = parse_iso(data["valid_until"]) if data.get("valid_until") else None
    except Exception:
        raise AppError("valid_until must be ISO 8601", code="INVALID_VALID_UNTIL", status=400)
    if valid_until is None or valid_until <= now:
        raise PreconditionError("确认有效期 valid_until 必须晚于当前时间。", code="INVALID_VALID_UNTIL",
                                next_action="provide_valid_until")
    raw_content = data.get("content") or {}
    if not isinstance(raw_content, dict):
        raise AppError("content must be an object", code="INVALID_CONTENT", status=400)

    fields = _current_fields(db, conv)
    qctx = build_quote_ctx(db, conv.tenant_id, conv.id, fields, {}, [], now)
    pb = qctx.get("price_book")
    pb_version = (pb or {}).get("version", "")
    currency = (pb or {}).get("currency", "USD")

    if ctype == "discount":
        try:
            bps = int(raw_content.get("discount_bps"))
        except (TypeError, ValueError):
            raise AppError("content.discount_bps must be an integer (basis points)", code="INVALID_CONTENT", status=400)
        if bps <= 0 or bps > 10000:
            raise AppError("discount_bps out of range", code="INVALID_CONTENT", status=400)
        if not fields.get("sku") or not fields.get("quantity") or not pb:
            raise PreconditionError("需求或价格表未齐备，无法提交折扣确认。", code="REQUIREMENTS_INCOMPLETE")
        content = {"discount_bps": bps, "note": raw_content.get("note")}
        scope = discount_scope(fields, pb_version, currency, bps)
    elif ctype == "stock":
        warehouse = str(raw_content.get("warehouse") or "").strip()
        status = str(raw_content.get("status") or "available")
        if not warehouse:
            raise AppError("content.warehouse is required", code="INVALID_CONTENT", status=400)
        if status not in ("available", "out_of_stock", "unknown"):
            raise AppError("content.status must be available, out_of_stock or unknown", code="INVALID_CONTENT", status=400)
        if not fields.get("sku") or not fields.get("quantity"):
            raise PreconditionError("需求缺少 SKU 或数量，无法提交库存确认。", code="REQUIREMENTS_INCOMPLETE")
        if raw_content.get("sku") not in (None, fields["sku"]) or (
            raw_content.get("quantity") is not None and int(raw_content["quantity"]) != int(fields["quantity"])
        ):
            raise ConflictError("库存确认的数量/SKU 与当前需求不一致，请刷新后重新填写。", code="STALE_SCOPE",
                                next_action="reload_requirements")
        content = {"sku": fields["sku"], "quantity": int(fields["quantity"]), "warehouse": warehouse,
                   "status": status, "source": raw_content.get("source")}
        scope = stock_scope(fields["sku"], int(fields["quantity"]), warehouse)
    else:  # delivery
        semantics = raw_content.get("semantics")
        date_str = str(raw_content.get("date") or "")
        support_ref = str(raw_content.get("support_ref") or "").strip()
        if semantics not in ("ship", "arrive"):
            raise PreconditionError("请先明确交付日期含义（semantics 必须为 ship 发货 或 arrive 送达）。",
                                    code="DELIVERY_SEMANTICS_REQUIRED", next_action="confirm_date_meaning")
        if not DATE_RE.match(date_str):
            raise AppError("content.date must be an absolute date YYYY-MM-DD", code="INVALID_CONTENT", status=400)
        try:
            d = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            raise AppError("content.date is not a valid date", code="INVALID_CONTENT", status=400)
        if d.date() < now.date():
            raise PreconditionError("交付日期不能早于当前日期。", code="INVALID_DELIVERY_DATE")
        if not support_ref:
            raise PreconditionError("交期确认必须提供支撑记录（support_ref）。", code="EVIDENCE_REQUIRED",
                                    next_action="provide_evidence")
        if not fields.get("sku") or not fields.get("quantity") or not fields.get("packaging") \
                or not fields.get("destination_country"):
            raise PreconditionError("需求缺少 SKU/数量/包装/目的国，无法提交交期确认。", code="REQUIREMENTS_INCOMPLETE")
        content = {"sku": fields["sku"], "quantity": int(fields["quantity"]), "semantics": semantics,
                   "date": date_str, "support_ref": support_ref, "note": raw_content.get("note")}
        scope = delivery_scope(fields["sku"], int(fields["quantity"]), fields["packaging"], semantics, date_str,
                               fields["destination_country"])

    # supersede older pending requests of same type
    for old in db.query(Confirmation).filter(Confirmation.conversation_id == conv.id, Confirmation.type == ctype,
                                             Confirmation.status == "PENDING").all():
        old.status = "SUPERSEDED"
        old.revoked_at = now
    conf = Confirmation(
        tenant_id=conv.tenant_id, conversation_id=conv.id, type=ctype, status="PENDING",
        requested_by=actor_id, content=content, scope=scope, scope_hash=scope_hash(scope),
        evidence=evidence, valid_until=valid_until, version=1,
    )
    db.add(conf)
    db.flush()
    conv.version = conv.version + 1
    audit(db, conv.tenant_id, actor_id, "confirmation.created", "confirmation", conf.id,
          after={"type": ctype, "scope": scope, "scope_hash": conf.scope_hash, "valid_until": iso(valid_until),
                 "content": content}, trace_id=trace_id)
    return conf


def decide_confirmation(ctx, db: Session, conf: Confirmation, actor_membership, decision: str, reason: str | None,
                        trace_id: str | None = None) -> Confirmation:
    now = ctx.clock.now(db)
    if decision not in ("approve", "reject"):
        raise AppError("decision must be approve or reject", code="INVALID_DECISION", status=400)
    conv = db.get(Conversation, conf.conversation_id)
    actor_id = actor_membership.user_id
    if conf.status != "PENDING":
        raise ConflictError(f"确认单状态为 {conf.status}，不可重复审批", code="CONFIRMATION_NOT_PENDING",
                            next_action="reload_confirmations")

    if decision == "reject":
        before = conf.status
        conf.status = "REJECTED"
        conf.decided_by = actor_id
        conf.decision_reason = reason or "rejected"
        conf.updated_at = now
        conf.version += 1
        audit(db, conf.tenant_id, actor_id, "confirmation.rejected", "confirmation", conf.id, reason=reason,
              before={"status": before}, after={"status": "REJECTED"}, trace_id=trace_id)
        db.flush()
        return conf

    fields = _current_fields(db, conv)
    qctx = build_quote_ctx(db, conv.tenant_id, conv.id, fields, {}, [], now)
    pb = qctx.get("price_book")
    pb_version = (pb or {}).get("version", "")

    if conf.type == "discount":
        if actor_membership.role != "manager":
            raise ForbiddenError("只有销售经理可以审批特例折扣。", code="DISCOUNT_APPROVER_FORBIDDEN",
                                 next_action="request_manager_approval")
        if actor_membership.user_id == conf.requested_by:
            audit(db, conf.tenant_id, actor_id, "confirmation.self_approval_blocked", "confirmation", conf.id,
                  reason="requester cannot approve own discount", trace_id=trace_id)
            conf.decision_reason = "SELF_APPROVAL_FORBIDDEN"
            raise PreconditionError("不能自提自批折扣审批。", code="SELF_APPROVAL_FORBIDDEN", next_action="other_manager")
        bps = int(conf.content.get("discount_bps", 0))
        if bps > MAX_DISCOUNT_BPS:
            conf.status = "REJECTED"
            conf.decided_by = actor_id
            conf.decision_reason = "DISCOUNT_EXCEEDED"
            conf.revoked_at = now
            audit(db, conf.tenant_id, actor_id, "confirmation.discount_rejected", "confirmation", conf.id,
                  reason=f"DISCOUNT_EXCEEDED: {bps}bps > {MAX_DISCOUNT_BPS}bps (no splitting allowed)",
                  after={"status": "REJECTED", "discount_bps": bps}, trace_id=trace_id)
            db.flush()
            raise PreconditionError("折扣超过 5% 上限，必须拒绝该方案，且不可拆分规避。", code="DISCOUNT_EXCEEDED",
                                    next_action="reject_discount_request")
    elif actor_membership.role != "manager" and not actor_membership.can_confirm_stock:
        raise ForbiddenError("当前身份没有库存/交期确认权限。", code="CONFIRMATION_PERMISSION_DENIED",
                             next_action="request_authorized_salesperson")

    if conf.valid_until is not None and now >= conf.valid_until:
        conf.status = "REJECTED"
        conf.decided_by = actor_id
        conf.decision_reason = "EXPIRED_CONFIRMATION"
        audit(db, conf.tenant_id, actor_id, "confirmation.expired", "confirmation", conf.id,
              reason="valid_until passed", trace_id=trace_id)
        db.flush()
        raise PreconditionError("确认已超过有效期，请重新核实并提交。", code="EXPIRED_CONFIRMATION",
                                next_action="recreate_confirmation")

    if conf.type == "stock" and conf.content.get("status", "available") != "available":
        conf.decision_reason = "STOCK_NOT_AVAILABLE"
        raise PreconditionError("库存状态不是可用（available），不能批准为库存确认。", code="STOCK_NOT_AVAILABLE",
                                next_action="recheck_stock")

    # scope must still match current requirements & price version
    try:
        current_scope = _current_scope(db, conv, conf.type, conf.content, now, pb_version)
    except Exception:
        current_scope = None
    if current_scope is None or scope_hash(current_scope) != conf.scope_hash:
        before = conf.status
        conf.status = "SUPERSEDED"
        conf.revoked_at = now
        conf.decided_by = actor_id
        conf.decision_reason = "STALE_CONFIRMATION"
        audit(db, conf.tenant_id, actor_id, "confirmation.stale_rejected", "confirmation", conf.id,
              reason="scope no longer matches current requirements/policy", before={"status": before},
              after={"status": "SUPERSEDED"}, trace_id=trace_id)
        db.flush()
        raise ConflictError("需求或价格版本已变化，该确认凭据已失效，请基于最新需求重新核实。",
                            code="STALE_CONFIRMATION", next_action="recreate_confirmation")

    before = conf.status
    conf.status = "APPROVED"
    conf.decided_by = actor_id
    conf.decision_reason = reason
    conf.updated_at = now
    conf.version += 1
    audit(db, conf.tenant_id, actor_id, "confirmation.approved", "confirmation", conf.id, reason=reason,
          before={"status": before}, after={"status": "APPROVED", "scope_hash": conf.scope_hash,
                                            "content": conf.content}, trace_id=trace_id)
    db.flush()
    return conf
