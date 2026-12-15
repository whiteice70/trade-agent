"""OpenTelemetry tracing setup. Spans carry ids/status/latency only - never customer text, emails or secrets.

If TRACING_ENABLED=true and OTLP_ENDPOINT is set, spans are exported over OTLP/HTTP. Regardless, a bounded
in-memory ring buffer records attribute keys so redaction can be verified in tests (no bodies are ever recorded).
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from ..config import Settings

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"provider": None, "tracer": None, "buffer": [], "max": 500, "enabled": False}


class _BufferExporter:
    def __init__(self, maxlen: int = 500):
        self.maxlen = maxlen

    def export(self, spans):
        for sp in spans:
            _STATE["buffer"].append({"name": sp.name, "attributes": dict(sp.attributes or {}),
                                     "trace_id": format(sp.context.trace_id, "032x") if sp.context else None,
                                     "status": str(sp.status.status_code) if sp.status else None,
                                     "duration_ms": round((sp.end_time - sp.start_time) / 1e6, 2) if sp.end_time and sp.start_time else None})
        if len(_STATE["buffer"]) > self.maxlen:
            _STATE["buffer"] = _STATE["buffer"][-self.maxlen:]
        return 0

    def shutdown(self):
        return None

    def force_flush(self, timeout_millis: int = 30000):
        return True


def configure_tracing(settings: Settings) -> None:
    global _STATE
    with _LOCK:
        if _STATE.get("provider") is not None and _STATE.get("settings") is settings:
            return
        if not settings.tracing_enabled:
            _STATE.update({"provider": None, "tracer": None, "buffer": [], "enabled": False, "settings": settings})
            return
        prov = TracerProvider(resource=Resource.create({"service.name": "trade-agent", "deployment.environment": settings.app_env,
                                                          "service.version": settings.release_version}))
        prov.add_span_processor(SimpleSpanProcessor(_BufferExporter(_STATE["max"])))
        if settings.otlp_endpoint:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                prov.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=settings.otlp_endpoint, timeout=3)))
            except Exception:  # noqa: BLE001 - exporter failure must never block business work
                pass
        _STATE.update({"provider": prov, "tracer": prov.get_tracer("trade-agent"), "buffer": [], "enabled": True,
                       "settings": settings})
        trace.set_tracer_provider(prov)


def span_attrs_sanitizer(attrs: dict) -> dict:
    """Allow only low-risk primitive attributes; drop anything that looks like free text or a secret."""
    safe = {}
    for k, v in (attrs or {}).items():
        key = str(k)
        if key.lower() in ("body", "content", "email", "prompt", "subject", "text", "to", "message"):
            continue
        if isinstance(v, (int, float, bool)) or v is None:
            safe[key] = v
        elif isinstance(v, str) and len(v) <= 80 and "@" not in v and "\n" not in v and any(t in key.lower() for t in ("id", "kind", "status", "result", "stage", "action", "version", "mode", "code", "method", "route", "tenant_ref", "provider")):
            safe[key] = v
    return safe


@contextmanager
def span(name: str, **attrs):
    tracer = _STATE.get("tracer")
    if tracer is None or not _STATE.get("enabled"):
        yield None
        return
    safe = span_attrs_sanitizer(attrs)
    with tracer.start_as_current_span(name, attributes=safe) as sp:
        try:
            yield sp
        except Exception as exc:  # noqa: BLE001
            try:
                sp.set_attribute("error.type", type(exc).__name__)
            except Exception:  # noqa: BLE001
                pass
            raise


def recorded_spans() -> list[dict]:
    return list(_STATE.get("buffer") or [])
