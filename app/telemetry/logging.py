"""Structured JSON runtime logs. Never contains message bodies, emails, phones or secrets."""
from __future__ import annotations

import contextvars
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

_ALLOWED_FIELDS = {
    "timestamp", "level", "trace_id", "tenant_ref", "conversation_ref", "run_id", "job_id", "step", "duration_ms",
    "result", "reason_code", "retry_count", "provider", "usage_id", "policy_version", "worker_id", "processed",
    "method", "path", "status_code", "error_code", "model_mode",
}
_FORBIDDEN_KEYS = {"body", "content", "api_key", "authorization", "password", "token", "email", "phone", "prompt"}

_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
_LOG_PATH: Path | None = None


def configure_logging(log_dir: Path) -> Path:
    global _LOG_PATH
    log_dir.mkdir(parents=True, exist_ok=True)
    _LOG_PATH = log_dir / "app.jsonl"
    return _LOG_PATH


def log_path() -> Path | None:
    return _LOG_PATH


def new_trace_id() -> str:
    return "tr_" + uuid.uuid4().hex[:20]


def set_trace_id(trace_id: str | None):
    return _trace_id.set(trace_id)


def get_trace_id() -> str | None:
    return _trace_id.get()


def log_event(level: str = "INFO", **fields) -> dict:
    rec: dict = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "level": level.upper(),
        "trace_id": fields.pop("trace_id", None) or _trace_id.get(),
    }
    for k, v in fields.items():
        if k in _ALLOWED_FIELDS and k not in _FORBIDDEN_KEYS and k != "trace_id":
            if isinstance(v, (str, int, float, bool)) or v is None:
                rec[k] = v
            else:
                rec[k] = str(v)[:120]
    if _LOG_PATH is not None:
        try:
            _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with _LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return rec


def read_logs(trace_id: str | None = None, limit: int = 200) -> list[dict]:
    if _LOG_PATH is None or not _LOG_PATH.exists():
        return []
    out = []
    with _LOG_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if trace_id and rec.get("trace_id") != trace_id:
                continue
            out.append(rec)
    return out[-limit:]
