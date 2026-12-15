"""Application error types mapped to the unified JSON error contract."""
from __future__ import annotations

from typing import Any


class AppError(Exception):
    status = 400
    code = "BAD_REQUEST"
    retryable = False
    next_action = "none"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        retryable: bool | None = None,
        next_action: str | None = None,
        details: Any = None,
    ):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        if retryable is not None:
            self.retryable = retryable
        if next_action is not None:
            self.next_action = next_action
        self.details = details

    def to_dict(self, trace_id: str | None = None) -> dict:
        d = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "next_action": self.next_action,
            "trace_id": trace_id,
        }
        if self.details is not None:
            d["details"] = self.details
        return d


class AuthError(AppError):
    status = 401
    code = "UNAUTHENTICATED"
    next_action = "login"


class ForbiddenError(AppError):
    status = 403
    code = "FORBIDDEN"
    next_action = "none"


class NotFoundError(AppError):
    status = 404
    code = "NOT_FOUND"
    next_action = "reload_list"


class ConflictError(AppError):
    status = 409
    code = "CONFLICT"
    next_action = "reload"


class StaleVersionError(ConflictError):
    code = "STALE_VERSION"
    next_action = "reload_conversation"


class PreconditionError(AppError):
    status = 422
    code = "PRECONDITION_FAILED"
    next_action = "review_blockers"


class QuotaError(AppError):
    status = 429
    code = "QUOTA_EXCEEDED"
    retryable = True
    next_action = "wait"


class UnavailableError(AppError):
    status = 503
    code = "TEMPORARILY_UNAVAILABLE"
    retryable = True
    next_action = "retry_later"
