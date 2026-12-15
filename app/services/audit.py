"""Audit log helper (separate from runtime logs)."""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import AuditEvent


def audit(
    db: Session,
    tenant_id: str,
    actor_id: str | None,
    action: str,
    object_type: str,
    object_id: str | None = None,
    *,
    reason: str | None = None,
    before: dict | None = None,
    after: dict | None = None,
    trace_id: str | None = None,
) -> AuditEvent:
    ev = AuditEvent(
        tenant_id=tenant_id,
        actor_id=actor_id,
        action=action,
        object_type=object_type,
        object_id=object_id,
        reason=reason,
        before=before,
        after=after,
        trace_id=trace_id,
    )
    db.add(ev)
    return ev
