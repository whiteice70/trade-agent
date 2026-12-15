"""Model output data contract (Pydantic v2, extra fields forbidden)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

INTENTS = Literal["inquiry", "request_quote", "product_question", "negotiate", "order", "after_sales", "stop", "other"]
OPS = Literal["set", "correct", "retract", "uncertain"]
SIGNAL_KINDS = {"formal_quote", "pi_order", "callback_requested", "customer_claims_approval", "multi_sku"}
RISK_KINDS = {"country_ambiguous", "price_claim", "other"}
SUGGESTED_ACTIONS = {
    "none", "prepare_quote", "ask_clarification", "answer_question", "escalate", "negotiate",
    "stop_contact", "after_sales", "other",
}
PROMPT_VERSION = "extract-v1"


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str
    value: Any = None
    source: str
    span: str
    op: OPS = "set"


class SignalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    source: str
    span: str
    value: Any = True


class RiskItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    source: str | None = None
    span: str | None = None
    detail: str | None = None


class TurnExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    language: str = "en"
    intent: INTENTS = "other"
    changes: list[Change] = Field(default_factory=list)
    signals: list[SignalItem] = Field(default_factory=list)
    risks: list[RiskItem] = Field(default_factory=list)
    suggested_action: str = "none"
    clarification_fields: list[str] = Field(default_factory=list)
