"""Database engine, session factory, tenant RLS context and SQLite pragmas.

PostgreSQL production notes
---------------------------
* Runtime connections use the non-owner role ``trade_app`` (NOSUPERUSER NOBYPASSRLS) so RLS applies.
* Every transaction must run with ``app.tenant_id`` set (transaction-local via ``set_config``).
  ``Database.session()/tx()`` install an ``after_begin`` hook that reads a ContextVar; request handlers,
  workers and CLI paths set it with :func:`tenant_scope` or :func:`bind_tenant`.
* Migrations/seed use a separate owner URL (``Settings.admin_database_url``), never the runtime URL.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings

TENANT_CTX: ContextVar[str | None] = ContextVar("trade_tenant_id", default=None)
JOB_GUARD_CTX: ContextVar[dict | None] = ContextVar("trade_job_guard", default=None)


class LeaseLostError(RuntimeError):
    """Raised when a worker lost ownership (lease expired / job taken over) before write-back."""

    def __init__(self, message: str = "job lease lost; write-back rejected"):
        super().__init__(message)
        self.code = "LEASE_LOST"


@contextmanager
def job_guard(job_id: str, tenant_id: str, generation: int | None):
    """Bind tenant + conditional write-back guard for one job execution (PostgreSQL only)."""
    t = TENANT_CTX.set(tenant_id)
    g = JOB_GUARD_CTX.set({"job_id": job_id, "generation": generation})
    try:
        yield
    finally:
        JOB_GUARD_CTX.reset(g)
        TENANT_CTX.reset(t)


@contextmanager
def tenant_scope(tenant_id: str | None):
    """Set the current tenant for RLS for the duration of the block."""
    token = TENANT_CTX.set(tenant_id)
    try:
        yield tenant_id
    finally:
        TENANT_CTX.reset(token)


def bind_tenant(db: Session, tenant_id: str | None):
    """Bind the current session/transaction to a tenant (also sets the ContextVar).

    Returns a token that should be passed to :func:`unbind_tenant` when the caller introduced the scope
    itself. Safe to call on SQLite (no-op for RLS).
    """
    token = TENANT_CTX.set(tenant_id)
    if tenant_id and db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
    return token


def unbind_tenant(token) -> None:
    TENANT_CTX.reset(token)


def current_tenant() -> str | None:
    return TENANT_CTX.get()


def make_engine(settings: Settings) -> Engine:
    url = settings.resolved_database_url
    kwargs: dict = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"timeout": 15, "check_same_thread": False}
        if ":memory:" not in url:
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 20
    else:
        kwargs["pool_size"] = int(getattr(settings, "db_pool_size", 10) or 10)
        kwargs["max_overflow"] = int(getattr(settings, "db_max_overflow", 20) or 20)
        kwargs["pool_recycle"] = 1800
    engine = create_engine(url, **kwargs)

    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - driver hook
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA busy_timeout=15000")
            cur.execute("PRAGMA foreign_keys=ON")
            if ":memory:" not in url:
                try:
                    cur.execute("PRAGMA journal_mode=WAL")
                except Exception:
                    pass
                cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()
    return engine


class Database:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.engine = make_engine(settings)
        self.is_postgres = self.engine.dialect.name == "postgresql"
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)
        if self.is_postgres:
            @event.listens_for(self.Session, "after_begin")
            def _apply_tenant(session, transaction, connection):  # pragma: no cover - event hook
                tid = TENANT_CTX.get()
                if tid:
                    connection.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tid})
                else:
                    # never inherit a pooled connection's previous tenant setting
                    connection.execute(text("SELECT set_config('app.tenant_id', '', true)"))

    def session(self) -> Session:
        return self.Session()

    @contextmanager
    def tx(self, tenant_id: str | None = None) -> Iterator[Session]:
        """Short transaction context: commit on success, rollback on error.

        ``tenant_id`` optionally binds the transaction to a tenant for the duration of the block.
        """
        token = TENANT_CTX.set(tenant_id) if tenant_id is not None else None
        s = self.Session()
        try:
            if tenant_id and self.is_postgres:
                s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
            yield s
            if self.is_postgres:
                guard = JOB_GUARD_CTX.get()
                if guard is not None:
                    try:
                        row = s.execute(text("SELECT generation FROM jobs WHERE id = :id"),
                                        {"id": guard["job_id"]}).fetchone()
                    except Exception:
                        row = None
                    # job must still exist and carry the generation issued when this worker claimed it.
                    # A takeover increments generation, so a late old worker's write-back is rolled back.
                    if row is None or int(row[0] or 0) != int(guard["generation"] or 0):
                        s.rollback()
                        raise LeaseLostError()
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()
            if token is not None:
                TENANT_CTX.reset(token)

    def dispose(self) -> None:
        self.engine.dispose()

    def table_names(self) -> list[str]:
        with self.engine.connect() as conn:
            return inspect(conn).get_table_names()
