"""Local read-only ERP stock protocol double (NOT a real ERP). Contract fields mirror the ERP adapter."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

TOKEN = os.environ.get("ERP_STUB_TOKEN", "erp-stub-token-1234567890")
STATE = {"mode": "ok", "calls": 0}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


app = FastAPI(title="ERP read-only protocol double", docs_url=None, redoc_url=None)


@app.get("/health/live")
def live():
    return {"ok": True, "service": "erp-stub"}


@app.post("/_admin/mode")
async def set_mode(request: Request):
    body = await request.json()
    STATE["mode"] = body.get("mode", "ok")
    return {"ok": True, "mode": STATE["mode"]}


@app.get("/_admin/state")
def state():
    return STATE


@app.get("/erp/v1/stock")
async def stock(request: Request, sku: str = "", warehouse: str = "NB-01"):
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    STATE["calls"] += 1
    mode = STATE["mode"]
    now = datetime.now(timezone.utc)
    if mode == "timeout":
        await asyncio.sleep(3.0)
    if mode == "error":
        return JSONResponse({"error": "erp_unavailable"}, status_code=503)
    if mode == "fault":
        return JSONResponse({"error": "erp_internal"}, status_code=500)
    as_of = now - timedelta(hours=3) if mode == "stale" else now
    available = 0 if mode == "zero" else 600
    status = "available" if available > 0 else "out_of_stock"
    return {
        "sku": sku, "warehouse": warehouse, "available": available, "reserved": 50, "unit": "pcs",
        "as_of": _iso(as_of), "source_ref": f"erp-{warehouse}-{sku}-{int(now.timestamp())}", "status": status,
        "sample_data": True,
    }
