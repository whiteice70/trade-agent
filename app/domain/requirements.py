"""Requirement fields: normalization, merging, conflicts, explainable scoring, manual locks."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from ..utils import jhash, new_id

REQUIRED_FIELDS = ["sku", "capacity_ml", "color", "quantity", "packaging", "destination_country"]

FIELD_LABELS = {
    "sku": {"en": "product model", "zh": "产品型号"},
    "capacity_ml": {"en": "capacity", "zh": "容量"},
    "color": {"en": "color", "zh": "颜色"},
    "quantity": {"en": "quantity", "zh": "数量"},
    "packaging": {"en": "packaging", "zh": "包装方式"},
    "destination_country": {"en": "destination country", "zh": "目的国"},
}

ALLOWED_FIELDS = {
    "sku",
    "capacity_ml",
    "color",
    "quantity",
    "quantity_candidates",
    "cartons",
    "packaging",
    "destination_country",
    "requested_incoterm",
    "requested_incoterm_place",
    "requested_date_text",
    "discount_requested_bps",
    "contact_preference",
    "callback_text",
}

STICKY_SIGNALS = {"formal_quote", "pi_order", "customer_claims_approval"}

# signals that can be explicitly withdrawn when the customer negates intent
CLEARABLE_SIGNALS = {"formal_quote", "pi_order"}

CONFLICT_TYPES_BY_FIELD = {
    "quantity": ["quantity_ambiguous", "quantity_uncertain"],
    "destination_country": ["country_ambiguous"],
}

ALL_CONFLICT_TYPES = {
    "quantity_ambiguous",
    "quantity_uncertain",
    "country_ambiguous",
    "manual_lock",
    "late_message",
}


def iso_or_none(value):
    return value or None


def empty_fields() -> dict:
    return {
        "sku": None,
        "capacity_ml": None,
        "color": None,
        "quantity": None,
        "quantity_candidates": [],
        "cartons": None,
        "packaging": None,
        "destination_country": None,
        "requested_incoterm": None,
        "requested_incoterm_place": None,
        "requested_date_text": None,
        "discount_requested_bps": None,
        "contact_preference": None,
        "callback_text": None,
    }


def normalize_fields(raw: dict | None) -> dict:
    f = empty_fields()
    if raw:
        for k, v in raw.items():
            if k in f:
                f[k] = v
    if f.get("quantity_candidates") is None:
        f["quantity_candidates"] = []
    return f


def compute_missing(fields: dict) -> list[str]:
    f = normalize_fields(fields)
    missing = []
    for k in REQUIRED_FIELDS:
        v = f.get(k)
        if k == "quantity":
            if v is None:
                missing.append(k)
        elif v in (None, "", []):
            missing.append(k)
    return missing


def clarification_fields(fields: dict, conflicts: list[dict], limit: int = 2) -> list[str]:
    """At most two key questions, conflicts first."""
    f = normalize_fields(fields)
    out: list[str] = []
    types = {c.get("type") for c in conflicts}
    if "quantity_ambiguous" in types or "quantity_uncertain" in types:
        out.append("quantity")
    if "country_ambiguous" in types and "destination_country" not in out:
        out.append("destination_country")
    for k in ["sku", "capacity_ml", "packaging", "destination_country", "color", "quantity"]:
        if len(out) >= limit:
            break
        if k not in out and f.get(k) in (None, "", []):
            out.append(k)
    return out[:limit]


def fingerprint_of(fields: dict, signals: dict, conflicts: list[dict]) -> str:
    f = normalize_fields(fields)
    c_norm = sorted(
        [{"type": c.get("type"), "field": c.get("field"), "values": c.get("values") or c.get("incoming")} for c in conflicts],
        key=lambda x: (str(x["type"]), str(x["field"]), str(x["values"])),
    )
    sig = {k: (v.get("value") if isinstance(v, dict) else v) for k, v in (signals or {}).items()}
    return jhash({"fields": f, "signals": sig, "conflicts": c_norm})


def compute_score(fields: dict, signals: dict, conflicts: list[dict] = None, moq: int = 100) -> dict:
    """Recompute (never accumulate) the explainable demo score."""
    f = normalize_fields(fields)
    conflicts = conflicts or []
    types = {c.get("type") for c in conflicts}
    signals = signals or {}

    def sig_on(name: str) -> bool:
        v = signals.get(name)
        return bool(v.get("value", True)) if isinstance(v, dict) else bool(v)

    items = []

    product_spec = f.get("sku") is not None and f.get("capacity_ml") is not None and f.get("color") is not None
    items.append({"key": "product_spec", "label": "产品与规格唯一确定", "points": 15, "hit": product_spec})

    qty_ok = (
        f.get("quantity") is not None
        and int(f["quantity"]) >= moq
        and "quantity_ambiguous" not in types
        and "quantity_uncertain" not in types
    )
    items.append({"key": "quantity_confirmed", "label": "已确认数量达到 MOQ", "points": 20, "hit": qty_ok})

    pk_dest = f.get("packaging") in ("standard_box", "custom") and f.get("destination_country") is not None
    items.append({"key": "packaging_destination", "label": "包装与目的国均明确", "points": 15, "hit": pk_dest})

    items.append({"key": "formal_quote", "label": "当前采购周期明确要求正式报价", "points": 25, "hit": sig_on("formal_quote")})

    asks = f.get("discount_requested_bps") is not None or bool(f.get("requested_date_text"))
    items.append({"key": "asks_discount_or_date", "label": "询问折扣或明确交期", "points": 10, "hit": asks})

    items.append({"key": "pi_or_ready", "label": "明确索取形式发票或准备下单", "points": 15, "hit": sig_on("pi_order")})

    total = sum(i["points"] for i in items if i["hit"])
    band = "high" if total >= 70 else ("medium" if total >= 40 else "low")
    return {"total": total, "band": band, "items": items}


@dataclass
class MergeResult:
    fields: dict
    signals: dict
    conflicts: list[dict]
    evidence_events: list[dict] = field(default_factory=list)
    changed_fields: list[str] = field(default_factory=list)
    changed: bool = False
    lock_conflicts: list[dict] = field(default_factory=list)
    late_conflicts: list[dict] = field(default_factory=list)


def _clear_field_conflicts(conflicts: list[dict], field_name: str) -> list[dict]:
    soft = set(CONFLICT_TYPES_BY_FIELD.get(field_name, [])) | {"field_uncertain"}
    return [c for c in conflicts if not (c.get("field") == field_name and c.get("type") in soft)]


def _apply_one(
    fields: dict,
    conflicts: list[dict],
    active_evidence: dict,
    events: list[dict],
    changed: set,
    lock_conflicts: list[dict],
    late_conflicts: list[dict] | None = None,
    *,
    field_name: str,
    value: Any,
    op: str,
    message_id: str | None,
    span: str | None,
    raw_value: str | None,
    confidence: str = "explicit",
    now_iso: str = "",
    incoming_occurred: str | None = None,
) -> None:
    active = active_evidence.get(field_name) or {}
    locked = bool(active.get("locked"))
    prev_value = fields.get(field_name)
    ev_id = new_id("ev_")
    base = {
        "id": ev_id,
        "field": field_name,
        "raw_value": raw_value if raw_value is not None else (str(value) if value is not None else None),
        "message_id": message_id,
        "span": span,
        "confidence": confidence,
        "created_at": now_iso,
    }

    if op == "uncertain":
        conflict = {
            "type": "quantity_uncertain" if field_name == "quantity" else "field_uncertain",
            "field": field_name,
            "value": value,
            "values": [value] if value is not None else [],
            "message_id": message_id,
            "span": span,
            "reason": "客户表达不确定，需确认",
        }
        conflicts[:] = [c for c in conflicts if not (c.get("field") == field_name and c.get("type") == conflict["type"])]
        conflicts.append(conflict)
        if field_name in ("quantity",):
            # keep previous confirmed value if any; mark evidence as uncertain
            events.append({**base, "normalized_value": value, "status": "uncertain", "op": "uncertain",
                           "supersedes_id": active.get("id") if active else None, "locked": False, "locked_by": None})
        else:
            events.append({**base, "normalized_value": value, "status": "uncertain", "op": "uncertain",
                           "supersedes_id": active.get("id") if active else None, "locked": False, "locked_by": None})
            if prev_value != value:
                fields[field_name] = value
                changed.add(field_name)
        return

    if op == "retract":
        if locked:
            lc = {"type": "manual_lock", "field": field_name, "existing": prev_value, "incoming": None,
                  "message_id": message_id, "span": span, "op": "retract"}
            conflicts.append(lc)
            lock_conflicts.append(lc)
            return
        if prev_value is None:
            return
        events.append({**base, "normalized_value": None, "status": "retracted", "op": "retract",
                       "supersedes_id": active.get("id") if active else None, "locked": False, "locked_by": None})
        fields[field_name] = None
        if field_name == "quantity":
            fields["quantity_candidates"] = []
        conflicts[:] = _clear_field_conflicts(conflicts, field_name)
        changed.add(field_name)
        return

    # set / correct
    if field_name == "quantity_candidates":
        values = list(value or [])
        if locked:
            lc = {"type": "manual_lock", "field": "quantity", "existing": prev_value, "incoming": values,
                  "message_id": message_id, "span": span, "op": op}
            conflicts.append(lc)
            lock_conflicts.append(lc)
            return
        if sorted(values) == sorted(fields.get("quantity_candidates") or []) and prev_value is None:
            return
        events.append({**base, "normalized_value": values, "status": "uncertain", "op": op,
                       "supersedes_id": active.get("id"), "locked": False, "locked_by": None})
        fields["quantity_candidates"] = values
        if fields.get("quantity") not in (None,):
            fields["quantity"] = None
            changed.add("quantity")
        conflicts[:] = _clear_field_conflicts(conflicts, "quantity")
        if len(values) > 1:
            conflicts.append({"type": "quantity_ambiguous", "field": "quantity", "values": values,
                              "message_id": message_id, "span": span, "reason": "客户给出多个候选数量"})
        changed.add("quantity_candidates")
        return

    if locked:
        if prev_value == value:
            return
        lc = {"type": "manual_lock", "field": field_name, "existing": prev_value, "incoming": value,
              "message_id": message_id, "span": span, "op": op}
        conflicts.append(lc)
        lock_conflicts.append(lc)
        return

    # late-arriving message carrying an older event must not overwrite a newer confirmed value
    active_occurred = active.get("occurred_at")
    if (
        prev_value is not None and prev_value != value and active_occurred and incoming_occurred
        and incoming_occurred < active_occurred
    ):
        lc = {"type": "late_message", "field": field_name, "existing": prev_value, "incoming": value,
              "message_id": message_id, "span": span, "op": op}
        conflicts[:] = [c for c in conflicts if not (c.get("field") == field_name and c.get("type") == "late_message")]
        conflicts.append(lc)
        if late_conflicts is not None:
            late_conflicts.append(lc)
        return

    if prev_value == value and not any(c.get("type") in CONFLICT_TYPES_BY_FIELD.get(field_name, []) for c in conflicts):
        return

    events.append({**base, "normalized_value": value, "status": "confirmed", "op": op,
                   "supersedes_id": active.get("id"), "locked": False, "locked_by": None})
    fields[field_name] = value
    conflicts[:] = _clear_field_conflicts(conflicts, field_name)
    if field_name == "quantity":
        fields["quantity_candidates"] = []
    if field_name in ("quantity", "cartons") and fields.get("quantity_candidates"):
        fields["quantity_candidates"] = []
    changed.add(field_name)


def apply_changes(
    prev_fields: dict | None,
    prev_signals: dict | None,
    prev_conflicts: list[dict] | None,
    active_evidence: dict,
    changes: list[dict],
    signal_changes: list[dict],
    message_map: dict[str, dict],
    now_iso: str = "",
) -> MergeResult:
    """Apply validated incremental changes on top of the current requirement state."""
    fields = normalize_fields(copy.deepcopy(prev_fields) if prev_fields else None)
    signals = copy.deepcopy(prev_signals) if prev_signals else {}
    conflicts = copy.deepcopy(prev_conflicts) if prev_conflicts else []
    events: list[dict] = []
    changed: set[str] = set()
    lock_conflicts: list[dict] = []
    active = {k: dict(v) for k, v in (active_evidence or {}).items()}
    late_conflicts: list[dict] = []

    for ch in changes:
        fname = ch["field"]
        msg = message_map.get(ch["source"]) or {}
        _apply_one(
            fields, conflicts, active, events, changed, lock_conflicts, late_conflicts,
            field_name=fname, value=ch.get("value"), op=ch.get("op", "set"),
            message_id=msg.get("id"), span=ch.get("span"), raw_value=ch.get("raw"),
            now_iso=now_iso, incoming_occurred=msg.get("occurred_at"),
        )
        # mark this field's latest event as active for subsequent changes in the same batch
        for ev in reversed(events):
            if ev["field"] == fname:
                if ev["status"] in ("confirmed",):
                    active[fname] = {"id": ev["id"], "locked": False, "locked_by": None,
                                     "occurred_at": msg.get("occurred_at") or iso_or_none(now_iso)}
                break

    # carton -> pcs conversion only when standard_box packaging is confirmed (20 pcs / carton)
    if (
        fields.get("cartons")
        and fields.get("packaging") == "standard_box"
        and fields.get("quantity") is None
        and "manual_lock" not in {c.get("type") for c in conflicts if c.get("field") == "quantity"}
    ):
        qty = int(fields["cartons"]) * 20
        last_carton_ev = next((e for e in reversed(events) if e["field"] == "cartons"), None)
        _apply_one(
            fields, conflicts, active, events, changed, lock_conflicts, late_conflicts,
            field_name="quantity", value=qty, op="set",
            message_id=last_carton_ev["message_id"] if last_carton_ev else None,
            span=last_carton_ev["span"] if last_carton_ev else None,
            raw_value=f"{fields['cartons']} cartons",
            confidence="inferred", now_iso=now_iso,
        )

    for sig in signal_changes or []:
        kind = sig["kind"]
        msg = message_map.get(sig["source"]) or {}
        if kind not in STICKY_SIGNALS and kind not in CLEARABLE_SIGNALS:
            continue
        value = sig.get("value", True)
        if kind in {"formal_quote", "pi_order"} and value is False:
            if signals.get(kind, {}).get("value") is False and kind in signals:
                continue
            signals[kind] = {"value": False, "message_id": msg.get("id"), "span": sig.get("span"), "updated_at": now_iso}
            events.append({"id": new_id("sig_"), "field": f"signal:{kind}", "raw_value": sig.get("span"),
                           "normalized_value": False, "message_id": msg.get("id"), "span": sig.get("span"),
                           "status": "retracted", "op": "retract", "supersedes_id": None, "locked": False,
                           "locked_by": None, "confidence": "explicit", "created_at": now_iso})
            changed.add(f"signal:{kind}")
            continue
        if signals.get(kind, {}).get("value") == value and kind in signals:
            continue
        signals[kind] = {"value": value, "message_id": msg.get("id"), "span": sig.get("span"), "updated_at": now_iso}
        events.append({"id": new_id("sig_"), "field": f"signal:{kind}", "raw_value": sig.get("span"),
                       "normalized_value": value, "message_id": msg.get("id"), "span": sig.get("span"),
                       "status": "confirmed", "op": "set", "supersedes_id": None, "locked": False, "locked_by": None,
                       "confidence": "explicit", "created_at": now_iso})
        changed.add(f"signal:{kind}")

    return MergeResult(
        fields=fields,
        signals=signals,
        conflicts=conflicts,
        evidence_events=events,
        changed_fields=sorted(changed),
        changed=bool(events),
        lock_conflicts=lock_conflicts,
        late_conflicts=late_conflicts,
    )


def apply_manual_correction(
    prev_fields: dict | None,
    prev_conflicts: list[dict] | None,
    active_evidence: dict,
    field_name: str,
    value: Any,
    reason: str,
    actor_id: str,
    now_iso: str = "",
) -> tuple[dict, list[dict], dict | None]:
    """Human correction: creates a locked confirmed evidence row and clears lock conflicts."""
    if field_name not in ALLOWED_FIELDS:
        raise ValueError(f"cannot correct field {field_name}")
    fields = normalize_fields(copy.deepcopy(prev_fields) if prev_fields else None)
    conflicts = copy.deepcopy(prev_conflicts) if prev_conflicts else []
    prev_value = fields.get(field_name)
    active = active_evidence.get(field_name) or {}

    def as_int(v):
        if v in (None, ""):
            return None
        if isinstance(v, bool):
            raise ValueError("invalid value")
        if isinstance(v, int):
            return v
        s = str(v).replace(",", "").strip()
        if not s.isdigit():
            raise ValueError("expected a positive integer")
        return int(s)

    if field_name in ("quantity", "capacity_ml", "cartons", "discount_requested_bps"):
        value = as_int(value)
        if value is not None and value <= 0:
            raise ValueError("expected a positive integer")
    elif field_name == "quantity_candidates":
        value = [as_int(x) for x in (value or [])]
    elif field_name == "packaging" and value not in (None, "standard_box", "custom"):
        raise ValueError("invalid packaging")
    elif field_name == "color" and value not in (None, "black", "white"):
        raise ValueError("invalid color")
    if prev_value == value and active.get("locked") and active.get("locked_by") == actor_id:
        return fields, conflicts, None
    fields[field_name] = value
    if field_name == "quantity" and value is not None:
        fields["quantity_candidates"] = []
    if field_name in ("quantity", "cartons") and value is None:
        pass
    conflicts = [c for c in conflicts if not (c.get("field") == field_name and c.get("type") == "manual_lock")]
    if field_name == "quantity":
        conflicts = [c for c in conflicts if c.get("type") not in ("quantity_uncertain", "quantity_ambiguous")]
        if value is not None:
            fields["quantity_candidates"] = []
    if field_name == "destination_country":
        conflicts = [c for c in conflicts if c.get("type") != "country_ambiguous"]
    ev = {
        "id": new_id("ev_"),
        "field": field_name,
        "raw_value": str(value),
        "normalized_value": value,
        "message_id": None,
        "span": None,
        "status": "confirmed",
        "op": "manual",
        "supersedes_id": active.get("id"),
        "locked": True,
        "locked_by": actor_id,
        "confidence": "manual",
        "reason": reason,
        "created_at": now_iso,
    }
    return fields, conflicts, ev
