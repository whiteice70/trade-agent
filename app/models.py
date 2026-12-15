"""SQLAlchemy ORM models. All business records carry tenant_id; times are naive UTC."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import declarative_base

from .utils import new_id, utcnow

Base = declarative_base()


def _id() -> str:
    return new_id()


class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(String(40), primary_key=True, default=_id)
    name = Column(String(200), nullable=False)
    slug = Column(String(80), nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class User(Base):
    __tablename__ = "users"
    id = Column(String(40), primary_key=True, default=_id)
    alias = Column(String(80), nullable=False, unique=True)
    email = Column(String(200), nullable=False)
    name = Column(String(200), nullable=False)
    is_demo = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", name="uq_membership_tenant_user"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    user_id = Column(String(40), ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String(40), nullable=False)  # salesperson | manager | knowledge_editor | tenant_admin
    team = Column(String(80), nullable=True)
    enabled = Column(Boolean, default=True, nullable=False)
    can_confirm_stock = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    token = Column(String(128), primary_key=True)
    user_id = Column(String(40), ForeignKey("users.id"), nullable=False)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False)
    csrf_token = Column(String(128), nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    expires_at = Column(DateTime, nullable=False)


class ChannelAccount(Base):
    __tablename__ = "channel_accounts"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    account_key = Column(String(80), nullable=False, unique=True)
    channel = Column(String(40), default="simulated_mail", nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel", "external_contact_id", name="uq_contact_ext"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    channel = Column(String(40), default="simulated_mail", nullable=False)
    external_contact_id = Column(String(120), nullable=False)
    name = Column(String(160), nullable=True)
    email = Column(String(200), nullable=True)
    language = Column(String(10), default="en", nullable=False)
    timezone = Column(String(64), nullable=True)  # confirmed IANA timezone, never inferred
    country = Column(String(8), nullable=True)
    do_not_contact = Column(Boolean, default=False, nullable=False)
    do_not_contact_at = Column(DateTime, nullable=True)
    do_not_contact_source = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conv_tenant_owner_inbound", "tenant_id", "owner_id", "last_inbound_at"),
        UniqueConstraint("tenant_id", "channel_account", "external_thread_id", name="uq_conv_thread"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    contact_id = Column(String(40), ForeignKey("contacts.id"), nullable=False, index=True)
    channel_account = Column(String(80), nullable=False)
    external_thread_id = Column(String(120), nullable=False)
    owner_id = Column(String(40), ForeignKey("users.id"), nullable=True, index=True)
    stage = Column(String(30), default="NEW", nullable=False)
    control_mode = Column(String(30), default="AUTO", nullable=False)
    version = Column(Integer, default=1, nullable=False)
    last_inbound_seq = Column(Integer, default=0, nullable=False)
    last_inbound_at = Column(DateTime, nullable=True)
    next_action = Column(String(60), default="classify_inquiry", nullable=False)
    active_quote_id = Column(String(40), nullable=True)
    priority_score = Column(Integer, default=0, nullable=False)
    priority_band = Column(String(10), default="low", nullable=False)
    current_revision_id = Column(String(40), nullable=True)
    applied_through_seq = Column(Integer, default=0, nullable=False)
    last_activity_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel_account", "provider_message_id", name="uq_msg_provider"),
        Index("ix_msg_conv_seq", "conversation_id", "seq"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    channel_account = Column(String(80), nullable=False)
    provider_message_id = Column(String(160), nullable=False)
    direction = Column(String(20), nullable=False)  # inbound | outbound | internal_note
    body = Column(Text, nullable=False)
    body_hash = Column(String(64), nullable=False)
    language = Column(String(10), default="en", nullable=False)
    received_at = Column(DateTime, default=utcnow, nullable=False)
    occurred_at = Column(DateTime, nullable=False)
    seq = Column(Integer, nullable=False)  # inbound sequence number (M{n}); non-inbound reuse last inbound seq
    order_no = Column(Integer, default=0, nullable=False)  # global monotonic display order within conversation
    delivery_status = Column(String(30), nullable=True)  # delivered | unknown | failed
    summary = Column(Text, nullable=True)
    sender_user_id = Column(String(40), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Requirement(Base):
    __tablename__ = "requirements"
    __table_args__ = (UniqueConstraint("conversation_id", "revision", name="uq_req_conv_rev"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    fields = Column(JSON, nullable=False, default=dict)
    signals = Column(JSON, nullable=False, default=dict)
    fingerprint = Column(String(64), nullable=False)
    missing = Column(JSON, nullable=False, default=list)
    conflicts = Column(JSON, nullable=False, default=list)
    intent = Column(String(40), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class FieldEvidence(Base):
    __tablename__ = "field_evidence"
    __table_args__ = (Index("ix_ev_conv_field", "conversation_id", "field"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    field = Column(String(60), nullable=False)
    raw_value = Column(Text, nullable=True)
    normalized_value = Column(JSON, nullable=True)
    message_id = Column(String(40), nullable=True)
    span = Column(Text, nullable=True)
    status = Column(String(20), default="confirmed", nullable=False)  # confirmed|superseded|uncertain|retracted|locked
    op = Column(String(20), default="set", nullable=False)
    supersedes_id = Column(String(40), nullable=True)
    locked = Column(Boolean, default=False, nullable=False)
    locked_by = Column(String(40), nullable=True)
    confidence = Column(String(20), default="explicit", nullable=False)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("tenant_id", "sku", name="uq_product_tenant_sku"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    sku = Column(String(60), nullable=False)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    spec = Column(JSON, nullable=False, default=dict)
    packaging = Column(JSON, nullable=False, default=dict)
    moq = Column(Integer, default=100, nullable=False)
    unit = Column(String(20), default="pcs", nullable=False)
    currency = Column(String(8), default="USD", nullable=False)
    unit_price_minor = Column(Integer, nullable=True)  # list anchor only, not used for quoting
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class PriceBook(Base):
    __tablename__ = "price_books"
    __table_args__ = (UniqueConstraint("tenant_id", "sku", "version", name="uq_pricebook_ver"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    sku = Column(String(60), nullable=False)
    version = Column(String(40), nullable=False)  # e.g. A-v1
    currency = Column(String(8), default="USD", nullable=False)
    incoterm = Column(String(20), default="FOB", nullable=False)
    incoterm_place = Column(String(60), default="Ningbo", nullable=False)
    validity_days = Column(Integer, default=7, nullable=False)
    effective_from = Column(DateTime, nullable=False)
    effective_to = Column(DateTime, nullable=True)
    status = Column(String(20), default="ACTIVE", nullable=False)  # ACTIVE | RETIRED
    created_at = Column(DateTime, default=utcnow, nullable=False)


class PriceTier(Base):
    __tablename__ = "price_tiers"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    price_book_id = Column(String(40), ForeignKey("price_books.id"), nullable=False, index=True)
    min_qty = Column(Integer, nullable=False)
    max_qty = Column(Integer, nullable=True)
    unit_price_minor = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Quote(Base):
    __tablename__ = "quotes"
    __table_args__ = (UniqueConstraint("conversation_id", "short_no", name="uq_quote_short"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    short_no = Column(Integer, nullable=False)
    revision = Column(Integer, nullable=False)
    requirements_fingerprint = Column(String(64), nullable=False)
    requirements_snapshot = Column(JSON, nullable=False, default=dict)
    sku = Column(String(60), nullable=False)
    product_name = Column(String(200), nullable=False)
    quantity = Column(Integer, nullable=False)
    cartons = Column(Integer, nullable=True)
    packaging = Column(String(40), nullable=False)
    destination_country = Column(String(8), nullable=True)
    unit_price_minor = Column(Integer, nullable=False)
    discount_bps = Column(Integer, default=0, nullable=False)
    subtotal_minor = Column(Integer, nullable=False)
    discount_minor = Column(Integer, default=0, nullable=False)
    total_minor = Column(Integer, nullable=False)
    currency = Column(String(8), default="USD", nullable=False)
    incoterm = Column(String(20), default="FOB", nullable=False)
    incoterm_place = Column(String(60), default="Ningbo", nullable=False)
    validity_days = Column(Integer, default=7, nullable=False)
    policy_version = Column(String(40), nullable=False)
    price_book_id = Column(String(40), nullable=False)
    conditions = Column(JSON, nullable=False, default=dict)  # excludes, discount_approved, confirmations
    blockers = Column(JSON, nullable=False, default=list)
    status = Column(String(20), default="PREVIEW", nullable=False)
    # PREVIEW | APPROVED | ISSUED | SENT | REJECTED | SUPERSEDED | EXPIRED | VOID
    approved_by = Column(String(40), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    issued_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    body_text = Column(Text, nullable=True)
    body_hash = Column(String(64), nullable=True)
    sent_at = Column(DateTime, nullable=True)
    superseded_by = Column(String(40), nullable=True)
    version = Column(Integer, default=1, nullable=False)
    commercial_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Confirmation(Base):
    __tablename__ = "confirmations"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    type = Column(String(30), nullable=False)  # discount | stock | delivery
    status = Column(String(20), default="PENDING", nullable=False)  # PENDING|APPROVED|REJECTED|REVOKED|SUPERSEDED
    requested_by = Column(String(40), nullable=False)
    decided_by = Column(String(40), nullable=True)
    decision_reason = Column(Text, nullable=True)
    content = Column(JSON, nullable=False, default=dict)
    scope = Column(JSON, nullable=False, default=dict)
    scope_hash = Column(String(64), nullable=False)
    evidence = Column(Text, nullable=False)
    valid_until = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    version = Column(Integer, default=1, nullable=False)


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (Index("ix_dec_conv", "conversation_id", "created_at"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    job_id = Column(String(40), nullable=True)
    message_id = Column(String(40), nullable=True)
    snapshot_version = Column(Integer, nullable=True)
    model_mode = Column(String(20), nullable=False)
    model_name = Column(String(80), nullable=True)
    prompt_version = Column(String(40), nullable=True)
    candidates = Column(JSON, nullable=False, default=dict)
    validation = Column(JSON, nullable=False, default=dict)
    final_action = Column(String(60), nullable=False)
    reason_codes = Column(JSON, nullable=False, default=list)
    trace_id = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Run(Base):
    __tablename__ = "runs"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), nullable=True, index=True)
    job_id = Column(String(40), nullable=True)
    trace_id = Column(String(64), nullable=True, index=True)
    model_mode = Column(String(20), nullable=False)
    model_name = Column(String(80), nullable=True)
    prompt_version = Column(String(40), nullable=True)
    status = Column(String(20), default="OK", nullable=False)  # OK | DEGRADED | FAILED
    calls = Column(Integer, default=0, nullable=False)
    tool_calls = Column(Integer, default=0, nullable=False)
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)
    cost_micros = Column(BigInteger, nullable=True)
    cost_source = Column(String(30), default="no_external_call", nullable=False)
    duration_ms = Column(Integer, default=0, nullable=False)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Draft(Base):
    __tablename__ = "drafts"
    __table_args__ = (Index("ix_draft_conv_purpose", "conversation_id", "purpose"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    purpose = Column(String(40), nullable=False)
    # clarification | knowledge_answer | quote_delivery | followup_1 | followup_2
    status = Column(String(20), default="PENDING_APPROVAL", nullable=False)
    # DRAFT | PENDING_APPROVAL | APPROVED | QUEUED | SENT | STALE | CANCELLED | FAILED | UNKNOWN
    version = Column(Integer, default=1, nullable=False)
    content = Column(Text, nullable=False)
    language = Column(String(10), default="en", nullable=False)
    quote_id = Column(String(40), nullable=True, index=True)
    depends_hash = Column(String(64), nullable=True)
    content_hash = Column(String(64), nullable=False)
    template_key = Column(String(60), nullable=True)
    approved_by = Column(String(40), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    approved_hash = Column(String(64), nullable=True)
    cancel_reason = Column(String(120), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Approval(Base):
    __tablename__ = "approvals"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    draft_id = Column(String(40), ForeignKey("drafts.id"), nullable=False, index=True)
    actor_id = Column(String(40), nullable=False)
    decision = Column(String(20), nullable=False)  # approved | revoked
    content_hash = Column(String(64), nullable=False)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Handoff(Base):
    __tablename__ = "handoffs"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    owner_id = Column(String(40), nullable=True)
    status = Column(String(20), default="OPEN", nullable=False)  # OPEN | CLOSED
    priority = Column(String(10), default="high", nullable=False)
    reasons = Column(JSON, nullable=False, default=list)
    summary = Column(Text, nullable=False, default="")
    evidence = Column(JSON, nullable=False, default=list)
    pending = Column(JSON, nullable=False, default=list)
    suggestions = Column(JSON, nullable=False, default=list)
    due_at = Column(DateTime, nullable=True)
    closed_at = Column(DateTime, nullable=True)
    close_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    version = Column(Integer, default=1, nullable=False)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_state_due", "state", "due_at"),
        UniqueConstraint("dedupe_key", name="uq_job_dedupe"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), nullable=False, index=True)
    conversation_id = Column(String(40), nullable=True, index=True)
    kind = Column(String(40), nullable=False)
    dedupe_key = Column(String(160), nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    state = Column(String(20), default="PENDING", nullable=False)  # PENDING RUNNING DONE FAILED CANCELLED
    due_at = Column(DateTime, default=utcnow, nullable=False, index=True)
    lease_until = Column(DateTime, nullable=True)
    owner_token = Column(String(60), nullable=True)
    attempt = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=3, nullable=False)
    last_error = Column(Text, nullable=True)
    next_retry_at = Column(DateTime, nullable=True)
    generation = Column(Integer, default=1, nullable=True)
    quarantined_reason = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_outbox_key"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    draft_id = Column(String(40), ForeignKey("drafts.id"), nullable=False, index=True)
    quote_id = Column(String(40), nullable=True)
    purpose = Column(String(40), nullable=False)
    idempotency_key = Column(String(160), nullable=False)
    payload_hash = Column(String(64), nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    sink_mode = Column(String(30), default="success", nullable=False)
    status = Column(String(20), default="QUEUED", nullable=False)
    # QUEUED | SENT | UNKNOWN | FAILED | BLOCKED | CANCELLED
    attempts = Column(Integer, default=0, nullable=False)
    delivered_at = Column(DateTime, nullable=True)
    receipt_status = Column(String(30), nullable=True)
    unknown_reason = Column(String(200), nullable=True)
    blocked_reason = Column(String(120), nullable=True)
    base_inbound_seq = Column(Integer, default=0, nullable=False)
    dispatched_by = Column(String(40), nullable=True)
    # ---- v2 delivery state machine fields (added by migration 0002 for existing databases) ----
    channel_account_id = Column(String(60), nullable=True)
    operation_key = Column(String(120), nullable=True)
    delivery_status = Column(String(24), nullable=True)
    accepted_at = Column(DateTime, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    failed_at = Column(DateTime, nullable=True)
    authorized_by = Column(String(40), nullable=True)
    authorization_reason = Column(String(200), nullable=True)
    recipient_snapshot = Column(JSON, nullable=True)
    approval_digest = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class SinkReceipt(Base):
    __tablename__ = "sink_receipts"
    delivery_key = Column(String(160), primary_key=True)
    tenant_id = Column(String(40), nullable=False, index=True)
    payload_hash = Column(String(64), nullable=False)
    status = Column(String(20), nullable=False)  # delivered | failed
    mode = Column(String(30), nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    received_at = Column(DateTime, default=utcnow, nullable=False)
    detail = Column(String(200), nullable=True)


class KnowledgeDoc(Base):
    __tablename__ = "knowledge_docs"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    doc_key = Column(String(40), nullable=False)
    title = Column(String(240), nullable=False)
    body = Column(Text, nullable=False)
    sku = Column(String(60), nullable=True)
    language = Column(String(10), default="en", nullable=False)
    disclosure_level = Column(String(20), default="public", nullable=False)  # public | internal
    status = Column(String(20), default="DRAFT", nullable=False)  # DRAFT | PUBLISHED | RETIRED
    version = Column(Integer, default=1, nullable=False)
    reviewer = Column(String(40), nullable=True)
    review_note = Column(Text, nullable=True)
    effective_from = Column(DateTime, nullable=True)
    effective_to = Column(DateTime, nullable=True)
    source = Column(String(240), nullable=True)
    kind = Column(String(30), default="general", nullable=False)  # general | faq | packaging | internal_note
    created_by = Column(String(40), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Playbook(Base):
    __tablename__ = "playbooks"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    title = Column(String(240), nullable=False)
    scenario = Column(Text, nullable=False)
    stage = Column(String(40), nullable=True)
    suggested_reply = Column(Text, nullable=False)
    prohibited = Column(Text, nullable=True)
    evidence = Column(Text, nullable=True)
    language = Column(String(10), default="zh", nullable=False)
    status = Column(String(20), default="DRAFT", nullable=False)  # DRAFT | PUBLISHED | RETIRED
    version = Column(Integer, default=1, nullable=False)
    reviewer = Column(String(40), nullable=True)
    review_note = Column(Text, nullable=True)
    submitted_by = Column(String(40), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Feedback(Base):
    __tablename__ = "feedback"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    decision_id = Column(String(40), ForeignKey("decisions.id"), nullable=False, index=True)
    actor_id = Column(String(40), nullable=False)
    label = Column(String(60), nullable=False)
    correction = Column(JSON, nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_tenant_obj", "tenant_id", "object_type", "object_id"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), nullable=False, index=True)
    actor_id = Column(String(40), nullable=True)
    action = Column(String(80), nullable=False)
    object_type = Column(String(60), nullable=False)
    object_id = Column(String(60), nullable=True)
    reason = Column(Text, nullable=True)
    before = Column(JSON, nullable=True)
    after = Column(JSON, nullable=True)
    trace_id = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Usage(Base):
    __tablename__ = "usage"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), nullable=False, index=True)
    run_id = Column(String(40), nullable=True, index=True)
    model = Column(String(80), nullable=True)
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)
    cost_micros = Column(BigInteger, nullable=True)
    cost_source = Column(String(30), nullable=False)  # no_external_call | simulated | estimated | billed | unknown
    created_at = Column(DateTime, default=utcnow, nullable=False)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("tenant_id", "key", name="uq_idem_tenant_key"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), nullable=False)
    key = Column(String(160), nullable=False)
    scope = Column(String(160), nullable=False)
    request_hash = Column(String(64), nullable=False)
    response_status = Column(Integer, nullable=False)
    response_body = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class Kv(Base):
    __tablename__ = "kv"
    key = Column(String(120), primary_key=True)
    value = Column(JSON, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class DemoClock(Base):
    __tablename__ = "demo_clock"
    id = Column(Integer, primary_key=True)
    now = Column(DateTime, nullable=False)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"
    worker_id = Column(String(80), primary_key=True)
    last_seen = Column(DateTime, nullable=False)
    started_at = Column(DateTime, nullable=False)
    processed = Column(Integer, default=0, nullable=False)


class Notice(Base):
    """Internal-only reminder shown to the salesperson; never sent to customers."""
    __tablename__ = "notices"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), nullable=False, index=True)
    conversation_id = Column(String(40), nullable=True, index=True)
    owner_id = Column(String(40), nullable=True)
    kind = Column(String(50), nullable=False)  # followup_pending | followup_no_timezone | requote | sla | manual_reminder | callback_time
    body = Column(Text, nullable=False)
    dedupe_key = Column(String(160), nullable=False, unique=True)
    status = Column(String(20), default="OPEN", nullable=False)
    due_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class ModelBudget(Base):
    __tablename__ = "model_budgets"
    tenant_id = Column(String(40), primary_key=True)
    day = Column(String(10), primary_key=True)
    outstanding_micros = Column(BigInteger, default=0, nullable=False)
    settled_micros = Column(BigInteger, default=0, nullable=False)
    limit_micros = Column(BigInteger, default=0, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), nullable=False, index=True)
    day = Column(String(10), nullable=False)
    run_id = Column(String(40), nullable=True)
    reserved_micros = Column(BigInteger, nullable=False)
    settled_micros = Column(BigInteger, nullable=True)
    state = Column(String(20), default="RESERVED", nullable=False)  # RESERVED | SETTLED | RELEASED
    created_at = Column(DateTime, default=utcnow, nullable=False)
    settled_at = Column(DateTime, nullable=True)


# ============================================================ v2 production upgrade models
# Every business table below carries tenant_id and is covered by PostgreSQL RLS (migration 0002).
# Identity/routing tables (users, memberships, auth_sessions, web_sessions, identity_links,
# channel_accounts, tenants, kv, demo_clock, worker_heartbeats) intentionally have no RLS because they are
# needed before a tenant context exists and contain no customer content.


class IdentityLink(Base):
    __tablename__ = "identity_links"
    __table_args__ = (UniqueConstraint("issuer", "subject", name="uq_identity_issuer_subject"),)
    id = Column(String(40), primary_key=True, default=_id)
    issuer = Column(String(300), nullable=False)
    subject = Column(String(300), nullable=False)
    user_id = Column(String(40), ForeignKey("users.id"), nullable=False, index=True)
    email = Column(String(200), nullable=True)
    email_verified = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    last_login_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)


class WebSession(Base):
    """Server-side browser session for OIDC logins. Only a hash of the cookie token is stored."""
    __tablename__ = "web_sessions"
    id = Column(String(40), primary_key=True, default=_id)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    user_id = Column(String(40), ForeignKey("users.id"), nullable=False, index=True)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    membership_id = Column(String(40), nullable=False)
    csrf_token = Column(String(64), nullable=False)
    auth_method = Column(String(20), default="oidc", nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    last_seen_at = Column(DateTime, nullable=True)
    rotated_at = Column(DateTime, nullable=True)
    rotated_from = Column(String(40), nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    revoke_reason = Column(String(120), nullable=True)
    idp_sid = Column(String(200), nullable=True)
    user_agent_hash = Column(String(64), nullable=True)
    ip_hash = Column(String(64), nullable=True)


class SyncCursor(Base):
    __tablename__ = "sync_cursors"
    __table_args__ = (UniqueConstraint("channel_account_id", "folder", name="uq_cursor_account_folder"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    channel_account_id = Column(String(40), ForeignKey("channel_accounts.id"), nullable=False, index=True)
    folder = Column(String(40), nullable=False)  # inbox | sentitems
    cursor_encrypted = Column(Text, nullable=True)  # Fernet-encrypted deltaLink/nextLink
    cursor_hash = Column(String(64), nullable=True)
    generation = Column(Integer, default=1, nullable=False)
    history_done = Column(Boolean, default=False, nullable=False)
    history_marker = Column(String(200), nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    last_page_at = Column(DateTime, nullable=True)
    last_error = Column(String(300), nullable=True)
    auth_state = Column(String(30), default="connected", nullable=False)  # connected | expired | revoked | error
    backoff_until = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class InboundEvent(Base):
    __tablename__ = "inbound_events"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel_account_id", "provider_message_id", name="uq_inbound_provider_message"),
        Index("ix_inbound_events_account_received", "channel_account_id", "received_at"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    channel_account_id = Column(String(40), ForeignKey("channel_accounts.id"), nullable=False, index=True)
    provider_message_id = Column(String(300), nullable=False)
    folder = Column(String(40), nullable=False, default="inbox")
    direction = Column(String(10), nullable=False, default="inbound")  # inbound | outbound (own sent copy)
    internet_message_id = Column(String(500), nullable=True, index=True)
    conversation_key = Column(String(300), nullable=True, index=True)  # provider conversationId / thread root
    in_reply_to = Column(String(500), nullable=True)
    from_address = Column(String(300), nullable=True)
    to_addresses = Column(JSON, nullable=False, default=list)
    cc_addresses = Column(JSON, nullable=False, default=list)
    subject = Column(String(500), nullable=True)
    headers = Column(JSON, nullable=False, default=dict)
    body_hash = Column(String(64), nullable=False)
    body_text = Column(Text, nullable=True)  # stored for audit; never written to logs
    attachments_meta = Column(JSON, nullable=False, default=list)
    occurred_at = Column(DateTime, nullable=False)
    received_at = Column(DateTime, default=utcnow, nullable=False)
    classification = Column(String(40), nullable=True)
    # customer_reply | new_inquiry | auto_reply | bounce | own_sent | same_subject_other_buyer | forward | unknown
    classification_reason = Column(String(300), nullable=True)
    ocr_status = Column(String(20), nullable=True)
    status = Column(String(20), default="NEW", nullable=False)  # NEW | PROCESSED | ARCHIVED | TRIAGED | QUARANTINED
    history_sync = Column(Boolean, default=False, nullable=False)
    message_id = Column(String(40), nullable=True, index=True)
    conversation_id = Column(String(40), nullable=True, index=True)
    process_seq = Column(Integer, nullable=True)
    sync_generation = Column(Integer, default=1, nullable=False)


class ConversationGuard(Base):
    __tablename__ = "conversation_guards"
    conversation_id = Column(String(40), ForeignKey("conversations.id"), primary_key=True)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    last_inbound_seq = Column(Integer, default=0, nullable=False)
    guard_version = Column(Integer, default=1, nullable=False)
    control_mode = Column(String(30), default="AUTO", nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class GraphRun(Base):
    __tablename__ = "graph_runs"
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    conversation_id = Column(String(40), ForeignKey("conversations.id"), nullable=False, index=True)
    run_id = Column(String(80), nullable=False, index=True)
    graph_version = Column(String(40), nullable=False)
    input_revision = Column(Integer, nullable=False, default=0)
    inbound_seq = Column(Integer, nullable=False, default=0)
    status = Column(String(30), nullable=False, default="RUNNING")
    # RUNNING | WAITING_HUMAN | DONE | FAILED | CANCELLED
    exit_reason = Column(String(80), nullable=True)
    pending_action = Column(String(80), nullable=True)
    pending_payload = Column(JSON, nullable=False, default=dict)
    checkpoint_ref = Column(String(80), nullable=True)
    state = Column(JSON, nullable=False, default=dict)
    decision_id = Column(String(40), nullable=True)
    graph_nodes = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    finished_at = Column(DateTime, nullable=True)


class GraphCheckpoint(Base):
    __tablename__ = "graph_checkpoints"
    __table_args__ = (UniqueConstraint("run_id", "step", name="uq_checkpoint_run_step"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    run_id = Column(String(40), ForeignKey("graph_runs.id"), nullable=False, index=True)
    checkpoint_id = Column(String(80), nullable=False)
    step = Column(String(60), nullable=False)
    graph_version = Column(String(40), nullable=False)
    state = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    expires_at = Column(DateTime, nullable=True)


class JobDispatch(Base):
    __tablename__ = "job_dispatches"
    __table_args__ = (Index("ix_job_dispatches_job_gen", "job_id", "generation"),)
    id = Column(String(40), primary_key=True, default=_id)
    job_id = Column(String(40), ForeignKey("jobs.id"), nullable=False, index=True)
    tenant_id = Column(String(40), nullable=False, index=True)
    generation = Column(Integer, nullable=False, default=1)
    owner_token = Column(String(80), nullable=True)
    lease_until = Column(DateTime, nullable=True)
    state = Column(String(20), nullable=False, default="ENQUEUED")  # ENQUEUED | RUNNING | DONE | EXPIRED | FAILED
    leased_at = Column(DateTime, nullable=True)
    last_enqueued_at = Column(DateTime, nullable=True)
    enqueued_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "operation_key", name="uq_delivery_operation_key"),
        UniqueConstraint("outbox_id", "attempt_no", name="uq_delivery_attempt_no"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    outbox_id = Column(String(40), ForeignKey("outbox.id"), nullable=False, index=True)
    attempt_no = Column(Integer, nullable=False, default=1)
    operation_key = Column(String(120), nullable=False)
    provider_ref = Column(String(300), nullable=True)
    internet_message_id = Column(String(500), nullable=True)
    status = Column(String(20), nullable=False, default="SUBMITTING")
    # SUBMITTING | ACCEPTED | SENT | DELIVERED | UNKNOWN | FAILED | BOUNCED
    result_source = Column(String(40), nullable=True)  # provider_202 | sent_copy | delivery_event | reconcile | error
    request_hash = Column(String(64), nullable=False)
    accepted_at = Column(DateTime, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    provider_response = Column(JSON, nullable=False, default=dict)
    error = Column(String(300), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index("ix_knowledge_chunks_scope", "tenant_id", "sku", "language", "disclosure_level"),
        Index("ix_knowledge_chunks_doc", "doc_id", "doc_version"),
    )
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    doc_id = Column(String(40), ForeignKey("knowledge_docs.id"), nullable=False, index=True)
    doc_version = Column(Integer, nullable=False)
    doc_status = Column(String(20), default="PUBLISHED", nullable=False)  # copied from doc; withdrawn filtered at read time
    doc_key = Column(String(40), nullable=False)
    title = Column(String(240), nullable=False)
    sku = Column(String(60), nullable=True)
    language = Column(String(10), default="en", nullable=False)
    disclosure_level = Column(String(20), default="public", nullable=False)
    effective_from = Column(DateTime, nullable=True)
    effective_to = Column(DateTime, nullable=True)
    chunk_index = Column(Integer, nullable=False, default=0)
    content = Column(Text, nullable=False)
    content_hash = Column(String(64), nullable=False)
    search_text = Column(Text, nullable=False, default="")  # pre-tokenized (English words + Chinese bigrams)
    embedding_model = Column(String(60), nullable=False)
    embedding_dim = Column(Integer, nullable=False, default=384)
    embedding_status = Column(String(20), default="PENDING", nullable=False)  # PENDING | READY | FAILED
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class UsageReservation(Base):
    __tablename__ = "usage_reservations"
    __table_args__ = (UniqueConstraint("tenant_id", "operation_key", name="uq_usage_operation_key"),)
    id = Column(String(40), primary_key=True, default=_id)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False, index=True)
    billing_day = Column(String(10), nullable=False, index=True)
    operation_key = Column(String(160), nullable=False)
    model_name = Column(String(80), nullable=True)
    run_id = Column(String(80), nullable=True)
    reserved_micros = Column(BigInteger, nullable=False, default=0)
    settled_micros = Column(BigInteger, nullable=False, default=0)
    unknown_micros = Column(BigInteger, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="RESERVED")  # RESERVED | SETTLED | UNKNOWN | RELEASED
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class ReleaseFlag(Base):
    __tablename__ = "release_flags"
    __table_args__ = (UniqueConstraint("scope", "tenant_id", name="uq_release_flag_scope"),)
    id = Column(String(40), primary_key=True, default=_id)
    scope = Column(String(20), nullable=False, default="tenant")  # global | tenant
    tenant_id = Column(String(40), nullable=True, index=True)
    outbound_enabled = Column(Boolean, nullable=False, default=False)
    policy_version = Column(String(40), nullable=False, default="A-v1")
    reason = Column(Text, nullable=True)
    operated_by = Column(String(40), nullable=True)
    operated_at = Column(DateTime, default=utcnow, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class EventStream(Base):
    __tablename__ = "event_stream"
    __table_args__ = (Index("ix_event_stream_tenant_id", "tenant_id", "id"),)
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id = Column(String(40), ForeignKey("tenants.id"), nullable=False)
    event_type = Column(String(60), nullable=False)
    object_type = Column(String(40), nullable=False)
    object_id = Column(String(60), nullable=True)
    version = Column(Integer, nullable=True)
    payload = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime, default=utcnow, nullable=False)


class MigrationRun(Base):
    __tablename__ = "migration_runs"
    id = Column(String(40), primary_key=True, default=_id)
    source_system = Column(String(60), nullable=False)
    source_hash = Column(String(64), nullable=False)
    app_version = Column(String(40), nullable=True)
    status = Column(String(20), nullable=False, default="RUNNING")  # RUNNING | COMPLETED | FAILED
    mode = Column(String(20), nullable=False, default="dry_run")  # dry_run | apply | resume
    summary = Column(JSON, nullable=False, default=dict)
    started_at = Column(DateTime, default=utcnow, nullable=False)
    finished_at = Column(DateTime, nullable=True)


class MigrationIdMap(Base):
    __tablename__ = "migration_id_map"
    __table_args__ = (UniqueConstraint("source_system", "entity", "old_id", name="uq_migration_old_id"),)
    id = Column(String(40), primary_key=True, default=_id)
    source_system = Column(String(60), nullable=False)
    entity = Column(String(40), nullable=False)
    old_id = Column(String(80), nullable=False)
    new_id = Column(String(80), nullable=False)
    tenant_id = Column(String(40), nullable=True, index=True)
    run_id = Column(String(80), nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)
