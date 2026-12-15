"""Validation of model-proposed changes against source evidence and allowed fields."""
from __future__ import annotations

import re
from typing import Any

from pydantic import ValidationError

from ..domain.requirements import ALLOWED_FIELDS
from ..utils import digits_only
from .schema import SIGNAL_KINDS, TurnExtraction

PACKAGING_VALUES = {"standard_box", "custom", "unknown"}
COLOR_VALUES = {"black", "white"}
INCOTERMS = {"FOB", "CIF", "CFR", "EXW", "DAP", "DDP", "CIP", "FCA", "FAS"}
INT_FIELDS = {"quantity", "capacity_ml", "cartons", "discount_requested_bps"}
STRING_FIELDS = {"sku", "requested_incoterm", "requested_incoterm_place", "requested_date_text",
                 "contact_preference", "callback_text", "destination_country"}


def _digits_contains(span: str, value: int) -> bool:
    return str(value) in digits_only(span)


def numeric_ok(field: str, value: Any, span: str) -> bool:
    if field == "quantity_candidates":
        return isinstance(value, list) and len(value) >= 2 and all(_digits_contains(span, int(v)) for v in value)
    if field in ("quantity", "cartons"):
        return isinstance(value, int) and _digits_contains(span, value)
    if field == "capacity_ml":
        if not isinstance(value, int):
            return False
        if _digits_contains(span, value):
            return True
        m = re.search(r"(\d+(?:\.\d+)?)\s*(l|liter|litre|liters|litres|升)\b", span, flags=re.I)
        if m:
            try:
                return int(round(float(m.group(1)) * 1000)) == value
            except ValueError:
                return False
        return False
    if field == "discount_requested_bps":
        if not isinstance(value, int):
            return False
        m = re.search(r"(\d+(?:\.\d+)?)", span)
        if not m:
            return False
        try:
            return int(round(float(m.group(1)) * 100)) == value
        except ValueError:
            return False
    return True


def coerce_value(field: str, value: Any, op: str) -> tuple[Any, str | None]:
    """Type coercion + range validation. Returns (coerced, error_code)."""
    if op == "retract":
        if field in ("quantity_candidates",):
            return [], None
        return None, None
    if field == "quantity_candidates":
        if not isinstance(value, list) or len(value) < 2:
            return None, "INVALID_VALUE"
        out = []
        for v in value:
            try:
                iv = int(str(v).replace(",", ""))
            except (TypeError, ValueError):
                return None, "INVALID_VALUE"
            if iv <= 0:
                return None, "INVALID_VALUE"
            out.append(iv)
        return out, None
    if field in INT_FIELDS:
        if isinstance(value, bool):
            return None, "INVALID_VALUE"
        if isinstance(value, str):
            s = value.replace(",", "").strip()
            if not s.isdigit():
                return None, "INVALID_VALUE"
            value = int(s)
        if isinstance(value, float):
            if not value.is_integer():
                return None, "INVALID_VALUE"
            value = int(value)
        if not isinstance(value, int) or value <= 0:
            return None, "INVALID_VALUE"
        if field == "discount_requested_bps" and value > 10000:
            return None, "INVALID_VALUE"
        return value, None
    if field == "packaging":
        if value not in PACKAGING_VALUES:
            return None, "INVALID_VALUE"
        return value, None
    if field == "color":
        if not isinstance(value, str) or value.lower() not in COLOR_VALUES:
            return None, "INVALID_VALUE"
        return value.lower(), None
    if field == "sku":
        if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{1,30}", value.strip().upper()):
            return None, "INVALID_VALUE"
        return value.strip().upper(), None
    if field == "destination_country":
        if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{2}", value.strip().upper()):
            return None, "INVALID_VALUE"
        return value.strip().upper(), None
    if field == "requested_incoterm":
        if not isinstance(value, str) or value.strip().upper() not in INCOTERMS:
            return None, "INVALID_VALUE"
        return value.strip().upper(), None
    if field == "requested_incoterm_place":
        if not isinstance(value, str) or len(value.strip()) > 60:
            return None, "INVALID_VALUE"
        return value.strip(), None
    if field in STRING_FIELDS:
        if not isinstance(value, str) or len(value) > 300:
            return None, "INVALID_VALUE"
        return value.strip(), None
    return None, "UNKNOWN_FIELD"


