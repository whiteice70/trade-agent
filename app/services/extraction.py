"""Model orchestration: call adapter, validate, bounded repair, fallback to rules, record run/usage."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from ..agent.model_client import RulesModel
from ..agent.prompts import build_repair_messages
from ..agent.schema import PROMPT_VERSION
from ..agent.validator import validate_extraction
from ..models import Run, Usage
from ..utils import new_id


@dataclass
class ExtractionOutcome:
    validated: dict
    requested_mode: str
    used_mode: str
    model_name: str
    prompt_version: str = PROMPT_VERSION
    degraded: bool = False
    reason_codes: list[str] = field(default_factory=list)
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_micros: int | None = 0
    cost_source: str = "no_external_call"
    duration_ms: int = 0
    errors: list[str] = field(default_factory=list)
    run_id: str | None = None


def _add_usage(acc: dict, res) -> None:
    acc["calls"] += max(1, int(res.calls or 0)) if res is not None else 0
    acc["input_tokens"] += int(res.input_tokens or 0)
    acc["output_tokens"] += int(res.output_tokens or 0)
    if res.cost_source == "unknown" or res.cost_micros is None:
        acc["cost_micros"] = None
        acc["cost_source"] = "unknown"
    else:
        if acc["cost_micros"] is not None:
            acc["cost_micros"] += int(res.cost_micros or 0)
        if res.cost_source in ("estimated", "billed"):
            acc["cost_source"] = res.cost_source
        elif acc["cost_source"] != "unknown":
            acc["cost_source"] = res.cost_source or acc["cost_source"]


def run_extraction(ctx, *, tenant_id: str, conversation_id: str, job_id: str | None, trace_id: str | None,
                   context: dict, batch: list[dict], run_id: str | None = None) -> ExtractionOutcome:
    started = time.monotonic()
    batch_map = {b["ref"]: {"id": b["id"], "body": b["body"], "direction": "inbound"} for b in batch}
    max_calls = max(1, int(ctx.settings.max_model_calls_per_turn))
    max_seconds = 45.0
    rule_model = RulesModel()
    primary = ctx.model
    requested_mode = primary.mode
    acc = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_micros": 0 if primary.mode != "live" else 0,
           "cost_source": "simulated" if primary.mode == "replay" else ("no_external_call" if primary.mode == "rules" else "estimated")}
    reasons: list[str] = []
    errors: list[str] = []
    degraded = False
    used_mode = requested_mode
    model_name = primary.name

    def fallback(reason: str):
        nonlocal degraded, used_mode, model_name
        degraded = True
        reasons.append(reason)
        used_mode = "rules"
        model_name = rule_model.name
        res = rule_model.extract(context, batch)
        v = validate_extraction(res.raw, batch_map)
        return v

    # live adapter availability gate
    if primary.mode == "live":
        ok, why = primary.available()
        if not ok:
            validated = fallback(f"MODEL_UNAVAILABLE:{why}")
            out = _finish(ctx, tenant_id, conversation_id, job_id, trace_id, run_id, validated, requested_mode,
                          used_mode, model_name, degraded, reasons, acc, errors, started, status="DEGRADED")
            return out

    validated = None
    repair_used = False
    last_raw_text = ""
    while True:
        if time.monotonic() - started > max_seconds:
            validated = fallback("TIME_BUDGET_EXCEEDED")
            break
        if acc["calls"] == 0 and not repair_used:
            res = primary.extract(context, batch, tenant_id=tenant_id, run_id=run_id) if primary.mode == "live" \
                else primary.extract(context, batch)
        else:
            # repair attempt
            if primary.mode == "live":
                base_msgs = build_repair_messages([], "")
                # rebuild proper messages in adapter via prompts
                from ..agent.prompts import build_extract_messages
                orig = build_extract_messages(context, batch)
                msgs = build_repair_messages(orig, last_raw_text or "")
                res = primary.extract(context, batch, repair=True, messages=msgs, tenant_id=tenant_id, run_id=run_id)
            else:
                res = primary.extract(context, batch, repair=True)
        _add_usage(acc, res)
        if res.error:
            errors.append(res.error)
            reason_map = {
                "INVALID_JSON": "MODEL_INVALID_JSON",
                "TIMEOUT": "MODEL_TIMEOUT",
                "REPLAY_MISS": "REPLAY_MISS",
                "AUTH_FAILED": "MODEL_AUTH_FAILED",
                "RATE_LIMITED": "MODEL_RATE_LIMITED",
                "HTTP_5XX": "MODEL_HTTP_5XX",
                "CONNECTION_ERROR": "MODEL_CONNECTION_ERROR",
            }
            reason = reason_map.get(res.error, f"MODEL_{res.error}")
            if res.error in ("INVALID_JSON", "SCHEMA_INVALID") and not repair_used and acc["calls"] < max_calls \
                    and (time.monotonic() - started) < max_seconds:
                repair_used = True
                last_raw_text = res.raw_text
                continue
            validated = fallback(f"{reason}_FALLBACK")
            break
        v = validate_extraction(res.raw, batch_map)
        if not v.get("ok"):
            errors.append("SCHEMA_INVALID")
            if not repair_used and acc["calls"] < max_calls and (time.monotonic() - started) < max_seconds:
                repair_used = True
                last_raw_text = res.raw_text
                continue
            validated = fallback("MODEL_SCHEMA_INVALID_FALLBACK")
            break
        validated = v
        if v.get("rejected"):
            degraded = True
            reasons.append("SOME_CHANGES_REJECTED")
        break

    status = "OK"
    if degraded:
        status = "DEGRADED"
    out = _finish(ctx, tenant_id, conversation_id, job_id, trace_id, run_id, validated, requested_mode, used_mode,
                  model_name, degraded, reasons, acc, errors, started, status=status)
    return out


def _finish(ctx, tenant_id, conversation_id, job_id, trace_id, run_id, validated, requested_mode, used_mode,
            model_name, degraded, reasons, acc, errors, started, status: str) -> ExtractionOutcome:
    duration_ms = int((time.monotonic() - started) * 1000)
    rid = run_id or new_id("run_")
    # tests may pass run_id created by caller; persist run + usage via short session
    try:
        with ctx.db.tx() as s:
            cost = acc["cost_micros"]
            if acc["calls"] == 0:
                cost = 0
                acc["cost_source"] = "no_external_call"
            s.add(Run(
                id=rid, tenant_id=tenant_id, conversation_id=conversation_id, job_id=job_id, trace_id=trace_id,
                model_mode=requested_mode, model_name=model_name, prompt_version=PROMPT_VERSION, status=status,
                calls=acc["calls"], tool_calls=0, input_tokens=acc["input_tokens"], output_tokens=acc["output_tokens"],
                cost_micros=cost, cost_source=acc["cost_source"], duration_ms=duration_ms,
                error=";".join(errors) if errors else None,
            ))
            if acc["calls"] > 0:
                s.add(Usage(tenant_id=tenant_id, run_id=rid, model=model_name, input_tokens=acc["input_tokens"],
                            output_tokens=acc["output_tokens"], cost_micros=cost, cost_source=acc["cost_source"]))
    except Exception:
        pass
    return ExtractionOutcome(
        validated=validated, requested_mode=requested_mode, used_mode=used_mode, model_name=model_name,
        degraded=degraded, reason_codes=reasons, calls=acc["calls"], input_tokens=acc["input_tokens"],
        output_tokens=acc["output_tokens"], cost_micros=acc["cost_micros"], cost_source=acc["cost_source"],
        duration_ms=duration_ms, errors=errors, run_id=rid,
    )
