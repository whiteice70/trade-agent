"""Celery application: Redis is only a short-lived execution-notification channel; PostgreSQL jobs is truth."""
from __future__ import annotations

import os

from celery import Celery

from ..config import Settings

_settings = Settings.from_env()
BROKER_URL = _settings.broker_url or "redis://127.0.0.1:56379/1"
QUEUES = ["inbound", "agent", "knowledge", "dispatch", "reconcile", "dead"]

celery_app = Celery("trade_desk", broker=BROKER_URL, include=["app.worker.tasks"])
celery_app.conf.update(
    task_default_queue="agent",
    task_queues={q: {"exchange": q, "routing_key": q} for q in QUEUES},
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    result_backend=None,
    broker_connection_retry_on_startup=True,
    task_soft_time_limit=_settings.celery_task_soft_time_limit,
    task_time_limit=_settings.celery_task_time_limit,
    worker_cancel_long_running_tasks_on_connection_loss=True,
    task_default_retry_delay=5,
    broker_transport_options={"visibility_timeout": _settings.celery_task_time_limit * 4},
    timezone="UTC",
    enable_utc=True,
    process_startup_guard=False,
    worker_hijack_root_logger=False,
)


def queue_for(kind: str) -> str:
    return {
        "PROCESS_MESSAGE": "inbound",
        "REEVALUATE": "agent",
        "FOLLOWUP_SCAN": "agent",
        "FOLLOWUP_DRAFT": "agent",
        "SLA_REMINDER": "agent",
        "DELIVER": "dispatch",
        "RECONCILE": "reconcile",
        "KNOWLEDGE_INDEX": "knowledge",
    }.get(kind, "agent")
