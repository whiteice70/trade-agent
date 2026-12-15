"""v2 reliable execution: dispatcher (DB lease + Celery notification), worker claim/lease/renewal, local drain.

PostgreSQL functions (SECURITY DEFINER, migration 0003) provide only the minimal privileged operations:
  * claim due jobs across tenants with FOR UPDATE SKIP LOCKED (dispatcher),
  * claim one READY job atomically (worker), renew lease, reclaim expired leases.
All business reads/writes then happen in per-tenant transactions under RLS with a conditional write-back guard
(jobs.generation) so a stale worker can never overwrite newer state.
"""
from __future__ import annotations

import threading
import time

from ..db import LeaseLostError, current_tenant, job_guard, tenant_scope
from ..errors import AppError
from ..models import Job
from ..services.jobs import mark_job_done, retry_or_fail
from ..telemetry.logging import log_event, new_trace_id
from ..utils import iso, new_id, utcnow
from .celery_app import queue_for

DISPATCH_LEASE_SECONDS = 60
LEASE_SLACK_SECONDS = 5


def _require_pg(ctx):
    if not ctx.db.is_postgres:
        raise AppError("v2 可靠执行需要 PostgreSQL（SQLite 仅保留 v1 演示运行器）", code="V2_REQUIRES_POSTGRES",
                       status=501)


def _clock(ctx):
    with tenant_scope(None):
        with ctx.db.session() as db:
            return ctx.clock.now(db)


def reclaim_expired(ctx, now=None) -> int:
    _require_pg(ctx)
    now = now or _clock(ctx)
    with ctx.db.engine.begin() as conn:
        from sqlalchemy import text

        return int(conn.execute(text("SELECT v2_reclaim_expired(:now)"), {"now": now}).scalar() or 0)


def dispatch_due_jobs(ctx, dispatcher_id: str | None = None, *, limit: int | None = None, now=None,
                      publish: bool = True) -> list[dict]:
    """Claim due PENDING jobs into READY with a dispatch lease; publish notifications AFTER commit."""
    _require_pg(ctx)
    now = now or _clock(ctx)
    token = f"disp:{dispatcher_id or new_id('d')[:10]}:{new_id()[:6]}"
    lim = limit or ctx.settings.dispatcher_batch_size
    lease = ctx.settings.worker_lease_seconds
    with ctx.db.engine.begin() as conn:
        from sqlalchemy import text

        rows = conn.execute(text("SELECT job_id, tenant_id, kind, generation, due_at FROM v2_dispatch_due(:now, :lim, :lease, :tok)"),
                            {"now": now, "lim": lim, "lease": lease, "tok": token}).mappings().all()
    jobs = [dict(r) for r in rows]
    if publish and jobs:
        _publish(ctx, jobs)
    return jobs


def republish_ready(ctx, *, limit: int | None = None, now=None, publish: bool = True,
                    force: bool = False) -> list[dict]:
    """Re-publish READY jobs whose dispatch lease expired (Redis lost messages / crash after commit)."""
    _require_pg(ctx)
    now = now or _clock(ctx)
    token = f"disp:{new_id('r')[:10]}"
    lim = limit or ctx.settings.dispatcher_batch_size
    lease = ctx.settings.worker_lease_seconds
    with ctx.db.engine.begin() as conn:
        from sqlalchemy import text

        rows = conn.execute(text("SELECT job_id, tenant_id, kind, generation FROM v2_republish_ready(:now, :lim, :lease, :tok)"),
                            {"now": now, "lim": lim, "lease": lease, "tok": token}).mappings().all()
        jobs = [dict(r) for r in rows]
        if force and len(jobs) < lim:
            more = conn.execute(text("SELECT job_id, tenant_id, kind, generation FROM v2_ready_jobs(:lim)"),
                                {"lim": lim}).mappings().all()
            seen = {j["job_id"] for j in jobs}
            for r in more:
                if r["job_id"] not in seen:
                    jobs.append(dict(r))
    if publish and jobs:
        _publish(ctx, jobs)
    return jobs


