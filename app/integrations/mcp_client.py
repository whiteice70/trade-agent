"""MCP read-only client: spawns the stdio server, enforces timeouts and parses structured tool results.

The model never sees a write/approval/send tool. When ENABLE_MCP_READONLY=false the caller falls back to the
same read-only functions executed in-process (ReadOnlyTools).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

from ..agent.tools import ToolError
from .mcp_auth import make_tenant_token


ALLOWED_TOOLS = {
    "catalog.lookup": {"sku"},
    "stock.read": {"sku", "warehouse"},
    "knowledge.search": {"query", "sku", "language"},
    "system.ping": {"delay_ms"},
}


def validate_arguments(name: str, arguments: dict) -> None:
    """Strict allowlist on the bridge: unknown tools and unknown/extra parameters are rejected."""
    if name not in ALLOWED_TOOLS:
        raise ToolError("MCP_TOOL_NOT_ALLOWED", f"tool {name} is not exposed (read-only whitelist)")
    extra = set((arguments or {}).keys()) - ALLOWED_TOOLS[name]
    if extra:
        raise ToolError("MCP_UNKNOWN_PARAM", f"unknown parameter(s) for {name}: {sorted(extra)}")


def _has_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    inner = getattr(exc, "exceptions", None)
    if inner:
        return any(_has_timeout(e) for e in inner)
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    return bool(cause and _has_timeout(cause))


def _server_env(settings) -> dict:
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(settings.base_dir),
        "PYTHONIOENCODING": "utf-8",
        "APP_ENV": "test",
        "CLOCK_MODE": "system",
        "MODEL_MODE": "rules",
        "DATABASE_URL": settings.resolved_database_url,
        "DATABASE_ADMIN_URL": settings.admin_database_url,
        "MCP_TENANT_TOKEN_SECRET": settings.mcp_tenant_token_secret,
        "ENABLE_VECTOR_SEARCH": "true" if settings.enable_vector_search else "false",
        "ERP_BASE_URL": settings.erp_base_url,
        "ERP_TOKEN": settings.erp_token,
        "ERP_FRESHNESS_SECONDS": str(settings.erp_freshness_seconds),
        "ERP_TIMEOUT_SECONDS": str(settings.erp_timeout_seconds),
    })
    # never leak unrelated credentials from the parent environment into the tool process
    for k in ("MODEL_API_KEY", "GRAPH_MAIL_TOKEN", "OIDC_CLIENT_SECRET"):
        env.pop(k, None)
    return env


async def _call_async(settings, name: str, arguments: dict, tenant_id: str, timeout: float,
                      token_override: str | None = None):
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    token = token_override or make_tenant_token(settings.mcp_tenant_token_secret, tenant_id)
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.integrations.mcp_server"],
                                   env=_server_env(settings), cwd=str(settings.base_dir))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await asyncio.wait_for(session.call_tool(name, {**arguments, "token": token}), timeout=timeout)
    if getattr(res, "isError", False) or getattr(res, "is_error", False):
        text = " ".join(getattr(c, "text", "") for c in (getattr(res, "content", None) or []))
        raise ToolError("MCP_TOOL_ERROR", text[:300] or "tool returned an error")
    structured = getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)
    if structured:
        return structured.get("result", structured) if isinstance(structured, dict) else structured
    for c in getattr(res, "content", None) or []:
        txt = getattr(c, "text", None)
        if txt:
            try:
                return json.loads(txt)
            except Exception:  # noqa: BLE001
                return {"text": txt}
    return {}


def call_mcp_tool(settings, name: str, arguments: dict, tenant_id: str, timeout: float | None = None,
                  token_override: str | None = None):
    if not settings.mcp_tenant_token_secret:
        raise ToolError("MCP_NOT_CONFIGURED", "MCP_TENANT_TOKEN_SECRET is required for the read-only MCP bridge")
    validate_arguments(name, arguments)
    t = timeout if timeout is not None else settings.mcp_call_timeout_seconds
    try:
        return asyncio.run(_call_async(settings, name, arguments, tenant_id, t, token_override=token_override))
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        if _has_timeout(exc):
            raise ToolError("MCP_TIMEOUT", f"MCP tool {name} exceeded {t}s") from exc
        raise ToolError("MCP_UNAVAILABLE", f"{type(exc).__name__}: {str(exc)[:200]}") from exc
