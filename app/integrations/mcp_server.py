"""Read-only MCP server exposing catalog.lookup, stock.read, knowledge.search (+ system.ping).

Security: tenant identity comes ONLY from the signed capability token argument; tool parameters are strictly
typed (the SDK rejects unknown parameters); there is no write/approval/send/pricing tool on this server.
Run: python -m app.integrations.mcp_server (stdio transport).
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from ..config import Settings
from .erp import stock_check
from .mcp_auth import verify_tenant_token

SETTINGS = Settings.from_env()
SECRET = SETTINGS.mcp_tenant_token_secret
ENGINE = create_engine(SETTINGS.resolved_database_url)
SessionLocal = sessionmaker(bind=ENGINE, expire_on_commit=False, future=True)


def _tenant_session(tenant_id: str):
    from contextlib import contextmanager

    @contextmanager
    def cm():
        s = SessionLocal()
        try:
            if s.bind.dialect.name == "postgresql":
                s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    return cm()


def _audit(db, tenant_id: str, action: str, args: dict) -> None:
    from ..services.audit import audit

    audit(db, tenant_id, "mcp-server", action, "tool", action, after={"tool": action, "args": args})


from mcp.server.mcpserver import MCPServer  # noqa: E402

mcp = MCPServer("trade-desk-readonly", instructions="Read-only trade catalog/stock/knowledge tools. Tenant from token.")


@mcp.tool(name="catalog.lookup", description="Look up public product catalog fields for the caller's tenant.")
def catalog_lookup(sku: str, token: str) -> dict:
    from ..models import Product

    tenant_id = verify_tenant_token(SECRET, token)
    with _tenant_session(tenant_id) as db:
        p = (db.query(Product).filter(Product.tenant_id == tenant_id, Product.sku == sku).first())
        _audit(db, tenant_id, "mcp.catalog.lookup", {"sku": sku})
        if p is None:
            return {"found": False, "sku": sku}
        return {"found": True, "sku": p.sku, "name": p.name, "unit": p.unit, "moq": p.moq, "currency": p.currency,
                "packaging": p.packaging or {}, "spec": p.spec or {}, "read_only": True}


@mcp.tool(name="stock.read", description="Read-only ERP stock reading (never a reservation or delivery promise).")
def stock_read(sku: str, warehouse: str = "NB-01", token: str = "") -> dict:
    tenant_id = verify_tenant_token(SECRET, token)
    ctx = SimpleNamespace(settings=SETTINGS)
    res = stock_check(ctx, sku, warehouse)
    with _tenant_session(tenant_id) as db:
        _audit(db, tenant_id, "mcp.stock.read", {"sku": sku, "warehouse": warehouse, "status": res["status"]})
    return res


@mcp.tool(name="knowledge.search", description="Hybrid retrieval (public documents only) with citations.")
def knowledge_search(query: str, sku: str | None = None, language: str | None = None, token: str = "") -> dict:
    from .retrieval import hybrid_search

    tenant_id = verify_tenant_token(SECRET, token)
    ctx = SimpleNamespace(settings=SETTINGS)
    with _tenant_session(tenant_id) as db:
        out = hybrid_search(ctx, db, tenant_id, query, sku=sku, language=language, allow_internal=False)
        _audit(db, tenant_id, "mcp.knowledge.search", {"query_len": len(query), "sku": sku, "hits": len(out["chunks"])})
    return {"citations": out["citations"], "debug": out["debug"]}


@mcp.tool(name="system.ping", description="Contract-test helper: returns after an optional delay (timeout tests).")
def system_ping(delay_ms: int = 0, token: str = "") -> dict:
    tenant_id = verify_tenant_token(SECRET, token)
    if delay_ms > 0:
        import time as _time

        _time.sleep(min(delay_ms, 5000) / 1000.0)
    with _tenant_session(tenant_id) as db:
        _audit(db, tenant_id, "mcp.system.ping", {"delay_ms": delay_ms})
    return {"ok": True, "tenant_ref": tenant_id[:8]}


if __name__ == "__main__":
    mcp.run(transport="stdio")