def list_ready(ctx, limit: int = 50) -> list[dict]:
    _require_pg(ctx)
    with ctx.db.engine.begin() as conn:
        from sqlalchemy import text

        rows = conn.execute(text("SELECT job_id, tenant_id, kind, generation FROM v2_ready_jobs(:lim)"), {"lim": limit}).mappings().all()
    return [dict(r) for r in rows]


def _publish(ctx, jobs: list[dict], trace_id: str | None = None) -> dict:
    """Publish short notifications {job_id, generation, trace_id, tenant_ref} to Celery queues. Never raises."""
    if not ctx.settings.broker_url:
        return {"published": 0, "failed": len(jobs), "reason": "broker_not_configured"}
    published = 0
    failed = 0
    try:
        from .celery_app import celery_app

        # use an explicit connection for the configured BROKER_URL (the module-level Celery app is built from the
        # process environment; tests/CLI may override settings.broker_url at runtime)
        with celery_app.connection_for_write(ctx.settings.broker_url) as conn:
            for j in jobs:
                try:
                    celery_app.send_task(
                        "app.worker.tasks.execute_job", kwargs={"job_id": j["job_id"], "generation": j.get("generation"),
                                                                 "trace_id": trace_id or new_trace_id(),
                                                                 "tenant_ref": (j.get("tenant_id") or "")[:8]},
                        queue=queue_for(j.get("kind") or "PROCESS_MESSAGE"), connection=conn,
                    )
                    published += 1
                except Exception:  # noqa: BLE001
                    failed += 1
    except Exception:  # noqa: BLE001
        return {"published": 0, "failed": len(jobs), "reason": "broker_unavailable"}
    return {"published": published, "failed": failed}


def claim_ready(ctx, job_id: str, worker_id: str, now=None) -> dict | None:
    _require_pg(ctx)
    now = now or _clock(ctx)
    lease = ctx.settings.worker_lease_seconds
    with ctx.db.engine.begin() as conn:
        from sqlalchemy import text

        row = conn.execute(text("SELECT job_id, tenant_id, conversation_id, kind, payload, generation, attempt FROM v2_claim_ready(:jid, :own, :now, :lease)"),
                            {"jid": job_id, "own": worker_id, "now": now, "lease": lease}).mappings().first()
    if row is None:
        return None
    d = dict(row)
    if isinstance(d.get("payload"), str):
        import json

        d["payload"] = json.loads(d["payload"])
    return d


def renew_lease(ctx, job_id: str, owner: str, generation: int) -> bool:
    if not ctx.db.is_postgres:
        return True
    try:
        with ctx.db.engine.begin() as conn:
            from sqlalchemy import text

            return bool(conn.execute(text("SELECT v2_renew_lease(:jid, :own, :gen, :now, :lease)"),
                                     {"jid": job_id, "own": owner, "gen": generation, "now": _clock(ctx),
                                      "lease": ctx.settings.worker_lease_seconds}).scalar())
    except Exception:  # noqa: BLE001
        return False


class _LeaseKeeper(threading.Thread):
    """Renew the lease periodically for long-running jobs. Uses its own connection; never touches business data."""

    def __init__(self, ctx, job_id: str, owner: str, generation: int, interval: float):
        super().__init__(daemon=True)
        self.ctx, self.job_id, self.owner, self.generation, self.interval = ctx, job_id, owner, generation, interval
        self.stop_event = threading.Event()
        self.renewals = 0

    def run(self):  # pragma: no cover - timing thread
        while not self.stop_event.wait(self.interval):
            if renew_lease(self.ctx, self.job_id, self.owner, self.generation):
                self.renewals += 1
            else:
                break


