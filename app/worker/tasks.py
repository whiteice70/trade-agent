"""Celery tasks. Every task carries only routing metadata (job_id, generation, trace_id) - never customer text."""
from __future__ import annotations

import time

from ..config import Settings
from ..context import AppContext
from ..telemetry.logging import log_event, new_trace_id
from .celery_app import celery_app

_CTX: AppContext | None = None


def worker_context() -> AppContext:
    """One AppContext per worker process (created with the worker's environment, never from task payload)."""
    global _CTX
    if _CTX is None:
        _CTX = AppContext(Settings.from_env())
    return _CTX


@celery_app.task(name="app.worker.tasks.execute_job", bind=True)
def execute_job(self, job_id: str, generation: int | None = None, trace_id: str | None = None,
                tenant_ref: str | None = None):
    from .v2 import run_job_message

    ctx = worker_context()
    trace_id = trace_id or new_trace_id()
    host = getattr(self.request, "hostname", None) or "celery"
    worker_id = f"celery:{host}:{getattr(self.request, 'id', '')[:8]}"
    t0 = time.monotonic()
    try:
        res = run_job_message(ctx, job_id, worker_id=worker_id, trace_id=trace_id, expected_generation=generation)
    finally:
        # keep the soft/hard time limit effective even when a service hangs
        pass
    log_event(level="INFO", trace_id=trace_id, tenant_ref=tenant_ref, job_id=job_id, step="celery.execute_job",
              duration_ms=int((time.monotonic() - t0) * 1000), result=str((res or {}).get("result", "ok")))
    return res


@celery_app.task(name="app.worker.tasks.ping")
def ping():
    return {"ok": True}
