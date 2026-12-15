"""Small re-export helpers so v2 modules do not reach into v1 internals for request context."""
from __future__ import annotations

from fastapi import Request

from ..api.deps import authenticate, get_ctx, get_visible_conv_ids  # noqa: F401


def client_meta(request: Request) -> dict:
    return {
        "trace_id": getattr(request.state, "trace_id", None),
        "ip": request.client.host if request.client else None,
        "user_agent": request.headers.get("User-Agent"),
    }
