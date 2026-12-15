"""CLI entry point: python -m app <command>."""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

from .config import BASE_DIR, ConfigError, Settings
from .context import AppContext


def _print(data, as_json: bool = False):
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        if isinstance(data, str):
            print(data)
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _settings(args) -> Settings:
    s = Settings.from_env()
    if getattr(args, "db", None):
        s.database_url = args.db
    return s


# ------------------------------------------------------------------ doctor
def cmd_doctor(args) -> int:
    s = _settings(args)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, level: str = "error", next_command: str | None = None):
        checks.append({"name": name, "ok": bool(ok), "level": "ok" if ok else level, "detail": detail,
                       **({"next_command": next_command} if next_command and not ok else {})})

    py_ok = sys.version_info >= (3, 11)
    add("python", py_ok, f"{sys.version.split()[0]} (need >= 3.11)")
    try:
        add("config", True, f"env={s.app_env} model_mode={s.model_mode} clock_mode={s.clock_mode} "
                            f"channel_mode={s.channel_mode} external_calls_enabled={s.external_calls_enabled} "
                            f"model_api_key={'set' if s.model_api_key else 'unset'} log_body={s.log_body}")
    except Exception as exc:  # noqa: BLE001
        add("config", False, str(exc))
    if not s.is_demo:
        non_demo_ok = s.clock_mode == "system"
        add("demo_switches_disabled", non_demo_ok, f"non-demo env requires CLOCK_MODE=system (got {s.clock_mode})")
    if s.model_mode == "live":
        live_ok = bool(s.external_calls_enabled and s.model_base_url and s.model_name and s.model_api_key
                       and s.max_external_cost_usd_per_day > 0)
        add("live_model_config", live_ok,
            "external calls enabled with base URL, model, key and positive daily budget" if live_ok
            else "live mode is incomplete; the pipeline will fall back to rules until configured",
            level="warn")

    if s.db_path is not None:
        parent = s.db_path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            probe = parent / f".write_test_{uuid.uuid4().hex[:6]}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            add("database_dir_writable", True, str(parent))
        except Exception as exc:  # noqa: BLE001
            add("database_dir_writable", False, f"{parent}: {exc}")
        db_exists = s.db_path.exists()
        rev = None
        tables: list[str] = []
        if db_exists:
            from . import dbutil

            rev = dbutil.current_revision(s)
            from .db import Database

            try:
                tables = Database(s).table_names()
            except Exception:
                tables = []
        need_migrate = (not db_exists) or rev is None or "conversations" not in tables
        add("database_migrations", not need_migrate,
            f"db={s.db_path} revision={rev} tables={len(tables)}" if not need_migrate else
            f"database not initialised (db_exists={db_exists}, revision={rev})",
            next_command="python -m app migrate")
        if need_migrate:
            add("seed", False, "seed pending until migrations are applied", level="warn",
                next_command="python -m app seed --dataset trade_demo")
        else:
            with sqlite3.connect(s.db_path) as c:
                n_tenants = c.execute("SELECT COUNT(*) FROM tenants").fetchone()[0]
            add("seed", n_tenants > 0, f"tenants={n_tenants}" if n_tenants else "no demo data yet",
                level="warn", next_command="python -m app seed --dataset trade_demo")
    else:
        from . import dbutil
        from sqlalchemy import create_engine, inspect, text

        rev = None
        tables = []
        try:
            eng = create_engine(s.admin_database_url)
            with eng.connect() as conn:
                tables = inspect(conn).get_table_names()
                if "alembic_version" in tables:
                    row = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
                    rev = row[0] if row else None
            eng.dispose()
            add("database", True, f"postgresql reachable; revision={rev}; tables={len(tables)}")
        except Exception as exc:  # noqa: BLE001
            add("database", False, f"postgresql connection failed: {type(exc).__name__}")
        add("database_migrations", rev == "0003_v2_worker", f"revision={rev} (expected 0003_v2_worker)",
            next_command="python -m app migrate")
        try:
            eng = create_engine(s.admin_database_url)
            with eng.connect() as conn:
                ext = conn.execute(text("SELECT extversion FROM pg_extension WHERE extname='vector'")).fetchone()
                add("pgvector", bool(ext), f"vector extversion={ext[0]}" if ext else "vector extension missing")
                n_rls = conn.execute(text(
                    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='public' AND c.relrowsecurity AND c.relforcerowsecurity")).fetchone()[0]
                add("rls_forced_tables", n_rls >= 30, f"tables with ENABLE+FORCE RLS: {n_rls}")
            eng.dispose()
            eng = create_engine(s.resolved_database_url)
            with eng.connect() as conn:
                role = conn.execute(text(
                    "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")).fetchone()
                if role:
                    ok_role = not role[1] and not role[2]
                    add("runtime_role_rls", ok_role, f"user={role[0]} superuser={role[1]} bypassrls={role[2]}")
            eng.dispose()
        except Exception as exc:  # noqa: BLE001
            add("pg_hardening_probe", False, f"{type(exc).__name__}: {exc}", level="warn")
        if s.broker_url:
            try:
                import redis as _redis

                r = _redis.Redis.from_url(s.broker_url, socket_timeout=2, socket_connect_timeout=2)
                r.ping()
                add("broker", True, "redis ping ok")
                r.close()
            except Exception as exc:  # noqa: BLE001
                add("broker", False, f"redis ping failed: {type(exc).__name__}", level="warn")
        else:
            add("broker", True, "BROKER_URL not set (inline runner only)", level="warn")
        for name, url in (("oidc", s.oidc_issuer), ("graph_mail", s.graph_mail_base_url), ("erp", s.erp_base_url)):
            if url:
                try:
                    import httpx as _httpx

                    with _httpx.Client(timeout=3, trust_env=False) as c:
                        c.get(url if name == "oidc" else url)
                    add(f"{name}_endpoint", True, "reachable")
                except Exception:  # noqa: BLE001
                    add(f"{name}_endpoint", False, "configured endpoint not reachable", level="warn")
            else:
                add(f"{name}_endpoint", True, "not configured (local/test double only)", level="warn")

    # port availability
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((s.app_host, s.app_port))
        port_ok, port_detail = True, f"{s.app_host}:{s.app_port} is free"
    except OSError as exc:
        port_ok, port_detail = False, f"{s.app_host}:{s.app_port} unavailable: {exc}"
    finally:
        sock.close()
    add("port", port_ok, port_detail, level="warn")

    resources = {
        "fixtures/trade_demo.json": (BASE_DIR / "fixtures" / "trade_demo.json").exists(),
        "config/policy_a_v1.json": (BASE_DIR / "config" / "policy_a_v1.json").exists(),
        "config/model_pricing.json": (BASE_DIR / "config" / "model_pricing.json").exists(),
        "app/web/templates/index.html": (BASE_DIR / "app" / "web" / "templates" / "index.html").exists(),
        "app/web/static/app.js": (BASE_DIR / "app" / "web" / "static" / "app.js").exists(),
    }
    if s.model_mode == "replay":
        p = Path(s.replay_file)
        resources[str(p)] = (p if p.is_absolute() else BASE_DIR / p).exists()
    missing = [k for k, v in resources.items() if not v]
    add("offline_resources", not missing, "all present" if not missing else f"missing: {missing}")
    ok = all(c["ok"] for c in checks if c["level"] == "error" or (c["level"] == "warn" and c["name"] in ("seed",)))
    out = {"ok": ok, "checks": checks}
    if args.as_json:
        _print(out, True)
    else:
        for c in checks:
            mark = "OK " if c["ok"] else ("WARN" if c["level"] == "warn" else "FAIL")
            line = f"[{mark}] {c['name']}: {c['detail']}"
            if c.get("next_command"):
                line += f"\n       next: {c['next_command']}"
            print(line)
        print(f"\nresult: {'OK' if ok else 'NEEDS ATTENTION'}")
    return 0 if ok else 1


# ------------------------------------------------------------------ migrate / seed
def cmd_migrate(args) -> int:
    s = _settings(args)
    from . import dbutil

    if getattr(args, "downgrade", False):
        dbutil.downgrade_db(s, "base")
        _print({"ok": True, "action": "downgrade", "revision": dbutil.current_revision(s)}, args.as_json)
        return 0
    dbutil.upgrade_db(s, "head")
    rev = dbutil.current_revision(s)
    _print({"ok": True, "action": "upgrade", "revision": rev, "database": str(s.db_path)}, args.as_json)
    return 0


def cmd_seed(args) -> int:
    s = _settings(args)
    if s.is_postgres and not s.is_demo:
        # non-demo PG: seeding demo identities is never allowed; use migrate-data for real imports
        _print({"ok": False, "error": "seed is only available for demo/test environments"}, args.as_json)
        return 1
    ctx = AppContext(replace(s, database_url=s.admin_database_url) if s.is_postgres else s)
    try:
        from .seed import seed_demo

        res = seed_demo(ctx, args.dataset)
        _print({"ok": True, **res}, args.as_json)
        return 0
    finally:
        ctx.close()


# ------------------------------------------------------------------ serve / worker
def cmd_serve(args) -> int:
    s = _settings(args)
    s.app_host = args.host
    s.app_port = args.port
    from .api.app import create_app
    from .worker.runner import worker_loop

    import uvicorn

    ctx = AppContext(s)
    app = create_app(s, ctx)
    stop_event = threading.Event()
    embedded = None
    if s.is_demo and not args.no_worker:
        embedded = threading.Thread(target=worker_loop, args=(ctx,),
                                    kwargs={"stop_event": stop_event, "poll_interval": 0.3}, daemon=True)
        embedded.start()
    if not args.as_json:
        print(f"TradeDesk Agent listening on http://{args.host}:{args.port}  (env={s.app_env}, model_mode={s.model_mode}, "
              f"embedded_worker={bool(embedded)})")
        print("Demo UI: http://%s:%d/  |  OpenAPI docs: /api/docs  |  Health: /api/v1/health/live" % (args.host, args.port))
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        stop_event.set()
        if embedded is not None:
            embedded.join(timeout=2)
    return 0


def cmd_worker(args) -> int:
    s = _settings(args)
    ctx = AppContext(s)
    from .worker.runner import drain, worker_loop

    try:
        if args.once:
            res = drain(ctx)
            _print({"ok": True, **res}, args.as_json)
            return 0
        res = worker_loop(ctx, poll_interval=args.poll_interval, max_iterations=args.max_iterations)
        _print({"ok": True, **res}, args.as_json)
        return 0
    finally:
        ctx.close()


# ------------------------------------------------------------------ backup / restore / reset
def backup_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    with sqlite3.connect(str(src)) as s_conn, sqlite3.connect(str(dst)) as d_conn:
        s_conn.backup(d_conn)


def cmd_backup(args) -> int:
    s = _settings(args)
    if s.db_path is None or not s.db_path.exists():
        _print({"ok": False, "error": "sqlite database not found"}, args.as_json)
        return 1
    out = Path(args.out)
    if not out.is_absolute():
        out = BASE_DIR / out
    backup_sqlite(s.db_path, out)
    _print({"ok": True, "backup": str(out), "source": str(s.db_path), "bytes": out.stat().st_size}, args.as_json)
    return 0


def cmd_restore(args) -> int:
    src = Path(args.source)
    if not src.exists():
        _print({"ok": False, "error": f"backup file not found: {src}"}, args.as_json)
        return 1
    target = Path(args.target)
    if not target.is_absolute():
        target = BASE_DIR / target
    if target.exists() and not args.force:
        _print({"ok": False, "error": f"target exists (use --force): {target}"}, args.as_json)
        return 1
    backup_sqlite(src, target)
    _print({"ok": True, "restored_to": str(target), "from": str(src), "bytes": target.stat().st_size}, args.as_json)
    return 0


def cmd_reset(args) -> int:
    s = _settings(args)
    if not s.is_demo or s.db_path is None or "demo" not in s.db_path.name:
        _print({"ok": False, "error": "reset only allowed for demo databases whose filename contains 'demo'"}, args.as_json)
        return 1
    if not args.confirm:
        _print({"ok": False, "error": "reset requires --confirm (deletes the demo database file)"}, args.as_json)
        return 1
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(s.db_path) + suffix)
        if p.exists():
            p.unlink()
    from . import dbutil
    from .seed import seed_demo

    dbutil.upgrade_db(s, "head")
    ctx = AppContext(s)
    try:
        res = seed_demo(ctx, "trade_demo")
    finally:
        ctx.close()
    _print({"ok": True, "reset": True, **res}, args.as_json)
    return 0


# ------------------------------------------------------------------ trace
def cmd_trace(args) -> int:
    s = _settings(args)
    ctx = AppContext(s)
    try:
        with ctx.db.session() as db:
            from .models import AuditEvent, Decision, Job, Outbox, Run, SinkReceipt
            from .telemetry.logging import configure_logging, read_logs

            configure_logging(s.log_dir)
            logs = read_logs(args.trace_id)
            decisions = db.query(Decision).filter(Decision.trace_id == args.trace_id).all()
            audits = db.query(AuditEvent).filter(AuditEvent.trace_id == args.trace_id).order_by(AuditEvent.created_at).all()
            outboxes = [o for o in db.query(Outbox).all()]
            outbox_list = []
            for o in outboxes:
                related_audit = any(a.object_id == o.id for a in audits)
                log_hit = any(l.get("job_id") and l.get("step") == "worker.deliver" for l in logs)
                if related_audit or (log_hit and o.status in ("SENT", "UNKNOWN", "BLOCKED", "FAILED")):
                    receipt = db.get(SinkReceipt, o.idempotency_key)
                    outbox_list.append({"id": o.id, "status": o.status, "delivery_key": o.idempotency_key,
                                        "delivered_at": o.delivered_at.isoformat() if o.delivered_at else None,
                                        "blocked_reason": o.blocked_reason, "unknown_reason": o.unknown_reason,
                                        "receipt": {"status": receipt.status,
                                                    "received_at": receipt.received_at.isoformat()} if receipt else None})
            runs = db.query(Run).filter(Run.trace_id == args.trace_id).all()
            jobs = db.query(Job).filter(Job.id.in_([l["job_id"] for l in logs if l.get("job_id")])).all() if logs else []
            data = {
                "trace_id": args.trace_id,
                "logs": logs,
                "decisions": [{"id": d.id, "conversation_id": d.conversation_id, "final_action": d.final_action,
                               "reason_codes": d.reason_codes, "model_mode": d.model_mode,
                               "model_name": d.model_name, "created_at": d.created_at.isoformat()} for d in decisions],
                "runs": [{"id": r.id, "status": r.status, "calls": r.calls, "cost_micros": r.cost_micros,
                          "cost_source": r.cost_source, "duration_ms": r.duration_ms} for r in runs],
                "jobs": [{"id": j.id, "kind": j.kind, "state": j.state, "attempt": j.attempt,
                          "last_error": j.last_error} for j in jobs],
                "outbox": outbox_list,
                "audit": [{"action": a.action, "object_type": a.object_type, "object_id": a.object_id,
                           "reason": a.reason, "created_at": a.created_at.isoformat()} for a in audits],
            }
        _print(data, args.as_json)
        return 0
    finally:
        ctx.close()


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app", description="TradeDesk Agent local harness CLI")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, help_text, func):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--json", dest="as_json", action="store_true", help="machine-readable JSON output")
        sp.add_argument("--db", default=None, help="override DATABASE_URL (sqlite:///...)")
        sp.set_defaults(func=func)
        return sp

    add("doctor", "check environment, config, migrations, resources and port", cmd_doctor)
    sp = add("migrate", "apply alembic migrations (or --downgrade base)", cmd_migrate)
    sp.add_argument("--downgrade", action="store_true", help="downgrade to base (drops all tables)")
    sp = add("seed", "seed the idempotent demo dataset", cmd_seed)
    sp.add_argument("--dataset", default="trade_demo")
    sp = add("serve", "run the FastAPI web server (demo embeds a worker thread by default)", cmd_serve)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("--no-worker", action="store_true", help="disable the embedded demo worker")
    sp = add("worker", "run the background job worker", cmd_worker)
    sp.add_argument("--once", action="store_true", help="drain due jobs and exit")
    sp.add_argument("--poll-interval", type=float, default=0.4)
    sp.add_argument("--max-iterations", type=int, default=None)
    sp = add("backup", "consistent online SQLite backup", cmd_backup)
    sp.add_argument("--out", required=True)
    sp = add("restore", "restore a backup to an independent path", cmd_restore)
    sp.add_argument("--from", dest="source", required=True)
    sp.add_argument("--to", dest="target", required=True)
    sp.add_argument("--force", action="store_true")
    sp = add("reset", "reset the demo database (requires --confirm)", cmd_reset)
    sp.add_argument("--confirm", action="store_true")
    sp = add("trace", "show the full call chain for a trace_id", cmd_trace)
    sp.add_argument("--trace-id", required=True)

    # lazily loaded commands (demo / eval / smoke)
    for name, help_text, module, fn_name in [
        ("demo", "run a reproducible end-to-end demo scenario", "app.cli_demo", "cmd_demo"),
        ("eval", "run the offline evaluation suite", "app.cli_eval", "cmd_eval"),
        ("smoke", "HTTP smoke test against a running server", "app.cli_smoke", "cmd_smoke"),
    ]:
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--json", dest="as_json", action="store_true")
        sp.add_argument("--db", default=None)
        sp.set_defaults(func=None, lazy=(module, fn_name))
        if name == "demo":
            sp.add_argument("--scenario", default="main")
            sp.add_argument("--isolated", action="store_true")
        elif name == "eval":
            sp.add_argument("--cases", default="evals/cases.jsonl")
            sp.add_argument("--mode", default="rules", choices=["rules", "replay"])
            sp.add_argument("--out", default="var/eval")
            sp.add_argument("--baseline", default=None)
            sp.add_argument("--update-baseline", dest="update_baseline", action="store_true")
            sp.add_argument("--limit", type=int, default=None)
        elif name == "smoke":
            sp.add_argument("--base-url", default="http://127.0.0.1:8080")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        lazy = getattr(args, "lazy", None)
        if lazy:
            import importlib

            mod = importlib.import_module(lazy[0])
            args.func = getattr(mod, lazy[1])
        rc = args.func(args)
        return int(rc or 0)
    except ConfigError as exc:
        print(json.dumps({"ok": False, "error": "CONFIG_ERROR", "message": str(exc)}, ensure_ascii=False))
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
