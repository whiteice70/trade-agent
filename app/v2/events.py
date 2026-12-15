"""Durable per-tenant event stream used by SSE (references only; never customer body or secrets)."""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import EventStream

ALLOWED_REF_KEYS = {"stage", "control_mode", "next_action", "version", "status", "delivery_status", "priority_score"}


def publish_event(db: Session, tenant_id: str, event_type: str, object_type: str, object_id: str | None = None,
                  version: int | None = None, payload: dict | None = None) -> EventStream | None:
    from sqlalchemy import func

    clean = {k: v for k, v in (payload or {}).items() if k in ALLOWED_REF_KEYS}
    ev = EventStream(tenant_id=tenant_id, event_type=event_type, object_type=object_type, object_id=object_id,
                     version=version, payload=clean)
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        # SQLite only autoincrements INTEGER PRIMARY KEY; BIGINT needs an explicit value
        ev.id = int(db.query(func.max(EventStream.id)).scalar() or 0) + 1
    db.add(ev)
    db.flush()
    return ev
