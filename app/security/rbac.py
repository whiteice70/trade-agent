"""Role and resource-ownership checks for v2 endpoints (admin has no default customer-content access)."""
from __future__ import annotations

from ..errors import ForbiddenError

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "salesperson": {
        "conversations:read", "conversations:respond", "conversations:takeover", "quotes:write",
        "confirmations:create", "exports:own", "playbooks:submit", "metrics:read",
    },
    "manager": {
        "conversations:read", "conversations:respond", "conversations:takeover", "quotes:write",
        "quotes:approve", "confirmations:create", "confirmations:decide", "handoffs:manage",
        "exports:tenant", "playbooks:submit", "playbooks:review", "metrics:read", "evidence:read",
        "audit:read", "knowledge:read",
    },
    "knowledge_editor": {
        "knowledge:read", "knowledge:write", "knowledge:publish", "playbooks:submit",
        "playbooks:review", "playbooks:publish", "metrics:read", "evidence:read", "audit:read",
    },
    "tenant_admin": {
        "tenant:admin", "members:manage", "channels:manage", "channels:sync", "outbound:pause",
        "outbound:resume", "audit:read", "metrics:read", "exports:admin", "deliveries:reconcile",
        "evidence:read",
    },
}

# tenant_admin / knowledge_editor deliberately have no "conversations:read" / "quotes:*" permissions.
VERIFIER_ONLY = {"confirmations:decide"}


def permissions_for(role: str) -> list[str]:
    return sorted(ROLE_PERMISSIONS.get(role, set()))


def has_permission(role: str, perm: str) -> bool:
    return perm in ROLE_PERMISSIONS.get(role, set())


def require_permission(role: str, perm: str, message: str | None = None) -> None:
    if not has_permission(role, perm):
        raise ForbiddenError(message or f"当前角色无权执行 {perm}", code="ROLE_FORBIDDEN", next_action="none")