def _dispatch_service(ctx, job_snapshot: dict, trace_id: str) -> dict:
    """Service dispatcher (same business services as v1). Graph-mode delivery/reconcile routed to v2."""
    from ..integrations import delivery as v2_delivery
    from ..services import followups, outbound, pipeline

    kind = job_snapshot["kind"]
    if kind in ("PROCESS_MESSAGE", "REEVALUATE"):
        return pipeline.process_extraction_job(ctx, job_snapshot, trace_id)
    if kind == "DELIVER":
        if ctx.settings.outbound_mode == "graph" or ctx.settings.channel_mode == "graph_mail":
            return v2_delivery.process_delivery_job(ctx, job_snapshot, trace_id)
        return outbound.process_deliver_job(ctx, job_snapshot, trace_id)
    if kind == "RECONCILE":
        if (job_snapshot.get("payload") or {}).get("mode") == "delivery" or ctx.settings.outbound_mode == "graph":
            return v2_delivery.process_reconcile_job(ctx, job_snapshot, trace_id)
        return outbound.process_reconcile_job(ctx, job_snapshot, trace_id)
    if kind in ("FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"):
        return followups.process_followup_job(ctx, job_snapshot, trace_id)
    if kind == "SLA_REMINDER":
        return pipeline.process_sla_job(ctx, job_snapshot, trace_id)
    return {"result": "unknown_kind"}


def execute_claimed_job(ctx, claimed: dict, worker_id: str, trace_id: str | None = None) -> dict:
    """Run a claimed job under tenant scope + generation guard; business writes roll back on lost lease."""
    trace_id = trace_id or new_trace_id()
    job_id = claimed["job_id"]
    tenant_id = claimed["tenant_id"]
    generation = int(claimed["generation"])
    snapshot = {"id": job_id, "tenant_id": tenant_id, "conversation_id": claimed.get("conversation_id"),
                "kind": claimed["kind"], "payload": dict(claimed.get("payload") or {}),
                "attempt": claimed.get("attempt", 1), "trace_id": trace_id}
    renew_every = max(1.0, ctx.settings.worker_lease_seconds / 3.0)
    keeper = _LeaseKeeper(ctx, job_id, worker_id, generation, renew_every)
    if ctx.settings.worker_lease_seconds <= 5:
        keeper = None  # very short leases are used in tests; no background renewal thread
    t0 = time.monotonic()
    try:
        from ..observability.metrics import observe_job
        from ..observability.tracing import span

        with span("job.execute", job_id=job_id, kind=snapshot["kind"], tenant_ref=tenant_id[:8], trace_id=trace_id):
            with job_guard(job_id, tenant_id, generation):
                if keeper is not None:
                    keeper.start()
                try:
                    result = _dispatch_service(ctx, snapshot, trace_id)
                finally:
                    if keeper is not None:
                        keeper.stop_event.set()
                try:
                    observe_job(snapshot["kind"], str((result or {}).get("result", "ok")) if isinstance(result, dict) else "ok")
                except Exception:  # noqa: BLE001
                    pass
                # make sure the job is closed even when a service path forgot to mark it (still guarded by generation)
                with ctx.db.tx(tenant_id=tenant_id) as db:
                    j = db.get(Job, job_id)
                    if j is not None and j.state == "RUNNING" and j.owner_token == worker_id:
                        mark_job_done(db, j)
            # make sure the job is closed even when a service path forgot to mark it (still guarded by generation)
            with ctx.db.tx(tenant_id=tenant_id) as db:
                j = db.get(Job, job_id)
                if j is not None and j.state == "RUNNING" and j.owner_token == worker_id:
                    mark_job_done(db, j)
        duration_ms = int((time.monotonic() - t0) * 1000)
        log_event(level="INFO", trace_id=trace_id, tenant_ref=tenant_id[:8], job_id=job_id,
                  conversation_ref=(snapshot["conversation_id"] or "")[:8], step=f"worker.{snapshot['kind'].lower()}",
                  duration_ms=duration_ms, result=str(result.get("result", "ok")) if isinstance(result, dict) else "ok",
                  reason_code=result.get("reason") if isinstance(result, dict) else None,
                  retry_count=max(0, int(claimed.get("attempt", 1)) - 1), provider=ctx.settings.model_mode)
        return result if isinstance(result, dict) else {"result": "ok"}
    except LeaseLostError:
        log_event(level="WARN", trace_id=trace_id, tenant_ref=tenant_id[:8], job_id=job_id, step="worker.lease_lost",
                  result="lease_lost", reason_code="STALE_WRITE_BACK_REJECTED")
        return {"result": "lease_lost"}
    except AppError as exc:
        _fail_or_retry_guarded(ctx, job_id, tenant_id, generation, worker_id, f"{exc.code}: {exc.message}", trace_id)
        return {"result": "failed", "error": f"{exc.code}: {exc.message}"}
    except Exception as exc:  # noqa: BLE001
        _fail_or_retry_guarded(ctx, job_id, tenant_id, generation, worker_id, f"{type(exc).__name__}: {exc}", trace_id)
        return {"result": "failed", "error": f"{type(exc).__name__}: {exc}"}


