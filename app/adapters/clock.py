"""Clock adapters. Demo clock is persisted in the database so web, CLI and worker share it."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..models import DemoClock
from ..utils import iso, utcnow

DEMO_START = datetime(2026, 1, 5, 9, 0, 0)  # fixed demo time, naive UTC


class SystemClock:
    mode = "system"

    def now(self, db: Session | None = None) -> datetime:
        return utcnow()


class DemoClockAdapter:
    mode = "demo"

    def __init__(self, session_factory):
        self._session_factory = session_factory

    def now(self, db: Session | None = None) -> datetime:
        if db is not None:
            row = db.get(DemoClock, 1)
            return row.now if row is not None else DEMO_START
        s = self._session_factory()
        try:
            row = s.get(DemoClock, 1)
            return row.now if row is not None else DEMO_START
        finally:
            s.close()

    def ensure(self, db: Session) -> DemoClock:
        row = db.get(DemoClock, 1)
        if row is None:
            row = DemoClock(id=1, now=DEMO_START)
            db.add(row)
            db.flush()
        return row

    def advance(self, db: Session, seconds: int) -> datetime:
        if seconds <= 0:
            raise ValueError("seconds must be a positive integer")
        row = self.ensure(db)
        row.now = row.now + timedelta(seconds=seconds)
        db.flush()
        return row.now

    def set_now(self, db: Session, dt: datetime) -> datetime:
        row = self.ensure(db)
        row.now = dt
        db.flush()
        return row.now


def build_clock(settings, session_factory):
    if settings.clock_mode == "demo":
        if not settings.is_demo:
            raise RuntimeError("demo clock is only allowed in demo/test environments")
        return DemoClockAdapter(session_factory)
    return SystemClock()


def clock_info(clock, now: datetime) -> dict:
    return {"mode": clock.mode, "now": iso(now)}
