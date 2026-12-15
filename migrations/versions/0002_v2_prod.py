"""v2 production upgrade: new tables, outbox/job extensions, PG vector/RLS/roles, unique business indexes.

Revision ID: 0002_v2_prod
Revises: 0001_initial
Create Date: 2026-12-15

PostgreSQL-only hardening (skipped on SQLite so the local regression suite keeps running):
  * pgvector column + HNSW index on knowledge_chunks, GIN full-text index on generated tsv column
  * field_evidence.insert_seq BIGSERIAL for deterministic insertion ordering
  * FORCE ROW LEVEL SECURITY + tenant_isolation policy on every tenant business table
  * runtime role trade_app (NOSUPERUSER NOBYPASSRLS), granted DML only on business tables
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

from app.models import Base

revision = "0002_v2_prod"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

NEW_TABLES = [
    "identity_links", "web_sessions", "sync_cursors", "inbound_events", "conversation_guards",
    "graph_runs", "graph_checkpoints", "job_dispatches", "delivery_attempts", "knowledge_chunks",
    "usage_reservations", "release_flags", "event_stream", "migration_runs", "migration_id_map",
]

V1_TABLES = [
    "tenants", "users", "memberships", "auth_sessions", "channel_accounts", "contacts", "conversations",
    "messages", "requirements", "field_evidence", "products", "price_books", "price_tiers", "quotes",
    "confirmations", "decisions", "runs", "drafts", "approvals", "handoffs", "jobs", "outbox",
    "sink_receipts", "knowledge_docs", "playbooks", "feedback", "audit_events", "usage",
    "idempotency_keys", "kv", "demo_clock", "worker_heartbeats", "notices", "model_budgets",
    "budget_reservations",
]

# Tables intentionally outside RLS:
#  - identity/routing tables needed before tenant context exists (no customer body)
#  - channel_accounts: mailbox routing directory (address/account key only)
#  - migration_*: migration-tool metadata, DML not granted to the runtime role
NO_RLS = {
    "tenants", "users", "memberships", "auth_sessions", "web_sessions", "identity_links", "channel_accounts",
    "kv", "demo_clock", "worker_heartbeats", "migration_runs", "migration_id_map",
}

OUTBOX_COLUMNS = [
    ("channel_account_id", sa.String(60)),
    ("operation_key", sa.String(120)),
    ("delivery_status", sa.String(24)),
    ("accepted_at", sa.DateTime()),
    ("sent_at", sa.DateTime()),
    ("failed_at", sa.DateTime()),
    ("authorized_by", sa.String(40)),
    ("authorization_reason", sa.String(200)),
    ("recipient_snapshot", sa.JSON()),
    ("approval_digest", sa.String(64)),
]


def _rls_tables() -> list[str]:
    tables = []
    for name in V1_TABLES + NEW_TABLES:
        if name in NO_RLS:
            continue
        if "tenant_id" in Base.metadata.tables[name].c:
            tables.append(name)
    return tables


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    insp = inspect(bind)
    existing = set(insp.get_table_names())

    for name in NEW_TABLES:
        if name not in existing:
            Base.metadata.tables[name].create(bind=bind)

    outbox_cols = {c["name"] for c in insp.get_columns("outbox")}
    for col_name, col_type in OUTBOX_COLUMNS:
        if col_name not in outbox_cols:
            op.add_column("outbox", sa.Column(col_name, col_type, nullable=True))
    job_cols = {c["name"] for c in insp.get_columns("jobs")}
    for col_name, col_type, default in (("generation", sa.Integer(), "1"), ("quarantined_reason", sa.String(200), None)):
        if col_name not in job_cols:
            op.add_column("jobs", sa.Column(col_name, col_type, nullable=True, server_default=default))

    idx_names = {ix["name"] for ix in insp.get_indexes("outbox")}
    if "uq_business_dispatch" not in idx_names:
        op.create_index("uq_business_dispatch", "outbox", ["tenant_id", "channel_account_id", "operation_key"],
                        unique=True, postgresql_where=sa.text("operation_key IS NOT NULL"),
                        sqlite_where=sa.text("operation_key IS NOT NULL"))

    if dialect != "postgresql":
        return

    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS embedding vector(384)")
    op.execute(
        "ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS tsv tsvector "
        "GENERATED ALWAYS AS (to_tsvector('simple', search_text)) STORED"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_knowledge_chunks_tsv ON knowledge_chunks USING gin(tsv)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_knowledge_chunks_embedding ON knowledge_chunks "
        "USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute("ALTER TABLE field_evidence ADD COLUMN IF NOT EXISTS insert_seq BIGSERIAL")

    # runtime role: non-superuser, no bypassrls, no DDL rights; LOGIN/password is set by ops/postgres/roles.sql
    op.execute(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trade_app') THEN "
        "CREATE ROLE trade_app NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE; END IF; END $$;"
    )
    op.execute("GRANT USAGE ON SCHEMA public TO trade_app")
    runtime_tables = [t for t in V1_TABLES + NEW_TABLES if not t.startswith("migration_")]
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON " + ", ".join(runtime_tables) + " TO trade_app")
    op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO trade_app")
    op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

    for name in _rls_tables():
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {name}")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {name} "
            "USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')) "
            "WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), ''))"
        )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect == "postgresql":
        for name in _rls_tables():
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {name}")
            op.execute(f"ALTER TABLE {name} NO FORCE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} DISABLE ROW LEVEL SECURITY")
        # drop added columns and v2-only objects
        for col_name, _ in OUTBOX_COLUMNS:
            op.execute(f"ALTER TABLE outbox DROP COLUMN IF EXISTS {col_name}")
        op.execute("ALTER TABLE jobs DROP COLUMN IF EXISTS generation")
        op.execute("ALTER TABLE jobs DROP COLUMN IF EXISTS quarantined_reason")
        op.execute("DROP INDEX IF EXISTS uq_business_dispatch")
        op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_tsv")
        op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_embedding")
        op.execute("ALTER TABLE field_evidence DROP COLUMN IF EXISTS insert_seq")
    else:
        op.execute("DROP INDEX IF EXISTS uq_business_dispatch")
        for col_name, _ in OUTBOX_COLUMNS:
            try:
                op.drop_column("outbox", col_name)
            except Exception:
                pass
    insp = inspect(bind)
    existing = set(insp.get_table_names())
    for name in reversed(NEW_TABLES):
        if name in existing:
            Base.metadata.tables[name].drop(bind=bind, checkfirst=True)
