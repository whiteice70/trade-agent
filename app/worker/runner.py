"""Worker loop: claim jobs atomically, dispatch to services, heartbeat, lease recovery."""
from __future__ import annotations

import time

from ..errors import AppError
from ..models import Job, WorkerHeartbeat
from ..integrations import delivery as v2_delivery
from ..services import followups, outbound, pipeline
from ..services.jobs import claim_next_job, recover_stale_jobs, retry_or_fail
from ..telemetry.logging import log_event
from ..utils import iso, new_id


def _dispatch(ctx, job: dict, trace_id: str) -> dict:
    kind = job["kind"]
    if kind in ("PROCESS_MESSAGE", "REEVALUATE"):
        return pipeline.process_extraction_job(ctx, job, trace_id)
    if kind == "DELIVER":
        if ctx.settings.outbound_mode == "graph" or ctx.settings.channel_mode == "graph_mail":
            return v2_delivery.process_delivery_job(ctx, job, trace_id)
        return outbound.process_deliver_job(ctx, job, trace_id)
    if kind == "RECONCILE":
        if (job.get("payload") or {}).get("mode") == "delivery" or ctx.settings.outbound_mode == "graph" \
                or ctx.settings.channel_mode == "graph_mail":
            return v2_delivery.process_reconcile_job(ctx, job, trace_id)
        return outbound.process_reconcile_job(ctx, job, trace_id)
    if kind in ("FOLLOWUP_SCAN", "FOLLOWUP_DRAFT"):
        return followups.process_followup_job(ctx, job, trace_id)
    if kind == "SLA_REMINDER":
        return pipeline.process_sla_job(ctx, job, trace_id)
    return {"result": "unknown_kind"}


def heartbeat(ctx, worker_id: str, processed: int = 0, started_at=None) -> None:
    from datetime import datetime

    now = datetime.utcnow().replace(microsecond=0)
    with ctx.db.tx() as db:
        hb = db.get(WorkerHeartbeat, worker_id)
        if hb is None:
            hb = WorkerHeartbeat(worker_id=worker_id, last_seen=now, started_at=started_at or now, processed=processed)
            db.add(hb)
        else:
            hb.last_seen = now
            hb.processed = processed


def run_one_job(ctx, worker_id: str, trace_id: str | None = None) -> bool:
    """Claim and execute a single due job. Returns True if a job was processed."""
    trace_id = trace_id or new_id("tr_")
    with ctx.db.tx() as db:
        now = ctx.clock.now(db)
        recover_stale_jobs(db, now=now)
        job = claim_next_job(db, worker_token=worker_id, now=now, lease_seconds=120)
        if job is None:
            return False
        job_snapshot = {
            "id": job.id, "tenant_id": job.tenant_id, "conversation_id": job.conversation_id,
            "kind": job.kind, "payload": dict(job.payload or {}), "attempt": job.attempt,
            "trace_id": trace_id,
        }
    t0 = time.monotonic()
    try:
        result = _dispatch(ctx, job_snapshot, trace_id)
        duration_ms = int((time.monotonic() - t0) * 1000)
        log_event(
            level="INFO", trace_id=trace_id, tenant_ref=job_snapshot["tenant_id"][:8],
            conversation_ref=(job_snapshot["conversation_id"] or "")[:8], job_id=job_snapshot["id"],
            step=f"worker.{job_snapshot['kind'].lower()}", duration_ms=duration_ms,
            result=str(result.get("result", "ok")) if isinstance(result, dict) else "ok",
            reason_code=(result.get("reason") if isinstance(result, dict) else None),
            retry_count=job_snapshot["attempt"] - 1, provider=ctx.settings.model_mode,
        )
        return True
    except AppError as exc:
        _fail_or_retry(ctx, job_snapshot, f"{exc.code}: {exc.message}")
        return True
    except Exception as exc:  # noqa: BLE001
        _fail_or_retry(ctx, job_snapshot, f"{type(exc).__name__}: {exc}")
        return True


def _fail_or_retry(ctx, job_snapshot: dict, error: str) -> None:
    with ctx.db.tx() as db:
        j = db.get(Job, job_snapshot["id"])
        if j is None:
            return
        now = ctx.clock.now(db)
        j.last_error = error[:500]
        if j.state == "RUNNING" and j.owner_token:
            retry_or_fail(db, j, error, now)
        if j.state == "FAILED":
            # schedule one manual-retry notice entry for the owner via audit only (no auto re-run loop)
            from ..models import AuditEvent

            db.add(AuditEvent(tenant_id=j.tenant_id, actor_id="system", action="job.failed", object_type="job",
                              object_id=j.id, reason=error[:500], after={"state": "FAILED", "attempt": j.attempt}))


def drain(ctx, worker_id: str | None = None, max_jobs: int = 500) -> dict:
    """Synchronous drain-until-idle used by demos, evals and tests."""
    worker_id = worker_id or f"drain_{new_id()[:8]}"
    processed = 0
    while processed < max_jobs:
        if not run_one_job(ctx, worker_id):
            break
        processed += 1
    return {"processed": processed, "worker_id": worker_id}


def worker_loop(ctx, worker_id: str | None = None, poll_interval: float = 0.4, max_iterations: int | None = None,
                stop_event=None) -> dict:
    from datetime import datetime

    worker_id = worker_id or f"worker_{new_id()[:8]}"
    started = datetime.utcnow().replace(microsecond=0)
    processed = 0
    iterations = 0
    log_event(level="INFO", step="worker.started", worker_id=worker_id, result="started")
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if max_iterations is not None and iterations >= max_iterations:
                break
            iterations += 1
            did = run_one_job(ctx, worker_id)
            if did:
                processed += 1
            heartbeat(ctx, worker_id, processed, started)
            if not did:
                time.sleep(poll_interval)
    finally:
        log_event(level="INFO", step="worker.stopped", worker_id=worker_id, result="stopped",
                  processed=processed, at=iso(datetime.utcnow().replace(microsecond=0)))
    return {"processed": processed, "worker_id": worker_id}
