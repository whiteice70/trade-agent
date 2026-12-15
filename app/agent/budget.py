"""Per-tenant daily model budget with atomic worst-case reservations (SQLite-safe)."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from ..models import BudgetReservation


class BudgetExceeded(Exception):
    reason = "BUDGET_EXCEEDED"


class BudgetZero(BudgetExceeded):
    reason = "BUDGET_ZERO"


class BudgetGuard:
    def __init__(self, session_factory, limit_usd_per_day: float, tenant_timezone: str = "Asia/Shanghai"):
        self._session_factory = session_factory
        self.limit_micros = int(round(limit_usd_per_day * 1_000_000))
        self.tz = ZoneInfo(tenant_timezone)

    def _day(self, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        return now.astimezone(self.tz).strftime("%Y-%m-%d")

    def reserve(self, tenant_id: str, run_id: str | None, amount_micros: int, now: datetime | None = None) -> str:
        if self.limit_micros <= 0:
            raise BudgetZero("daily external model budget is 0; paid calls are disabled")
        day = self._day(now)
        if amount_micros > self.limit_micros:
            raise BudgetExceeded("reservation exceeds daily budget")
        last_exc = None
        for attempt in range(5):
            try:
                return self._reserve_once(tenant_id, run_id, amount_micros, day)
            except BudgetExceeded:
                raise
            except Exception as exc:  # sqlite lock contention: retry briefly
                last_exc = exc
                time.sleep(0.02 * (attempt + 1))
        raise BudgetExceeded(str(last_exc)) from last_exc

    def _reserve_once(self, tenant_id: str, run_id: str | None, amount_micros: int, day: str) -> str:
        s = self._session_factory()
        try:
            res = s.execute(
                text(
                    "INSERT INTO model_budgets (tenant_id, day, outstanding_micros, settled_micros, limit_micros, updated_at) "
                    "VALUES (:t, :d, :amt, 0, :lim, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(tenant_id, day) DO UPDATE SET "
                    "outstanding_micros = outstanding_micros + :amt, limit_micros = :lim, updated_at = CURRENT_TIMESTAMP "
                    "WHERE settled_micros + outstanding_micros + :amt <= :lim"
                ),
                {"t": tenant_id, "d": day, "amt": amount_micros, "lim": self.limit_micros},
            )
            if res.rowcount != 1:
                s.rollback()
                raise BudgetExceeded("daily external model budget exhausted")
            from ..utils import new_id

            rid = new_id("br_")
            s.add(BudgetReservation(id=rid, tenant_id=tenant_id, day=day, run_id=run_id,
                                    reserved_micros=amount_micros, state="RESERVED"))
            s.commit()
            return rid
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def settle(self, reservation_id: str, actual_micros: int | None) -> None:
        """Settle a reservation. actual_micros=None means cost unknown (kept as unknown, not 0)."""
        s = self._session_factory()
        try:
            r = s.get(BudgetReservation, reservation_id)
            if r is None or r.state != "RESERVED":
                return
            settled = self.limit_micros if actual_micros is None else int(actual_micros)
            s.execute(
                text(
                    "UPDATE model_budgets SET outstanding_micros = MAX(0, outstanding_micros - :res), "
                    "settled_micros = settled_micros + :act WHERE tenant_id = :t AND day = :d"
                ),
                {"res": r.reserved_micros, "act": settled, "t": r.tenant_id, "d": r.day},
            )
            r.settled_micros = None if actual_micros is None else int(actual_micros)
            r.state = "SETTLED"
            s.commit()
        finally:
            s.close()

    def release(self, reservation_id: str) -> None:
        s = self._session_factory()
        try:
            r = s.get(BudgetReservation, reservation_id)
            if r is None or r.state != "RESERVED":
                return
            s.execute(
                text("UPDATE model_budgets SET outstanding_micros = MAX(0, outstanding_micros - :res) WHERE tenant_id = :t AND day = :d"),
                {"res": r.reserved_micros, "t": r.tenant_id, "d": r.day},
            )
            r.state = "RELEASED"
            s.commit()
        finally:
            s.close()
