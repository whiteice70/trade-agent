"""Model adapter result type + rules/replay/live clients."""
from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..utils import utcnow
from .rules import RulesExtractor


@dataclass
class ModelResult:
    raw: Any = None
    raw_text: str | None = None
    error: str | None = None
    retryable: bool = False
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_micros: int | None = 0
    cost_source: str = "no_external_call"
    model_name: str = "rules-v1"
    status: str = "OK"


class RulesModel:
    mode = "rules"
    name = "rules-v1"

    def __init__(self):
        self.extractor = RulesExtractor()

    def extract(self, context: dict, batch: list[dict], *, repair: bool = False) -> ModelResult:
        raw = self.extractor.extract_turn(context, batch)
        return ModelResult(raw=raw, calls=0, cost_micros=0, cost_source="no_external_call",
                           model_name=self.name, status="OK")


class ReplayMiss(Exception):
    pass


class ReplayModel:
    """Loads fixed responses by case key or body hash; missing fixture is an immediate error."""
    mode = "replay"
    name = "replay-v1"

    def __init__(self, fixture_path: str, base_dir=None):
        from pathlib import Path

        p = Path(fixture_path)
        if not p.is_absolute() and base_dir is not None:
            p = Path(base_dir) / p
        self.fixture_path = p
        self.responses: dict[str, Any] = {}
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            self.responses = data.get("responses", data)

    @staticmethod
    def body_hash(body: str) -> str:
        return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()[:16]

    def _lookup(self, context: dict, batch: list[dict]) -> Any:
        key = context.get("replay_key")
        if key and key in self.responses:
            return self.responses[key]
        if batch:
            bh = self.body_hash(batch[-1]["body"])
            if bh in self.responses:
                return self.responses[bh]
            # case_id + turn_index convention: "{case_id}#{n}"
            case_id = context.get("case_id")
            if case_id and batch:
                for k in (f"{case_id}#{len(batch)}", f"{case_id}#{context.get('turn_index', 1)}"):
                    if k in self.responses:
                        return self.responses[k]
        raise ReplayMiss(f"no replay fixture for key={key or self.body_hash(batch[-1]['body']) if batch else key}")

    def extract(self, context: dict, batch: list[dict], *, repair: bool = False) -> ModelResult:
        try:
            entry = self._lookup(context, batch)
        except ReplayMiss as exc:
            return ModelResult(error="REPLAY_MISS", raw_text=str(exc), calls=1, cost_source="simulated",
                               cost_micros=None, model_name=self.name, status="FAILED")
        # allow fixture list to simulate a sequence of calls (e.g. invalid first, valid repair)
        if isinstance(entry, list):
            idx = 1 if repair else 0
            entry = entry[min(idx, len(entry) - 1)]
        fault = entry.get("__fault__") if isinstance(entry, dict) else None
        text_for_tokens = json.dumps(entry, ensure_ascii=False)
        tokens_in = max(1, len(text_for_tokens) // 4)
        tokens_out = 64
        if fault == "invalid_json":
            raw_text = entry.get("__raw__", "{invalid json")
            return ModelResult(raw=None, raw_text=raw_text, error="INVALID_JSON", retryable=False, calls=1,
                               input_tokens=tokens_in, output_tokens=tokens_out, cost_micros=0,
                               cost_source="simulated", model_name=self.name, status="DEGRADED")
        if fault == "timeout":
            # first attempt times out; repaired/retried call may succeed if fixture provides one
            return ModelResult(raw=None, raw_text=None, error="TIMEOUT", retryable=False, calls=1,
                               input_tokens=tokens_in, output_tokens=0, cost_micros=None,
                               cost_source="simulated", model_name=self.name, status="DEGRADED")
        if isinstance(entry, dict) and "response" in entry:
            payload = entry["response"]
        else:
            payload = entry
        return ModelResult(raw=payload, raw_text=json.dumps(payload, ensure_ascii=False), calls=1,
                           input_tokens=tokens_in, output_tokens=tokens_out, cost_micros=0,
                           cost_source="simulated", model_name=self.name, status="OK")


class LiveModel:
    """OpenAI-compatible chat completions adapter (configurable base URL)."""

    mode = "live"

    def __init__(self, settings, budget=None):
        self.settings = settings
        self.name = settings.model_name or "unset"
        self.budget = budget
        self._pricing = self._load_pricing()

    def _load_pricing(self) -> dict:
        from pathlib import Path

        p = Path(self.settings.model_pricing_file)
        if not p.is_absolute():
            p = Path(self.settings.base_dir) / p
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("models", {})
        except Exception:
            return {}

    def price_for(self, model: str) -> dict | None:
        return self._pricing.get(model)

    def available(self) -> tuple[bool, str | None]:
        if not self.settings.external_calls_enabled:
            return False, "EXTERNAL_CALLS_DISABLED"
        if not self.settings.model_base_url or not self.name:
            return False, "MODEL_NOT_CONFIGURED"
        if self.settings.max_external_cost_usd_per_day <= 0:
            return False, "BUDGET_ZERO"
        if self.price_for(self.name) is None:
            return False, "PRICE_UNKNOWN"
        return True, None

    def extract(self, context: dict, batch: list[dict], *, repair: bool = False,
                messages: list[dict] | None = None, tenant_id: str | None = None, run_id: str | None = None) -> ModelResult:
        from .prompts import build_extract_messages

        ok, reason = self.available()
        if not ok:
            return ModelResult(error=reason, retryable=False, calls=0, cost_micros=None, cost_source="unknown",
                               model_name=self.name, status="DEGRADED")
        price = self.price_for(self.name)
        max_in_tokens = 6000
        max_out_tokens = 1500
        reserve_micros = int((max_in_tokens / 1000.0) * price["input_per_1k_usd"] * 1_000_000 +
                             (max_out_tokens / 1000.0) * price["output_per_1k_usd"] * 1_000_000)
        reservation_id = None
        if self.budget is not None:
            try:
                reservation_id = self.budget.reserve(tenant_id or "system", run_id, reserve_micros)
            except Exception as exc:
                return ModelResult(error=getattr(exc, "reason", "BUDGET_EXCEEDED"), retryable=False, calls=0,
                                   cost_micros=None, cost_source="unknown", model_name=self.name, status="DEGRADED")

        msgs = messages or build_extract_messages(context, batch)
        url = self.settings.model_base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.settings.model_api_key}", "Content-Type": "application/json"}
        body = {
            "model": self.name,
            "messages": msgs,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "max_tokens": max_out_tokens,
        }
        timeout = max(1, int(self.settings.model_timeout_seconds))
        attempts = 0
        last_error = "MODEL_ERROR"
        started = time.monotonic()
        try:
            while attempts < 2 and (time.monotonic() - started) < timeout:
                attempts += 1
                try:
                    # trust_env=False: the model endpoint is an explicitly configured base URL; a host-level
                    # HTTP(S)_PROXY must not reroute local protocol stubs through an unrelated proxy
                    with httpx.Client(timeout=timeout, trust_env=False) as client:
                        resp = client.post(url, json=body, headers=headers)
                    if resp.status_code in (401, 403):
                        last_error = "AUTH_FAILED"
                        break
                    if resp.status_code == 429 or resp.status_code >= 500:
                        last_error = "RATE_LIMITED" if resp.status_code == 429 else "HTTP_5XX"
                        if attempts < 2:
                            time.sleep(min(0.2 * attempts + random.uniform(0, 0.05), 0.5))
                            continue
                        break
                    if resp.status_code >= 400:
                        last_error = "HTTP_4XX"
                        break
                    data = resp.json()
                    content = data["choices"][0]["message"]["content"]
                    usage = data.get("usage") or {}
                    in_tok = int(usage.get("prompt_tokens", 0))
                    out_tok = int(usage.get("completion_tokens", 0))
                    cost_micros = int(round((in_tok / 1000.0) * price["input_per_1k_usd"] * 1_000_000 +
                                            (out_tok / 1000.0) * price["output_per_1k_usd"] * 1_000_000))
                    if reservation_id and self.budget is not None:
                        self.budget.settle(reservation_id, cost_micros)
                    try:
                        parsed = json.loads(content)
                    except Exception:
                        return ModelResult(raw=None, raw_text=content, error="INVALID_JSON", calls=attempts,
                                           input_tokens=in_tok, output_tokens=out_tok, cost_micros=cost_micros,
                                           cost_source="estimated", model_name=self.name, status="DEGRADED")
                    return ModelResult(raw=parsed, raw_text=content, calls=attempts, input_tokens=in_tok,
                                       output_tokens=out_tok, cost_micros=cost_micros, cost_source="estimated",
                                       model_name=self.name, status="OK")
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = "TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "CONNECTION_ERROR"
                    if time.monotonic() - started >= timeout:
                        break
            if reservation_id and self.budget is not None:
                # timeout may have been billed; keep cost unknown rather than zero
                self.budget.settle(reservation_id, None)
            return ModelResult(error=last_error, raw_text=None, retryable=last_error in ("TIMEOUT", "RESET"),
                               calls=attempts, cost_micros=None, cost_source="unknown", model_name=self.name,
                               status="DEGRADED")
        except Exception as exc:  # pragma: no cover - defensive
            if reservation_id and self.budget is not None:
                self.budget.release(reservation_id)
            return ModelResult(error="MODEL_ERROR", raw_text=str(exc)[:200], calls=attempts, cost_micros=None,
                               cost_source="unknown", model_name=self.name, status="FAILED")
