"""PostgreSQL integration test utilities (runtime role trade_app + superuser admin role)."""
from __future__ import annotations

import os
import secrets
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from sqlalchemy import create_engine, text

from app import dbutil
from app.config import Settings
from app.context import AppContext
from app.seed import seed_demo

PG_ADMIN_BASE = os.environ.get("V2_PG_ADMIN_BASE", "postgresql+psycopg://postgres:postgres@127.0.0.1:55432")
PG_APP_PASSWORD = os.environ.get("V2_PG_APP_PASSWORD", "trade_app_dev_password")
PG_AVAILABLE = os.environ.get("V2_PG_DISABLE", "") != "1"


def admin_url(dbname: str = "postgres") -> str:
    return f"{PG_ADMIN_BASE}/{dbname}"


def runtime_url(dbname: str) -> str:
    base = PG_ADMIN_BASE.replace("postgresql+psycopg://", "")
    host = base.split("@", 1)[1]
    return f"postgresql+psycopg://trade_app:{PG_APP_PASSWORD}@{host}/{dbname}"


def create_pg_database(name: str | None = None) -> str:
    name = name or f"ta_test_{secrets.token_hex(4)}"
    eng = create_engine(admin_url("postgres"), isolation_level="AUTOCOMMIT")
    with eng.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    eng.dispose()
    return name


def drop_pg_database(name: str) -> None:
    eng = create_engine(admin_url("postgres"), isolation_level="AUTOCOMMIT")
    try:
        with eng.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    except Exception:  # noqa: BLE001
        pass
    eng.dispose()


def ensure_roles() -> None:
    """Make sure the runtime role can log in (local integration bootstrap)."""
    eng = create_engine(admin_url("postgres"), isolation_level="AUTOCOMMIT")
    with eng.connect() as conn:
        row = conn.execute(text("SELECT rolcanlogin FROM pg_roles WHERE rolname='trade_app'")).fetchone()
        if row is None:
            raise RuntimeError("trade_app role missing: run migrations and ops/postgres/roles.sql first")
        if not row[0]:
            conn.execute(text(f"ALTER ROLE trade_app LOGIN PASSWORD '{PG_APP_PASSWORD}'"))
    eng.dispose()


def pg_settings(tmp_path: Path, dbname: str, *, admin: bool = False, app_env: str = "demo", **overrides) -> Settings:
    s = Settings(base_dir=Path(__file__).resolve().parents[2])
    s.app_env = app_env
    s.clock_mode = "demo"
    s.model_mode = "rules"
    s.channel_mode = "local_sink"
    s.approval_required = True
    s.external_calls_enabled = False
    s.max_external_cost_usd_per_day = 0.0
    s.model_base_url = ""
    s.model_name = ""
    s.model_api_key = ""
    s.database_admin_url = admin_url(dbname)
    s.database_url = admin_url(dbname) if admin else runtime_url(dbname)
    s.var_dir_override = tmp_path / "var"
    s.demo_routes_enabled = True
    s.auth_mode = "demo"
    for k, v in overrides.items():
        setattr(s, k, v)
    return s



def make_pg_ctx(tmp_path: Path, *, dbname: str | None = None, seed: bool = True, admin: bool = False, **overrides):
    """Create a fresh migrated PG database (optionally seeded) and return (ctx, dbname)."""
    ensure_roles()
    name = create_pg_database(dbname)
    s = pg_settings(tmp_path, name, **overrides)
    dbutil.upgrade_db(s, "head")
    # seed with the owner role (RLS applies to runtime role only; seed is an admin/bootstrap operation)
    admin_s = replace(s, database_url=s.admin_database_url)
    admin_ctx = AppContext(admin_s)
    try:
        if seed:
            seed_demo(admin_ctx, "trade_demo")
    finally:
        admin_ctx.close()
    ctx = AppContext(s)
    return ctx, name


def dispose_pg_ctx(ctx: AppContext, dbname: str) -> None:
    try:
        ctx.close()
    finally:
        drop_pg_database(dbname)
