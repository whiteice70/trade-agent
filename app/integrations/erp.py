"""Read-only ERP adapter: normalizes sku/warehouse/available/reserved/unit/as_of/source_ref/status.

Distinguishes in_stock / out_of_stock / unknown / timeout / expired. A stock reading is never a reservation,
delivery promise or manager approval; callers must still obtain stock+delivery confirmations.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx

from ..utils import iso, utcnow


class ErpClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 3.0, freshness_seconds: int = 300):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.freshness_seconds = freshness_seconds

    def get_stock(self, sku: str, warehouse: str = "NB-01") -> dict:
        base = {"sku": sku, "warehouse": warehouse, "available": None, "reserved": None, "unit": None,
                "as_of": None, "source_ref": None, "sample_data": False,
                "guidance": "库存读数不构成锁库、交期承诺或审批；仍需负责人确认凭据。"}
        if not self.base_url or not self.token:
            return {**base, "status": "unconfigured", "reason": "erp_not_configured"}
        try:
            with httpx.Client(timeout=self.timeout, trust_env=False) as c:
                r = c.get(self.base_url.rstrip("/") + "/erp/v1/stock",
                          params={"sku": sku, "warehouse": warehouse},
                          headers={"Authorization": f"Bearer {self.token}"})
            if r.status_code == 401:
                return {**base, "status": "unknown", "reason": "erp_auth_failed"}
            if r.status_code >= 400:
                return {**base, "status": "unknown", "reason": f"erp_http_{r.status_code}"}
            body = r.json()
        except httpx.TimeoutException:
            return {**base, "status": "timeout", "reason": "erp_timeout"}
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "unknown", "reason": f"erp_error:{type(exc).__name__}"}
        as_of_raw = body.get("as_of")
        try:
            as_of = datetime.fromisoformat(str(as_of_raw).replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
        except Exception:  # noqa: BLE001
            as_of = None
        out = {**base, "available": body.get("available"), "reserved": body.get("reserved"), "unit": body.get("unit"),
               "as_of": iso(as_of) if as_of else None, "source_ref": body.get("source_ref"),
               "sample_data": bool(body.get("sample_data"))}
        if as_of is None:
            return {**out, "status": "unknown", "reason": "erp_missing_as_of"}
        age = (utcnow() - as_of).total_seconds()
        if age > self.freshness_seconds:
            return {**out, "status": "expired", "reason": f"as_of older than {self.freshness_seconds}s"}
        declared = str(body.get("status") or "")
        available = body.get("available")
        if declared not in ("available", "out_of_stock") or not isinstance(available, int):
            return {**out, "status": "unknown", "reason": "erp_invalid_payload"}
        if declared == "out_of_stock" or available <= 0:
            return {**out, "status": "out_of_stock", "reason": None}
        return {**out, "status": "available", "reason": None}


def stock_check(ctx, sku: str, warehouse: str = "NB-01") -> dict:
    s = ctx.settings
    client = ErpClient(s.erp_base_url, s.erp_token, timeout=s.erp_timeout_seconds, freshness_seconds=s.erp_freshness_seconds)
    res = client.get_stock(sku, warehouse)
    res["checked_at"] = iso(utcnow())
    res["freshness_seconds"] = s.erp_freshness_seconds
    res["can_promise_shipment"] = False
    res["requires_confirmation"] = True
    return res
