"""Read-only tool facade: uses the local MCP server when enabled, otherwise controlled in-process functions.

Exposes only catalog.lookup / stock.read / knowledge.search. Never approval, pricing, delete or send tools.
"""
from __future__ import annotations

from ..db import tenant_scope
from ..agent.tools import ToolError
from ..integrations.erp import stock_check
from ..integrations.mcp_client import call_mcp_tool
from ..integrations.retrieval import hybrid_search
from ..models import Product
from ..services.audit import audit


class ReadOnlyTools:
    def __init__(self, ctx, tenant_id: str, *, trace_id: str | None = None):
        self.ctx = ctx
        self.tenant_id = tenant_id
        self.trace_id = trace_id

    @property
    def via_mcp(self) -> bool:
        return bool(self.ctx.settings.enable_mcp_readonly)

    def _audit_internal(self, db, action: str, detail: dict):
        audit(db, self.tenant_id, "system", action, "tool", action.removeprefix("tool."), after=detail,
              trace_id=self.trace_id)

    def _call_mcp(self, name: str, args: dict):
        try:
            out = call_mcp_tool(self.ctx.settings, name, args, self.tenant_id)
            return out
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ToolError("MCP_ERROR", str(exc)[:200]) from exc

    def catalog_lookup(self, sku: str) -> dict:
        if self.via_mcp:
            return self._call_mcp("catalog.lookup", {"sku": sku})
        with tenant_scope(self.tenant_id):
            with self.ctx.db.tx(tenant_id=self.tenant_id) as db:
                p = db.query(Product).filter(Product.tenant_id == self.tenant_id, Product.sku == sku).first()
                self._audit_internal(db, "tool.catalog_lookup", {"sku": sku, "via": "internal", "found": p is not None})
                if p is None:
                    return {"found": False, "sku": sku}
                return {"found": True, "sku": p.sku, "name": p.name, "unit": p.unit, "moq": p.moq,
                        "currency": p.currency, "packaging": p.packaging or {}, "spec": p.spec or {},
                        "read_only": True, "via": "internal"}

    def stock_read(self, sku: str, warehouse: str = "NB-01") -> dict:
        if self.via_mcp:
            return self._call_mcp("stock.read", {"sku": sku, "warehouse": warehouse})
        res = stock_check(self.ctx, sku, warehouse)
        with tenant_scope(self.tenant_id):
            with self.ctx.db.tx(tenant_id=self.tenant_id) as db:
                self._audit_internal(db, "tool.stock_read", {"sku": sku, "warehouse": warehouse, "status": res["status"],
                                                             "via": "internal"})
        res["via"] = "internal"
        return res

    def knowledge_search(self, query: str, sku: str | None = None, language: str | None = None) -> dict:
        if self.via_mcp:
            return self._call_mcp("knowledge.search", {"query": query, "sku": sku, "language": language})
        with tenant_scope(self.tenant_id):
            with self.ctx.db.session() as db:
                out = hybrid_search(self.ctx, db, self.tenant_id, query, sku=sku, language=language, allow_internal=False)
                self._audit_internal(db, "tool.knowledge_search", {"sku": sku, "hits": len(out["chunks"]), "via": "internal"})
                db.commit()
        out["citations"] = out.get("citations", [])
        return out
