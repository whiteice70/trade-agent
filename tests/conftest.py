"""Pytest fixtures: every test gets a fresh migrated + seeded SQLite database."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import dbutil  # noqa: E402
from app.api.app import create_app  # noqa: E402
from app.config import Settings  # noqa: E402
from app.context import AppContext  # noqa: E402
from app.seed import seed_demo  # noqa: E402
from app.telemetry.logging import configure_logging  # noqa: E402


def make_ctx(tmp_path: Path, **overrides) -> AppContext:
    s = Settings.from_env()
    s.app_env = "test"
    s.clock_mode = "demo"
    s.model_mode = "rules"
    s.channel_mode = "local_sink"
    s.approval_required = True
    s.external_calls_enabled = False
    s.max_external_cost_usd_per_day = 0.0
    s.model_base_url = ""
    s.model_name = ""
    s.model_api_key = ""
    s.base_dir = BASE_DIR
    s.var_dir_override = tmp_path / "var"
    s.database_url = "sqlite:///" + (tmp_path / "test.sqlite3").as_posix()
    for k, v in overrides.items():
        setattr(s, k, v)
    configure_logging(s.log_dir)
    dbutil.upgrade_db(s, "head")
    ctx = AppContext(s)
    seed_demo(ctx, "trade_demo")
    return ctx


@pytest.fixture
def ctx(tmp_path):
    c = make_ctx(tmp_path)
    yield c
    c.close()


@pytest.fixture
def api(ctx):
    from tests.helpers import Api

    app = create_app(ctx.settings, ctx)
    return Api(app)
