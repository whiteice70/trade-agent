"""Alembic helpers shared by CLI, tests and doctor."""
from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

from .config import Settings


def alembic_config(settings: Settings) -> Config:
    base = Path(settings.base_dir)
    cfg = Config(str(base / "alembic.ini"))
    cfg.set_main_option("script_location", str(base / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.admin_database_url)
    return cfg


def upgrade_db(settings: Settings, revision: str = "head") -> None:
    if settings.db_path is not None:
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(settings), revision)


def downgrade_db(settings: Settings, revision: str = "base") -> None:
    command.downgrade(alembic_config(settings), revision)


def current_revision(settings: Settings) -> str | None:
    from sqlalchemy import create_engine, inspect, text

    engine = create_engine(settings.admin_database_url)
    try:
        with engine.connect() as conn:
            if "alembic_version" not in inspect(conn).get_table_names():
                return None
            v = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
            return v[0] if v else None
    except Exception:
        return None
    finally:
        engine.dispose()