def _fail_or_retry_guarded(ctx, job_id: str, tenant_id: str, generation: int, worker_id: str, error: str,
                           trace_id: str) -> None:
    try:
        with job_guard(job_id, tenant_id, generation):
            with ctx.db.tx(tenant_id=tenant_id) as db:
                j = db.get(Job, job_id)
                if j is None or j.owner_token != worker_id or j.state != "RUNNING":
                    return
                j.last_error = error[:500]
                retry_or_fail(db, j, error, ctx.clock.now(db))
    except LeaseLostError:
        return
    log_event(level="WARN", trace_id=trace_id, tenant_ref=tenant_id[:8], job_id=job_id, step="worker.job_failed",
              result="failed", reason_code=error[:120])


def run_job_message(ctx, job_id: str, *, worker_id: str | None = None, trace_id: str | None = None,
                    expected_generation: int | None = None) -> dict:
    """Worker entry point: atomically claim a READY job; duplicates are harmless no-ops."""
    worker_id = worker_id or f"worker:{new_id()[:10]}"
    claimed = claim_ready(ctx, job_id, worker_id)
    if claimed is None:
        return {"result": "not_claimed", "job_id": job_id, "reason": "already_claimed_or_not_ready"}
    return execute_claimed_job(ctx, claimed, worker_id, trace_id)


def dispatch_cycle(ctx, dispatcher_id: str | None = None, *, publish: bool = True, now=None,
                   limit: int | None = None) -> dict:
    """One dispatcher tick: reclaim expired leases, republish READY jobs with expired dispatch leases, claim due."""
    now = now or _clock(ctx)
    reclaimed = reclaim_expired(ctx, now)
    republished = republish_ready(ctx, publish=publish, now=now, limit=limit)
    dispatched = dispatch_due_jobs(ctx, dispatcher_id, limit=limit, publish=publish, now=now)
    return {"reclaimed": reclaimed, "republished": republished, "dispatched": dispatched}


def v2_drain(ctx, *, worker_id: str | None = None, max_jobs: int = 500, now=None, publish: bool = False) -> dict:
    """Local drain for demos/tests: dispatcher tick(s) + claim ready jobs inline (no Celery worker needed)."""
    if not ctx.db.is_postgres:
        raise AppError("v2_drain requires PostgreSQL", code="V2_REQUIRES_POSTGRES", status=501)
    worker_id = worker_id or f"drain2_{new_id()[:8]}"
    processed = 0
    iterations = 0
    total = {"dispatched": 0, "processed": 0, "results": []}
    while processed < max_jobs and iterations < 200:
        iterations += 1
        tick = dispatch_cycle(ctx, publish=publish, now=now)
        jobs = tick["dispatched"]
        # if nothing new was dispatched, also pick up any READY jobs left by earlier ticks / lost notifications
        ready = list_ready(ctx, limit=max_jobs)
        ids = []
        seen = set()
        for j in jobs + ready:
            if j["job_id"] not in seen:
                seen.add(j["job_id"])
                ids.append(j["job_id"])
        total["dispatched"] += len(jobs)
        if not ids:
            break
        progressed = True
        # process jobs scheduled in the future? list_ready only has READY jobs (already due), so all are runnable now
        for jid in ids:
            if processed >= max_jobs:
                break
            res = run_job_message(ctx, jid, worker_id=worker_id)
            if res.get("result") == "not_claimed":
                continue
            progressed = True
            processed += 1
            total["processed"] += 1
        if not progressed:
            break
        # jobs rescheduled to a future due time are PENDING now; loop ends when none are due
    total["worker_id"] = worker_id
    return total
