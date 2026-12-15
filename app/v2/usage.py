"""v2 per-tenant daily model budget: exact integer micro-USD reservations, settlement, unknown (timeout) accounting.

Concurrency: every reserve takes a transaction-scoped advisory lock keyed by (tenant, billing day) inside the
tenant's RLS scope, so concurrent requests can never jointly reserve past the limit. ``operation_key`` makes
reserve idempotent per request. A timed-out call settles as UNKNOWN (kept as pending for reconciliation) and keeps
counting against the limit until a human/usage reconciliation clears it.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import text

from ..agent.budget import BudgetExceeded
from ..db import tenant_scope
from ..models import UsageReservation
from ..utils import iso, utcnow


class BudgetV2:
    def __init__(self, ctx, tenant_id: str, daily_limit_micros: int):
        self.ctx = ctx
        self.tenant_id = tenant_id
        self.limit = int(daily_limit_micros)

    def _day(self, now: datetime | None) -> str:
        now = now or utcnow()
        return now.strftime("%Y-%m-%d")

    def _used(self, rows: list[UsageReservation]) -> int:
        used = 0
        for r in rows:
            if r.status == "RESERVED":
                used += int(r.reserved_micros or 0)
            elif r.status == "SETTLED":
                used += int(r.settled_micros or 0)
            elif r.status == "UNKNOWN":
                used += int(r.unknown_micros or r.reserved_micros or 0)
        return used

    def reserve(self, operation_key: str, amount_micros: int, *, model_name: str | None = None,
                run_id: str | None = None, now: datetime | None = None) -> dict:
        amount = int(amount_micros)
        day = self._day(now)
        if amount < 0:
            raise ValueError("amount_micros must be >= 0")
        with tenant_scope(self.tenant_id):
            with self.ctx.db.tx(tenant_id=self.tenant_id) as db:
                is_pg = db.bind.dialect.name == "postgresql"
                if is_pg:
                    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                               {"k": f"usage:{self.tenant_id}:{day}"})
                existing = (db.query(UsageReservation).filter(UsageReservation.tenant_id == self.tenant_id,
                                                              UsageReservation.operation_key == operation_key).first())
                if existing is not None:
                    return self._row(existing, day, replayed=True)
                rows = db.query(UsageReservation).filter(UsageReservation.tenant_id == self.tenant_id,
                                                         UsageReservation.billing_day == day).all()
                used = self._used(rows)
                if self.limit <= 0 or used + amount > self.limit:
                    raise BudgetExceeded(f"budget limit exceeded: used={used} amount={amount} limit={self.limit}")
                r = UsageReservation(tenant_id=self.tenant_id, billing_day=day, operation_key=operation_key,
                                     model_name=model_name, run_id=run_id, reserved_micros=amount, settled_micros=0,
                                     unknown_micros=0, status="RESERVED", created_at=now or utcnow(),
                                     updated_at=now or utcnow())
                db.add(r)
                db.flush()
                return self._row(r, day)

    def settle(self, operation_key: str, actual_micros: int | None, *, now: datetime | None = None) -> dict:
        with tenant_scope(self.tenant_id):
            with self.ctx.db.tx(tenant_id=self.tenant_id) as db:
                r = (db.query(UsageReservation).filter(UsageReservation.tenant_id == self.tenant_id,
                                                       UsageReservation.operation_key == operation_key).first())
                if r is None:
                    raise KeyError(operation_key)
                if r.status == "SETTLED":
                    return self._row(r, r.billing_day)
                if actual_micros is None:
                    # timeout / unknown usage: never assume zero cost; keep pending for reconciliation
                    r.status = "UNKNOWN"
                    r.unknown_micros = r.reserved_micros
                    r.settled_micros = 0
                else:
                    r.status = "SETTLED"
                    r.settled_micros = int(actual_micros)
                    r.unknown_micros = 0
                r.updated_at = now or utcnow()
                db.flush()
                return self._row(r, r.billing_day)

    def status(self, day: str | None = None) -> dict:
        day = day or self._day(None)
        with tenant_scope(self.tenant_id):
            with self.ctx.db.session() as db:
                rows = db.query(UsageReservation).filter(UsageReservation.tenant_id == self.tenant_id,
                                                         UsageReservation.billing_day == day).all()
        used = self._used(rows)
        pct = (used / self.limit * 100.0) if self.limit > 0 else 100.0
        return {
            "tenant_ref": self.tenant_id[:8], "billing_day": day, "limit_micros": self.limit, "used_micros": used,
            "remaining_micros": max(0, self.limit - used), "used_pct": round(pct, 1),
            "alert_80": pct >= 80.0, "exhausted": used >= self.limit,
            "reserved_micros": sum(int(r.reserved_micros or 0) for r in rows if r.status == "RESERVED"),
            "settled_micros": sum(int(r.settled_micros or 0) for r in rows if r.status == "SETTLED"),
            "unknown_micros": sum(int(r.unknown_micros or 0) for r in rows if r.status == "UNKNOWN"),
            "counts": {st: sum(1 for r in rows if r.status == st) for st in ("RESERVED", "SETTLED", "UNKNOWN", "RELEASED")},
            "alert": "80% 提醒" if 80.0 <= pct < 100 else ("100% 停止新增付费预留" if pct >= 100 else None),
        }

    def _row(self, r: UsageReservation, day: str, replayed: bool = False) -> dict:
        st = self.status(day)
        return {"id": r.id, "operation_key": r.operation_key, "status": r.status, "billing_day": day,
                "reserved_micros": int(r.reserved_micros or 0), "settled_micros": int(r.settled_micros or 0),
                "unknown_micros": int(r.unknown_micros or 0), "replayed": replayed,
                "limit_micros": self.limit, "remaining_micros": st["remaining_micros"]}