def validate_extraction(raw: Any, batch_messages: dict[str, dict]) -> dict:
    """Validate a raw extraction object.

    batch_messages: {"M2": {"id":..., "body":..., "direction":"inbound"}}
    Returns {"ok": bool, "model": TurnExtraction|None, "changes": [...], "signals": [...],
             "risks": [...], "rejected": [...], "intent": str, "language": str,
             "suggested_action": str, "clarification_fields": [...], "errors": [...]}
    """
    if isinstance(raw, TurnExtraction):
        model = raw
    else:
        try:
            model = TurnExtraction.model_validate(raw)
        except ValidationError as exc:
            errors = [{"loc": list(e.get("loc", [])), "type": e.get("type"), "msg": e.get("msg")} for e in exc.errors()]
            return {"ok": False, "model": None, "changes": [], "signals": [], "risks": [],
                    "rejected": [], "intent": "other", "language": "en", "suggested_action": "none",
                    "clarification_fields": [], "errors": errors, "schema_error": True}

    rejected: list[dict] = []
    valid_changes: list[dict] = []
    valid_signals: list[dict] = []
    risks: list[dict] = []

    def check_source(source: str) -> dict | None:
        msg = batch_messages.get(source)
        if msg is None:
            return None
        if msg.get("direction") != "inbound":
            return None
        return msg

    for idx, ch in enumerate(model.changes):
        field = ch.field
        if field not in ALLOWED_FIELDS:
            rejected.append({"index": idx, "field": field, "reason": "UNKNOWN_FIELD"})
            continue
        msg = check_source(ch.source)
        if msg is None:
            rejected.append({"index": idx, "field": field, "reason": "SOURCE_NOT_ALLOWED", "source": ch.source})
            continue
        span = ch.span or ""
        body = msg.get("body") or ""
        if not span or span not in body:
            rejected.append({"index": idx, "field": field, "reason": "SPAN_NOT_FOUND", "source": ch.source})
            continue
        value, err = coerce_value(field, ch.value, ch.op)
        if err:
            rejected.append({"index": idx, "field": field, "reason": err, "source": ch.source})
            continue
        if ch.op in ("set", "correct", "uncertain") and not numeric_ok(field, value, span):
            rejected.append({"index": idx, "field": field, "reason": "NUMERIC_MISMATCH", "source": ch.source})
            continue
        valid_changes.append({
            "field": field,
            "value": value,
            "op": ch.op,
            "source": ch.source,
            "span": span,
            "message_id": msg.get("id"),
            "raw": span,
        })

    for idx, sig in enumerate(model.signals):
        if sig.kind not in SIGNAL_KINDS:
            rejected.append({"index": idx, "kind": sig.kind, "field": f"signal:{sig.kind}", "reason": "UNKNOWN_SIGNAL"})
            continue
        msg = check_source(sig.source)
        if msg is None:
            rejected.append({"index": idx, "field": f"signal:{sig.kind}", "reason": "SOURCE_NOT_ALLOWED", "source": sig.source})
            continue
        span = sig.span or ""
        if not span or span not in (msg.get("body") or ""):
            rejected.append({"index": idx, "field": f"signal:{sig.kind}", "reason": "SPAN_NOT_FOUND", "source": sig.source})
            continue
        value = sig.value
        if sig.kind in ("formal_quote", "pi_order"):
            value = bool(value)
        valid_signals.append({
            "kind": sig.kind,
            "value": value,
            "source": sig.source,
            "span": span,
            "message_id": msg.get("id"),
        })

    for r in model.risks:
        risks.append({"kind": r.kind, "source": r.source, "span": r.span, "detail": r.detail})

    return {
        "ok": True,
        "model": model,
        "changes": valid_changes,
        "signals": valid_signals,
        "risks": risks,
        "rejected": rejected,
        "intent": model.intent,
        "language": model.language,
        "suggested_action": model.suggested_action if model.suggested_action in {
            "none", "prepare_quote", "ask_clarification", "answer_question", "escalate", "negotiate",
            "stop_contact", "after_sales", "other"} else "other",
        "clarification_fields": [f for f in model.clarification_fields if f in ALLOWED_FIELDS][:5],
        "errors": [],
    }
