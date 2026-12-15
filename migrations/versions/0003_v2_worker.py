"""v2 reliable execution: dispatch/claim SECURITY DEFINER functions (PostgreSQL) + heartbeat fields.

Revision ID: 0003_v2_worker
Revises: 0002_v2_prod
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_v2_worker"
down_revision = "0002_v2_prod"
branch_labels = None
depends_on = None

FUNCTIONS = {
    "v2_reclaim_expired": r"""
CREATE OR REPLACE FUNCTION v2_reclaim_expired(p_now timestamp) RETURNS int AS $$
DECLARE n int;
BEGIN
  -- a worker that died leaves RUNNING + expired lease: requeue (the next claim increments generation so the
  -- dead worker's late write-back is rejected)
  UPDATE jobs SET state = 'PENDING', owner_token = NULL, lease_until = NULL, updated_at = p_now,
                  last_error = COALESCE(last_error, 'lease expired; requeued')
   WHERE state = 'RUNNING' AND lease_until IS NOT NULL AND lease_until < p_now;
  GET DIAGNOSTICS n = ROW_COUNT;
  -- expired dispatch leases on READY jobs are simply re-published by the dispatcher (state stays READY)
  RETURN n;
END; $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
""",
    "v2_dispatch_due": r"""
CREATE OR REPLACE FUNCTION v2_dispatch_due(p_now timestamp, p_limit int, p_lease_seconds int, p_token text)
RETURNS TABLE(job_id text, tenant_id text, kind text, generation int, due_at timestamp) AS $$
BEGIN
  RETURN QUERY
  WITH picked AS (
    SELECT j.id FROM jobs j
     WHERE j.state = 'PENDING'
       AND j.quarantined_reason IS NULL
       AND j.due_at <= p_now
       AND (j.next_retry_at IS NULL OR j.next_retry_at <= p_now)
     ORDER BY j.due_at, j.id
     FOR UPDATE SKIP LOCKED
     LIMIT p_limit
  ), upd AS (
    UPDATE jobs j SET state = 'READY', owner_token = p_token,
           lease_until = p_now + (p_lease_seconds || ' seconds')::interval,
           generation = COALESCE(j.generation, 1) + 1, updated_at = p_now
      FROM picked WHERE j.id = picked.id
     RETURNING j.id, j.tenant_id, j.kind, j.generation, j.due_at
  )
  SELECT upd.id::text, upd.tenant_id::text, upd.kind::text, upd.generation, upd.due_at FROM upd ORDER BY upd.due_at, upd.id;
END; $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
""",
    "v2_republish_ready": r"""
CREATE OR REPLACE FUNCTION v2_republish_ready(p_now timestamp, p_limit int, p_lease_seconds int, p_token text)
RETURNS TABLE(job_id text, tenant_id text, kind text, generation int) AS $$
BEGIN
  RETURN QUERY
  WITH picked AS (
    SELECT j.id FROM jobs j
     WHERE j.state = 'READY' AND (j.lease_until IS NULL OR j.lease_until < p_now)
     ORDER BY j.due_at, j.id
     FOR UPDATE SKIP LOCKED
     LIMIT p_limit
  ), upd AS (
    UPDATE jobs j SET lease_until = p_now + (p_lease_seconds || ' seconds')::interval, owner_token = p_token,
           updated_at = p_now
      FROM picked WHERE j.id = picked.id
     RETURNING j.id, j.tenant_id, j.kind, j.generation
  )
  SELECT upd.id::text, upd.tenant_id::text, upd.kind::text, upd.generation FROM upd;
END; $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
""",
    "v2_claim_ready": r"""
CREATE OR REPLACE FUNCTION v2_claim_ready(p_job_id text, p_owner text, p_now timestamp, p_lease_seconds int)
RETURNS TABLE(job_id text, tenant_id text, conversation_id text, kind text, payload jsonb, generation int, attempt int) AS $$
BEGIN
  RETURN QUERY
  WITH upd AS (
    UPDATE jobs j SET state = 'RUNNING', owner_token = p_owner,
           lease_until = p_now + (p_lease_seconds || ' seconds')::interval,
           generation = COALESCE(j.generation, 1) + 1, attempt = j.attempt + 1, updated_at = p_now
     WHERE j.id = p_job_id AND j.state = 'READY'
     RETURNING j.id, j.tenant_id, j.conversation_id, j.kind, j.payload, j.generation, j.attempt
  )
  SELECT upd.id::text, upd.tenant_id::text, upd.conversation_id::text, upd.kind::text, upd.payload::jsonb, upd.generation, upd.attempt FROM upd;
END; $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
""",
    "v2_renew_lease": r"""
CREATE OR REPLACE FUNCTION v2_renew_lease(p_job_id text, p_owner text, p_generation int, p_now timestamp, p_lease_seconds int)
RETURNS boolean AS $$
DECLARE n int;
BEGIN
  UPDATE jobs SET lease_until = p_now + (p_lease_seconds || ' seconds')::interval, updated_at = p_now
   WHERE id = p_job_id AND owner_token = p_owner AND state = 'RUNNING' AND generation = p_generation;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n = 1;
END; $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
""",
}

FUNCTIONS["v2_ready_jobs"] = r"""
CREATE OR REPLACE FUNCTION v2_ready_jobs(p_limit int)
RETURNS TABLE(job_id text, tenant_id text, kind text, generation int) AS $$
BEGIN
  RETURN QUERY
  SELECT j.id::text, j.tenant_id::text, j.kind::text, j.generation
    FROM jobs j
   WHERE j.state = 'READY'
   ORDER BY j.due_at, j.id
   LIMIT p_limit;
END; $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
"""


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for name, ddl in FUNCTIONS.items():
        op.execute(ddl)
        op.execute(f"REVOKE ALL ON FUNCTION {name} FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION v2_reclaim_expired(timestamp) TO trade_app")
    op.execute("GRANT EXECUTE ON FUNCTION v2_dispatch_due(timestamp,int,int,text) TO trade_app")
    op.execute("GRANT EXECUTE ON FUNCTION v2_republish_ready(timestamp,int,int,text) TO trade_app")
    op.execute("GRANT EXECUTE ON FUNCTION v2_claim_ready(text,text,timestamp,int) TO trade_app")
    op.execute("GRANT EXECUTE ON FUNCTION v2_renew_lease(text,text,int,timestamp,int) TO trade_app")
    op.execute("GRANT EXECUTE ON FUNCTION v2_ready_jobs(int) TO trade_app")
    op.execute("CREATE INDEX IF NOT EXISTS ix_jobs_ready ON jobs (state, due_at) WHERE state IN ('PENDING','READY')")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("DROP INDEX IF EXISTS ix_jobs_ready")
    for name in FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {name}")
