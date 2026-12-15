"""Application settings loaded from environment variables only.

Secrets are read from env; they are never echoed to the web UI, logs or replay files.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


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
    app_env: str = "demo"
    app_host: str = "127.0.0.1"
    app_port: int = 8080
    database_url: str = "sqlite:///./var/demo.sqlite3"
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

    @property
    def is_demo(self) -> bool:
        return self.app_env in {"demo", "test"}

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
    def var_dir(self) -> Path:
        if self.var_dir_override is not None:
            return Path(self.var_dir_override)
        return self.base_dir / "var"

    @property
    def log_dir(self) -> Path:
        return self.var_dir / "logs"

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> "Settings":
        _load_dotenv()
        s = cls(
            app_env=os.environ.get("APP_ENV", "demo").strip().lower(),
            app_host=os.environ.get("APP_HOST", "127.0.0.1"),
            app_port=_env_int("APP_PORT", 8080),
            database_url=os.environ.get("DATABASE_URL", "sqlite:///./var/demo.sqlite3"),
            model_mode=os.environ.get("MODEL_MODE", "rules").strip().lower(),
            model_base_url=os.environ.get("MODEL_BASE_URL", ""),
            model_name=os.environ.get("MODEL_NAME", ""),
            model_api_key=os.environ.get("MODEL_API_KEY", ""),
            external_calls_enabled=_env_bool("EXTERNAL_CALLS_ENABLED", False),
            channel_mode=os.environ.get("CHANNEL_MODE", "local_sink").strip().lower(),
            approval_required=_env_bool("APPROVAL_REQUIRED", True),
            clock_mode=os.environ.get("CLOCK_MODE", "demo").strip().lower(),
            model_timeout_seconds=_env_int("MODEL_TIMEOUT_SECONDS", 15),
            max_model_calls_per_turn=_env_int("MAX_MODEL_CALLS_PER_TURN", 3),
            max_tool_calls_per_turn=_env_int("MAX_TOOL_CALLS_PER_TURN", 6),
            max_external_cost_usd_per_day=_env_float("MAX_EXTERNAL_COST_USD_PER_DAY", 0.0),
            log_body=_env_bool("LOG_BODY", False),
            model_pricing_file=os.environ.get("MODEL_PRICING_FILE", "config/model_pricing.json"),
            replay_file=os.environ.get("REPLAY_FILE", "fixtures/model_replays.json"),
        )
        if base_dir is not None:
            s.base_dir = Path(base_dir)
        if s.app_env not in {"demo", "test"}:
            # Hard safety rule: demo identity switching and demo clock must not exist
            # outside demo/test environments.
            if s.clock_mode == "demo":
                raise ConfigError("CLOCK_MODE=demo is only allowed when APP_ENV is demo or test")
            if s.app_env not in {"demo", "test", "production", "prod", "staging"}:
                raise ConfigError(f"Unknown APP_ENV: {s.app_env}")
        if s.model_mode not in {"rules", "replay", "live"}:
            raise ConfigError(f"Unsupported MODEL_MODE: {s.model_mode}")
        if s.clock_mode not in {"demo", "system"}:
            raise ConfigError(f"Unsupported CLOCK_MODE: {s.clock_mode}")
        return s


def settings_or_default() -> Settings:
    return Settings.from_env()
