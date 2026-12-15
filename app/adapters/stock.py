"""Read-only stock adapter (demo simulator).

The adapter never creates a reservation or a promise. It reports one of:
available | out_of_stock | unknown, or raises StockTimeout / StockUnavailable.
The mode can be overridden per tenant for demos/tests via kv key `stock_mode:{tenant_id}`.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..models import Kv
from ..utils import iso


class StockError(Exception):
    reason = "STOCK_UNAVAILABLE"


class StockTimeout(StockError):
    reason = "STOCK_TIMEOUT"


class StockAvailableError(StockError):
    reason = "STOCK_UNAVAILABLE"


DEFAULT_STOCK_MODE = "available"


def get_stock_mode(db: Session, tenant_id: str) -> str:
    row = db.get(Kv, f"stock_mode:{tenant_id}")
    return (row.value or {}).get("mode", DEFAULT_STOCK_MODE) if row else DEFAULT_STOCK_MODE


def set_stock_mode(db: Session, tenant_id: str, mode: str) -> None:
    key = f"stock_mode:{tenant_id}"
    row = db.get(Kv, key)
    if row is None:
        db.add(Kv(key=key, value={"mode": mode}))
    else:
        row.value = {"mode": mode}


def get_stock(db: Session, tenant_id: str, sku: str, quantity: int, now: datetime, mode: str | None = None) -> dict:
    """Return a stock reading. Does NOT reserve stock."""
    mode = mode or get_stock_mode(db, tenant_id)
    if mode == "timeout":
        raise StockTimeout("库存服务超时，暂时无法核实")
    if mode == "unavailable":
        raise StockAvailableError("库存服务不可用，暂时无法核实")
    if mode == "unknown":
        return {"status": "unknown", "source": "demo_wms", "read_at": iso(now), "sku": sku, "quantity": quantity,
                "warehouse": None, "message": "暂时无法核实"}
    if mode == "out_of_stock":
        return {"status": "out_of_stock", "source": "demo_wms", "read_at": iso(now), "sku": sku, "quantity": quantity,
                "warehouse": "NB-01"}
    return {"status": "available", "source": "demo_wms", "read_at": iso(now), "sku": sku, "quantity": quantity,
            "warehouse": "NB-01"}
