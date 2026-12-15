"""Prometheus metrics with strictly low-cardinality labels (service, env, action, status). No tenant ids, no bodies."""
from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from ..config import Settings

REGISTRY = CollectorRegistry()
_SERVICE = Gauge("trade_info", "Static build/environment info (value always 1)", ["service", "env", "version"], registry=REGISTRY)
HTTP_REQUESTS = Counter("trade_http_requests_total", "HTTP requests", ["service", "env", "method", "route_group", "status"], registry=REGISTRY)
HTTP_DURATION = Histogram("trade_http_request_duration_seconds", "HTTP latency", ["service", "env", "route_group"],
                          buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5), registry=REGISTRY)
INBOUND_RECEIVED = Counter("trade_inbound_received_total", "Inbound messages accepted", ["service", "env", "duplicate"], registry=REGISTRY)
INBOUND_TO_ACTION = Histogram("trade_inbound_to_next_action_seconds", "Inbound accepted to visible next action (processing latency)",
                              ["service", "env"], buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 15, 30), registry=REGISTRY)
JOBS_TOTAL = Counter("trade_jobs_total", "Jobs executed", ["service", "env", "kind", "result"], registry=REGISTRY)
DELIVERIES_TOTAL = Counter("trade_deliveries_total", "Delivery state transitions", ["service", "env", "action", "status"], registry=REGISTRY)
OUTBOUND_BLOCKED = Counter("trade_outbound_blocked_total", "Outbound blocked before submit", ["service", "env", "reason"], registry=REGISTRY)
ALERTS = Gauge("trade_alerts_active", "Active alert conditions (0/1)", ["service", "env", "alert"], registry=REGISTRY)
_STATE = {"initialized": False, "settings": None}


def init_metrics(settings: Settings) -> None:
    if not settings.metrics_enabled:
        return
    _STATE["settings"] = settings
    if not _STATE["initialized"]:
        _SERVICE.labels(service="trade-agent", env=settings.app_env, version=settings.release_version).set(1)
        _STATE["initialized"] = True


def _ctx():
    s = _STATE["settings"]
    if s is None or not s.metrics_enabled:
        return None
    return {"service": "trade-agent", "env": s.app_env}


def route_group(path: str) -> str:
    """Collapse ids to keep label cardinality bounded."""
    parts = [p for p in path.split("/") if p]
    out = []
    for i, p in enumerate(parts):
        if len(p) >= 16 and any(ch.isdigit() for ch in p) or p.startswith(("tr_", "gr_", "mig_", "run_")):
            out.append("{id}")
        elif p in ("v1", "v2", "api", "auth", "oidc"):
            out.append(p)
        elif i < 3:
            out.append(p)
        else:
            out.append(p)
    return "/" + "/".join(out[:6])


def observe_http(method: str, path: str, status: int, duration_seconds: float) -> None:
    c = _ctx()
    if c is None:
        return
    grp = route_group(path)
    HTTP_REQUESTS.labels(**c, method=method, route_group=grp, status=str(status)).inc()
    HTTP_DURATION.labels(**c, route_group=grp).observe(max(0.0, duration_seconds))


def observe_inbound(duplicate: bool) -> None:
    c = _ctx()
    if c is not None:
        INBOUND_RECEIVED.labels(**c, duplicate="true" if duplicate else "false").inc()


def observe_inbound_to_next_action(seconds: float) -> None:
    c = _ctx()
    if c is not None:
        INBOUND_TO_ACTION.labels(**c).observe(max(0.0, seconds))


def observe_job(kind: str, result: str) -> None:
    c = _ctx()
    if c is not None:
        JOBS_TOTAL.labels(**c, kind=kind[:30], result=result[:30]).inc()


def observe_delivery(action: str, status: str) -> None:
    c = _ctx()
    if c is not None:
        DELIVERIES_TOTAL.labels(**c, action=action, status=status).inc()


def observe_blocked(reason: str) -> None:
    c = _ctx()
    if c is not None:
        OUTBOUND_BLOCKED.labels(**c, reason=reason[:40]).inc()


def set_alert(name: str, active: bool) -> None:
    c = _ctx()
    if c is not None:
        ALERTS.labels(**c, alert=name).set(1 if active else 0)


def render_latest() -> bytes:
    return generate_latest(REGISTRY)
