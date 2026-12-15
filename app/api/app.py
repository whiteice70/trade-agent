"""FastAPI application factory: middleware (trace id), unified errors, API + web UI."""
from __future__ import annotations

import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..config import Settings
from ..context import AppContext
from ..errors import AppError
from ..telemetry.logging import configure_logging, log_event, new_trace_id, set_trace_id
from .routes import router

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def create_app(settings: Settings | None = None, ctx: AppContext | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    ctx = ctx or AppContext(settings)
    configure_logging(settings.log_dir)
    app = FastAPI(title="TradeDesk Agent", version="1.0.0", docs_url="/api/docs", openapi_url="/api/openapi.json",
                  redoc_url=None)
    app.state.ctx = ctx
    app.state.settings = settings

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):
        trace_id = request.headers.get("X-Trace-Id") or new_trace_id()
        set_trace_id(trace_id)
        request.state.trace_id = trace_id
        t0 = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001
            duration_ms = int((time.perf_counter() - t0) * 1000)
            log_event(level="ERROR", trace_id=trace_id, step="http", method=request.method,
                      path=request.url.path, status_code=500, duration_ms=duration_ms,
                      result="error", error_code=type(exc).__name__)
            response = JSONResponse(status_code=500, content={
                "code": "INTERNAL_ERROR", "message": "服务内部错误，请按 trace_id 排查。",
                "retryable": False, "next_action": "check_trace", "trace_id": trace_id,
            })
        duration_ms = int((time.perf_counter() - t0) * 1000)
        response.headers["X-Trace-Id"] = trace_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            log_event(level="INFO", trace_id=trace_id, step="http", method=request.method,
                      path=request.url.path, status_code=response.status_code, duration_ms=duration_ms,
                      result="ok" if response.status_code < 400 else "client_error" if response.status_code < 500 else "server_error",
                      provider=settings.model_mode)
        set_trace_id(None)
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        return JSONResponse(status_code=exc.status, content=exc.to_dict(getattr(request.state, "trace_id", None)))

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content={
            "code": "INVALID_REQUEST", "message": "请求格式无效", "retryable": False, "next_action": "fix_request",
            "trace_id": getattr(request.state, "trace_id", None),
            "details": [{"loc": list(e.get("loc", [])), "msg": e.get("msg")} for e in exc.errors()][:10],
        })

    @app.exception_handler(StarletteHTTPException)
    async def http_exc_handler(request: Request, exc: StarletteHTTPException):
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 401: "UNAUTHENTICATED", 403: "FORBIDDEN"}.get(
            exc.status_code, "HTTP_ERROR")
        msg = {404: "资源不存在", 405: "请求方法不允许"}.get(exc.status_code, str(exc.detail))
        return JSONResponse(status_code=exc.status_code, content={
            "code": code, "message": msg, "retryable": False, "next_action": "none",
            "trace_id": getattr(request.state, "trace_id", None),
        })

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception):
        return JSONResponse(status_code=500, content={
            "code": "INTERNAL_ERROR", "message": "服务内部错误，请按 trace_id 排查。", "retryable": False,
            "next_action": "check_trace", "trace_id": getattr(request.state, "trace_id", None),
        })

    app.include_router(router)

    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    static_dir = WEB_DIR / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return templates.TemplateResponse(request, "index.html", {
            "app_env": settings.app_env, "demo": settings.is_demo, "model_mode": settings.model_mode,
            "channel_mode": settings.channel_mode, "approval_required": settings.approval_required,
        })

    return app
