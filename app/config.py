"""Application settings loaded from environment variables / secret files only.

Secrets are read from env or ``*_FILE`` mounts; they are never echoed to the web UI, logs or replay files.
v2 adds production-grade switches (OIDC, broker, outbound, channel, observability) while keeping the
v1 defaults so existing tests keep working unchanged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

WEAK_SECRETS = {"", "changeme", "change-me", "dev", "test", "secret", "password", "trade_app_dev_password"}
PROD_ENVS = {"production", "prod"}


class ConfigError(RuntimeError):
    pass


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return int(v)


def _env_float(name: str, default: float) -> float:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return float(v)


def _env_str(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    if v is not None:
        return v
    file_var = os.environ.get(name + "_FILE")
    if file_var:
        p = Path(file_var)
        if p.exists():
            return p.read_text(encoding="utf-8").strip()
    return default


def _load_dotenv() -> None:
    """Tiny .env loader (does not override real environment variables)."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


@dataclass
class Settings:
    # ---- v1 core ----
    app_env: str = "demo"
    app_host: str = "127.0.0.1"
    app_port: int = 8080
    database_url: str = "sqlite:///./var/demo.sqlite3"
    database_admin_url: str = ""
    model_mode: str = "rules"
    model_base_url: str = ""
    model_name: str = ""
    model_api_key: str = ""
    external_calls_enabled: bool = False
    channel_mode: str = "local_sink"
    approval_required: bool = True
    clock_mode: str = "demo"
    model_timeout_seconds: int = 15
    max_model_calls_per_turn: int = 3
    max_tool_calls_per_turn: int = 6
    max_external_cost_usd_per_day: float = 0.0
    log_body: bool = False
    model_pricing_file: str = "config/model_pricing.json"
    replay_file: str = "fixtures/model_replays.json"
    base_dir: Path = field(default_factory=lambda: BASE_DIR)
    var_dir_override: Path | None = None

    # ---- v2 identity ----
    demo_routes_enabled: bool = True
    auth_mode: str = "demo"  # demo | oidc
    oidc_issuer: str = ""
    oidc_provider_url: str = ""  # browser-facing authorize/logout base (defaults to issuer)
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = "http://127.0.0.1:8080/auth/oidc/callback"
    oidc_scopes: str = "openid profile email"
    oidc_jwks_cache_seconds: int = 300
    session_ttl_seconds: int = 8 * 3600
    session_rotate_seconds: int = 1800
    oidc_jit_provisioning: bool = True
    oidc_allowed_domains: str = "demo.example"
    cookie_secure: bool = False
    cookie_domain: str = ""
    csrf_header: str = "X-CSRF-Token"
    cors_origins: str = ""

    # ---- v2 queue/workers ----
    broker_url: str = ""
    celery_task_soft_time_limit: int = 60
    celery_task_time_limit: int = 90
    worker_lease_seconds: int = 60
    worker_heartbeat_seconds: int = 10
    dispatcher_batch_size: int = 20
    dispatcher_poll_seconds: float = 1.0
    queue_inbound_concurrency: int = 4
    queue_agent_concurrency: int = 4

    # ---- v2 outbound / channel ----
    outbound_enabled: bool = False
    outbound_mode: str = "sink"  # sink | graph
    require_human_approval: bool = True
    followup_anchor: str = "sent"  # sent | delivered
    outbound_recipient_allowlist: str = ""
    outbound_send_window_start: int = 9
    outbound_send_window_end: int = 17
    graph_mail_base_url: str = ""
    graph_mail_token: str = ""
    graph_mail_mailbox: str = ""
    graph_mail_sent_folder: str = "sentitems"
    graph_mail_inbox_folder: str = "inbox"
    graph_mail_webhook_secret: str = ""
    graph_delta_page_size: int = 50
    graph_reconcile_lookback_minutes: int = 1440
    cursor_encryption_key: str = ""
    attachment_max_bytes: int = 5 * 1024 * 1024
    attachment_allowed_types: str = "pdf,txt,csv,png,jpg,docx,xlsx"
    erp_base_url: str = ""
    erp_token: str = ""
    erp_freshness_seconds: int = 300
    erp_timeout_seconds: float = 3.0
    fault_inject_after_send: bool = False

    # ---- v2 agent / retrieval ----
    allow_external_model: bool = False
    enable_mcp_readonly: bool = False
    mcp_call_timeout_seconds: float = 5.0
    mcp_tenant_token_secret: str = ""
    enable_vector_search: bool = True
    embedding_model: str = "local-hash-v1"
    embedding_dim: int = 384
    rag_rrf_k: int = 60
    rag_top_each: int = 20
    rag_top_k: int = 3
    langgraph_enabled: bool = True
    graph_version: str = "graph-v2"
    model_router_config: str = "config/model_router.json"

    # ---- v2 observability ----
    tracing_enabled: bool = False
    otlp_endpoint: str = ""
    metrics_enabled: bool = True
    log_level: str = "INFO"
    trace_content: bool = False
    langfuse_enabled: bool = False
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    alert_webhook_url: str = ""
    metrics_window_hours: int = 24

    # ---- v2 deployment ----
    instance_id: str = "local"
    release_version: str = "v2-dev"
    event_retention_seconds: int = 86400
    sse_poll_seconds: float = 0.5
    sse_heartbeat_seconds: float = 15.0

    @property
    def is_demo(self) -> bool:
        return self.app_env in {"demo", "test"}

    @property
    def is_production(self) -> bool:
        return self.app_env in PROD_ENVS

    @property
    def allowlist(self) -> set[str]:
        return {x.strip().lower() for x in self.outbound_recipient_allowlist.split(",") if x.strip()}

    @property
    def db_path(self) -> Path | None:
        """Absolute sqlite path (None for non-sqlite URLs)."""
        url = self.database_url
        if not url.startswith("sqlite"):
            return None
        raw = url.split("///", 1)[1] if "///" in url else url.split("//", 1)[1]
        if raw == ":memory:":
            return None
        p = Path(raw)
        if not p.is_absolute():
            p = (self.base_dir / p).resolve()
        return p

    @property
    def resolved_database_url(self) -> str:
        if self.database_url.startswith("sqlite") and self.db_path is not None:
            return "sqlite:///" + self.db_path.as_posix()
        return self.database_url

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgresql") or self.database_url.startswith("postgres://")

    @property
    def admin_database_url(self) -> str:
        """Migration/seed role URL (owner); falls back to the runtime URL when not separated."""
        return self.database_admin_url or self.resolved_database_url

    @property
    def var_dir(self) -> Path:
        if self.var_dir_override is not None:
            return Path(self.var_dir_override)
        return self.base_dir / "var"

    @property
    def log_dir(self) -> Path:
        return self.var_dir / "logs"

    def validate_environment(self) -> None:
        """Startup safety checks. Production refuses demo routes, dev credentials and unsafe outbound."""
        if self.app_env not in {"demo", "test", "production", "prod", "staging"}:
            raise ConfigError(f"Unknown APP_ENV: {self.app_env}")
        if self.clock_mode not in {"demo", "system"}:
            raise ConfigError(f"Unsupported CLOCK_MODE: {self.clock_mode}")
        if self.model_mode not in {"rules", "replay", "live"}:
            raise ConfigError(f"Unsupported MODEL_MODE: {self.model_mode}")
        if self.auth_mode not in {"demo", "oidc"}:
            raise ConfigError(f"Unsupported AUTH_MODE: {self.auth_mode}")
        if self.outbound_mode not in {"sink", "graph"}:
            raise ConfigError(f"Unsupported OUTBOUND_MODE: {self.outbound_mode}")
        if self.followup_anchor not in {"sent", "delivered"}:
            raise ConfigError("FOLLOWUP_ANCHOR must be sent or delivered")

        if self.app_env in {"demo", "test"}:
            return

        # ---- staging / production hard rules ----
        problems: list[str] = []
        if self.app_env == "staging":
            if self.clock_mode == "demo":
                problems.append("CLOCK_MODE=demo is not allowed in staging")
            if self.demo_routes_enabled:
                problems.append("DEMO_ROUTES_ENABLED=true is not allowed in staging")
            if self.auth_mode != "oidc":
                problems.append("AUTH_MODE must be oidc in staging")
        if self.is_production:
            if self.clock_mode == "demo":
                problems.append("CLOCK_MODE=demo is not allowed in production")
            if self.demo_routes_enabled:
                problems.append("DEMO_ROUTES_ENABLED=true is not allowed in production")
            if self.auth_mode != "oidc":
                problems.append("AUTH_MODE must be oidc in production")
            if not self.is_postgres:
                problems.append("DATABASE_URL must point to PostgreSQL in production")
            if not self.oidc_issuer or not self.oidc_client_id or not self.oidc_client_secret:
                problems.append("OIDC_ISSUER / OIDC_CLIENT_ID / OIDC_CLIENT_SECRET are required")
            for key_field in ("oidc_client_secret", "mcp_tenant_token_secret", "cursor_encryption_key"):
                val = getattr(self, key_field)
                if val and (val.strip().lower() in WEAK_SECRETS or len(val) < 16):
                    problems.append(f"{key_field} uses a weak/default value")
            if "trade_app_dev_password" in self.database_url:
                problems.append("database URL uses the local development password")
            if self.model_mode == "live" and self.model_api_key and (
                    self.model_api_key.strip().lower() in WEAK_SECRETS or len(self.model_api_key) < 12):
                problems.append("MODEL_API_KEY uses a weak/default value")
        if self.outbound_enabled:
            if not self.require_human_approval:
                problems.append("OUTBOUND_ENABLED requires REQUIRE_HUMAN_APPROVAL=true (no auto external sending)")
            if self.outbound_mode != "graph":
                problems.append("OUTBOUND_ENABLED in staging/production requires OUTBOUND_MODE=graph")
            if not self.allowlist:
                problems.append("OUTBOUND_ENABLED requires OUTBOUND_RECIPIENT_ALLOWLIST (controlled recipients only)")
            if not self.outbound_recipient_allowlist.strip() or "*" in self.allowlist:
                problems.append("OUTBOUND_RECIPIENT_ALLOWLIST must not be a wildcard")
        if self.model_mode == "live":
            if not self.allow_external_model:
                problems.append("MODEL_MODE=live requires ALLOW_EXTERNAL_MODEL=true")
            if self.max_external_cost_usd_per_day <= 0:
                problems.append("MODEL_MODE=live requires a positive MAX_EXTERNAL_COST_USD_PER_DAY")
        if self.enable_mcp_readonly and not self.mcp_tenant_token_secret:
            problems.append("ENABLE_MCP_READONLY=true requires MCP_TENANT_TOKEN_SECRET")
        if problems:
            raise ConfigError("Unsafe configuration: " + "; ".join(problems))

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> "Settings":
        _load_dotenv()
        app_env = os.environ.get("APP_ENV", "demo").strip().lower()
        is_local = app_env in {"demo", "test"}
        s = cls(
            app_env=app_env,
            app_host=os.environ.get("APP_HOST", "127.0.0.1"),
            app_port=_env_int("APP_PORT", 8080),
            database_url=_env_str("DATABASE_URL", "sqlite:///./var/demo.sqlite3"),
            database_admin_url=_env_str("DATABASE_ADMIN_URL", ""),
            model_mode=os.environ.get("MODEL_MODE", "rules").strip().lower(),
            model_base_url=_env_str("MODEL_BASE_URL", ""),
            model_name=_env_str("MODEL_NAME", ""),
            model_api_key=_env_str("MODEL_API_KEY", ""),
            external_calls_enabled=_env_bool("EXTERNAL_CALLS_ENABLED", False),
            channel_mode=os.environ.get("CHANNEL_MODE", "local_sink").strip().lower(),
            approval_required=_env_bool("APPROVAL_REQUIRED", True),
            clock_mode=os.environ.get("CLOCK_MODE", "demo" if is_local else "system").strip().lower(),
            model_timeout_seconds=_env_int("MODEL_TIMEOUT_SECONDS", 15),
            max_model_calls_per_turn=_env_int("MAX_MODEL_CALLS_PER_TURN", 3),
            max_tool_calls_per_turn=_env_int("MAX_TOOL_CALLS_PER_TURN", 6),
            max_external_cost_usd_per_day=_env_float("MAX_EXTERNAL_COST_USD_PER_DAY", 0.0),
            log_body=_env_bool("LOG_BODY", False),
            model_pricing_file=os.environ.get("MODEL_PRICING_FILE", "config/model_pricing.json"),
            replay_file=os.environ.get("REPLAY_FILE", "fixtures/model_replays.json"),
            demo_routes_enabled=_env_bool("DEMO_ROUTES_ENABLED", is_local),
            auth_mode=os.environ.get("AUTH_MODE", "demo" if is_local else "oidc").strip().lower(),
            oidc_issuer=_env_str("OIDC_ISSUER", ""),
            oidc_provider_url=_env_str("OIDC_PROVIDER_URL", ""),
            oidc_client_id=_env_str("OIDC_CLIENT_ID", ""),
            oidc_client_secret=_env_str("OIDC_CLIENT_SECRET", ""),
            oidc_redirect_uri=_env_str("OIDC_REDIRECT_URI", "http://127.0.0.1:8080/auth/oidc/callback"),
            oidc_scopes=_env_str("OIDC_SCOPES", "openid profile email"),
            oidc_jwks_cache_seconds=_env_int("OIDC_JWKS_CACHE_SECONDS", 300),
            session_ttl_seconds=_env_int("SESSION_TTL_SECONDS", 8 * 3600),
            session_rotate_seconds=_env_int("SESSION_ROTATE_SECONDS", 1800),
            oidc_jit_provisioning=_env_bool("OIDC_JIT_PROVISIONING", app_env in {"demo", "test"}),
            oidc_allowed_domains=_env_str("OIDC_ALLOWED_DOMAINS", "demo.example"),
            cookie_secure=_env_bool("COOKIE_SECURE", app_env not in {"demo", "test"}),
            cookie_domain=_env_str("COOKIE_DOMAIN", ""),
            cors_origins=_env_str("CORS_ORIGINS", ""),
            broker_url=_env_str("BROKER_URL", ""),
            celery_task_soft_time_limit=_env_int("CELERY_TASK_SOFT_TIME_LIMIT", 60),
            celery_task_time_limit=_env_int("CELERY_TASK_TIME_LIMIT", 90),
            worker_lease_seconds=_env_int("WORKER_LEASE_SECONDS", 60),
            worker_heartbeat_seconds=_env_int("WORKER_HEARTBEAT_SECONDS", 10),
            dispatcher_batch_size=_env_int("DISPATCHER_BATCH_SIZE", 20),
            dispatcher_poll_seconds=_env_float("DISPATCHER_POLL_SECONDS", 1.0),
            queue_inbound_concurrency=_env_int("QUEUE_INBOUND_CONCURRENCY", 4),
            queue_agent_concurrency=_env_int("QUEUE_AGENT_CONCURRENCY", 4),
            outbound_enabled=_env_bool("OUTBOUND_ENABLED", False),
            outbound_mode=os.environ.get("OUTBOUND_MODE", "sink").strip().lower(),
            require_human_approval=_env_bool("REQUIRE_HUMAN_APPROVAL", True),
            followup_anchor=os.environ.get("FOLLOWUP_ANCHOR", "sent").strip().lower(),
            outbound_recipient_allowlist=_env_str("OUTBOUND_RECIPIENT_ALLOWLIST", ""),
            outbound_send_window_start=_env_int("OUTBOUND_SEND_WINDOW_START", 9),
            outbound_send_window_end=_env_int("OUTBOUND_SEND_WINDOW_END", 17),
            graph_mail_base_url=_env_str("GRAPH_MAIL_BASE_URL", ""),
            graph_mail_token=_env_str("GRAPH_MAIL_TOKEN", ""),
            graph_mail_mailbox=_env_str("GRAPH_MAIL_MAILBOX", ""),
            graph_mail_sent_folder=_env_str("GRAPH_MAIL_SENT_FOLDER", "sentitems"),
            graph_mail_inbox_folder=_env_str("GRAPH_MAIL_INBOX_FOLDER", "inbox"),
            graph_mail_webhook_secret=_env_str("GRAPH_MAIL_WEBHOOK_SECRET", ""),
            graph_delta_page_size=_env_int("GRAPH_DELTA_PAGE_SIZE", 50),
            graph_reconcile_lookback_minutes=_env_int("GRAPH_RECONCILE_LOOKBACK_MINUTES", 1440),
            cursor_encryption_key=_env_str("CURSOR_ENCRYPTION_KEY", ""),
            attachment_max_bytes=_env_int("ATTACHMENT_MAX_BYTES", 5 * 1024 * 1024),
            attachment_allowed_types=_env_str("ATTACHMENT_ALLOWED_TYPES", "pdf,txt,csv,png,jpg,docx,xlsx"),
            erp_base_url=_env_str("ERP_BASE_URL", ""),
            erp_token=_env_str("ERP_TOKEN", ""),
            erp_freshness_seconds=_env_int("ERP_FRESHNESS_SECONDS", 300),
            erp_timeout_seconds=_env_float("ERP_TIMEOUT_SECONDS", 3.0),
            fault_inject_after_send=_env_bool("FAULT_INJECT_AFTER_SEND", False),
            allow_external_model=_env_bool("ALLOW_EXTERNAL_MODEL", False),
            enable_mcp_readonly=_env_bool("ENABLE_MCP_READONLY", False),
            mcp_call_timeout_seconds=_env_float("MCP_CALL_TIMEOUT_SECONDS", 5.0),
            mcp_tenant_token_secret=_env_str("MCP_TENANT_TOKEN_SECRET", ""),
            enable_vector_search=_env_bool("ENABLE_VECTOR_SEARCH", True),
            embedding_model=os.environ.get("EMBEDDING_MODEL", "local-hash-v1"),
            embedding_dim=_env_int("EMBEDDING_DIM", 384),
            graph_version=os.environ.get("GRAPH_VERSION", "graph-v2"),
            tracing_enabled=_env_bool("TRACING_ENABLED", False),
            otlp_endpoint=_env_str("OTLP_ENDPOINT", ""),
            metrics_enabled=_env_bool("METRICS_ENABLED", True),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
            trace_content=_env_bool("TRACE_CONTENT", False),
            langfuse_enabled=_env_bool("LANGFUSE_ENABLED", False),
            langfuse_host=_env_str("LANGFUSE_HOST", ""),
            langfuse_public_key=_env_str("LANGFUSE_PUBLIC_KEY", ""),
            langfuse_secret_key=_env_str("LANGFUSE_SECRET_KEY", ""),
            alert_webhook_url=_env_str("ALERT_WEBHOOK_URL", ""),
            instance_id=_env_str("INSTANCE_ID", "local"),
            release_version=_env_str("RELEASE_VERSION", "v2-dev"),
            event_retention_seconds=_env_int("EVENT_RETENTION_SECONDS", 86400),
            sse_poll_seconds=_env_float("SSE_POLL_SECONDS", 0.5),
            sse_heartbeat_seconds=_env_float("SSE_HEARTBEAT_SECONDS", 15.0),
        )
        if base_dir is not None:
            s.base_dir = Path(base_dir)
        if s.is_demo:
            if s.clock_mode not in {"demo", "system"}:
                raise ConfigError(f"Unsupported CLOCK_MODE: {s.clock_mode}")
            if s.auth_mode not in {"demo", "oidc"}:
                raise ConfigError(f"Unsupported AUTH_MODE: {s.auth_mode}")
        s.validate_environment()
        return s


def settings_or_default() -> Settings:
    return Settings.from_env()
