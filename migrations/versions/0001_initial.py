"""initial schema (all business tables)

Revision ID: 0001_initial
Revises:
Create Date: 2026-01-05

The initial migration creates the full ORM schema from app.models metadata; downgrade drops all
tables in reverse dependency order (safe for the local SQLite demo database).
"""
from alembic import op

from app.models import Base

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


V1_TABLES = [
    "tenants", "users", "memberships", "auth_sessions", "channel_accounts", "contacts", "conversations",
    "messages", "requirements", "field_evidence", "products", "price_books", "price_tiers", "quotes",
    "confirmations", "decisions", "runs", "drafts", "approvals", "handoffs", "jobs", "outbox",
    "sink_receipts", "knowledge_docs", "playbooks", "feedback", "audit_events", "usage",
    "idempotency_keys", "kv", "demo_clock", "worker_heartbeats", "notices", "model_budgets",
    "budget_reservations",
]


def upgrade() -> None:
    """Create only the v1 table set (v2 tables are added by 0002_v2_prod)."""
    bind = op.get_bind()
    existing = set()
    from sqlalchemy import inspect

    existing = set(inspect(bind).get_table_names())
    for name in V1_TABLES:
        table = Base.metadata.tables[name]
        if name not in existing:
            table.create(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    from sqlalchemy import inspect

    existing = set(inspect(bind).get_table_names())
    meta = Base.metadata
    for table in reversed(meta.sorted_tables):
        if table.name in V1_TABLES and table.name in existing:
            table.drop(bind=bind, checkfirst=True)
