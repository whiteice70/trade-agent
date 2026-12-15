"""Database job queue with atomic claim, leases and dedupe keys."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..models import Job
from ..utils import new_id

JOB_KINDS = {"PROCESS_MESSAGE", "REEVALUATE", "DELIVER", "FOLLOWUP_SCAN", "SLA_REMINDER", "RECONCILE", "FOLLOWUP_DRAFT"}


def enqueue_job(db: Session, *, tenant_id: str, kind: str, dedupe_key: str, due_at: datetime,
                conversation_id: str | None = None, payload: dict | None = None,
                max_attempts: int = 3) -> tuple[Job, bool]:
    existing = db.query(Job).filter(Job.dedupe_key == dedupe_key).first()
    if existing is not None:
        return existing, False
    job = Job(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        kind=kind,
        dedupe_key=dedupe_key,
        payload=payload or {},
        state="PENDING",
        due_at=due_at,
        max_attempts=max_attempts,
    )
    db.add(job)
    db.flush()
    return job, True


def claim_next_job(db: Session, *, worker_token: str, now: datetime, lease_seconds: int = 60,
                   kinds: tuple[str, ...] | None = None) -> Job | None:
    """Atomically claim one due PENDING job using a single conditional UPDATE."""
    kind_filter = ""
    now_str = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    lease_str = (now + timedelta(seconds=lease_seconds)).strftime("%Y-%m-%d %H:%M:%S.%f")
    params = {"tok": worker_token, "now_str": now_str, "lease_str": lease_str, "now": now}
    if kinds:
        placeholders = ",".join(f":k{i}" for i in range(len(kinds)))
        kind_filter = f" AND kind IN ({placeholders})"
        for i, k in enumerate(kinds):
            params[f"k{i}"] = k
    res = db.execute(
        text(
            "UPDATE jobs SET state='RUNNING', owner_token=:tok, lease_until=:lease_str, "
            "attempt=attempt+1, updated_at=:now "
            "WHERE id = (SELECT id FROM jobs WHERE state='PENDING' AND due_at <= :now_str "
            "  AND (next_retry_at IS NULL OR next_retry_at <= :now_str)" + kind_filter +
            "  ORDER BY due_at, created_at LIMIT 1) AND state='PENDING'"
        ),
        params,
    )
    if res.rowcount != 1:
        return None
    job = (
        db.query(Job)
        .filter(Job.owner_token == worker_token, Job.state == "RUNNING")
        .order_by(Job.updated_at.desc())
        .first()
    )
    return job


def recover_stale_jobs(db: Session, *, now: datetime) -> dict:
    """Reclaim RUNNING jobs whose lease expired; exceeded max attempts -> FAILED."""
    running = db.query(Job).filter(Job.state == "RUNNING", Job.lease_until != None, Job.lease_until < now).all()  # noqa: E711
    reclaimed, failed = 0, 0
    for j in running:
        j.lease_until = None
        j.owner_token = None
        if j.attempt >= j.max_attempts:
            j.state = "FAILED"
            j.last_error = (j.last_error or "") + " | lease expired, max attempts reached"
            failed += 1
        else:
            j.state = "PENDING"
            j.due_at = now
            j.next_retry_at = now
            reclaimed += 1
    return {"reclaimed": reclaimed, "failed": failed}


def mark_job_done(db: Session, job: Job) -> None:
    job.state = "DONE"
    job.lease_until = None
    job.owner_token = None
    job.last_error = None


def retry_or_fail(db: Session, job: Job, error: str, now: datetime, base_delay: int = 2) -> None:
    job.last_error = error[:500]
    job.lease_until = None
    job.owner_token = None
    if job.attempt >= job.max_attempts:
        job.state = "FAILED"
        return
    delay = base_delay * (2 ** max(0, job.attempt - 1))
    job.state = "PENDING"
    job.next_retry_at = now + timedelta(seconds=delay)


def cancel_jobs_by_dedupe_prefix(db: Session, tenant_id: str, prefix: str, reason: str) -> int:
    jobs = (
        db.query(Job)
        .filter(Job.tenant_id == tenant_id, Job.dedupe_key.like(prefix + "%"), Job.state == "PENDING")
        .all()
    )
    for j in jobs:
        j.state = "CANCELLED"
        j.last_error = reason
    return len(jobs)
