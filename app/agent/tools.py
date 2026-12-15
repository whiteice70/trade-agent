"""Tool runner: per-turn call budget and repeated-error circuit breaker."""
from __future__ import annotations

from dataclasses import dataclass, field


class ToolError(Exception):
    def __init__(self, code: str, message: str = "", retryable: bool = False):
        super().__init__(message or code)
        self.code = code
        self.retryable = retryable


class ToolRunner:
    """Executes read-only tools with a hard call budget and repeated-error protection."""

    def __init__(self, max_calls: int = 6, max_same_error: int = 2):
        self.max_calls = max(1, int(max_calls))
        self.max_same_error = max(1, int(max_same_error))
        self.calls: list[dict] = []
        self._last_error: str | None = None
        self._same_error_count = 0
        self.stopped_reason: str | None = None

    def run(self, name: str, fn, *args, **kwargs):
        if self.stopped_reason:
            raise ToolError("TOOL_LOOP_STOPPED", f"tools stopped: {self.stopped_reason}")
        if len(self.calls) >= self.max_calls:
            self.stopped_reason = "MAX_TOOL_CALLS"
            raise ToolError("MAX_TOOL_CALLS", "tool call budget exhausted")
        try:
            result = fn(*args, **kwargs)
            self.calls.append({"name": name, "ok": True})
            self._last_error = None
            self._same_error_count = 0
            return result
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None) or type(exc).__name__
            self.calls.append({"name": name, "ok": False, "error": code})
            if code == self._last_error:
                self._same_error_count += 1
            else:
                self._last_error = code
                self._same_error_count = 1
            if self._same_error_count >= self.max_same_error:
                self.stopped_reason = f"TOOL_REPEATED_ERROR:{code}"
            raise ToolError(code, str(exc)) from exc

    @property
    def used(self) -> int:
        return len(self.calls)

    def summary(self) -> dict:
        return {"calls": list(self.calls), "used": self.used, "stopped_reason": self.stopped_reason,
                "max_calls": self.max_calls}
