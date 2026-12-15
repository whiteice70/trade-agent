"""PostgreSQL backup/restore drill against the isolated local container (logical dump + WAL note).

Measures actual restore time (RTO) and recovery point age (RPO for this backup) and compares table counts and
safety-critical rows (do_not_contact, outbox history) between source and restored DB. Never touches non-local hosts.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTAINER = "ta2-postgres"
ADMIN_DB = "trade_agent"
RESTORE_DB = "trade_restore_drill"
OUT = ROOT / "docs" / "reports" / "restore_drill.json"


def psql(sql: str, db: str = ADMIN_DB) -> str:
    r = subprocess.run(["docker", "exec", CONTAINER, "psql", "-U", "postgres", "-d", db, "-At", "-c", sql],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[:300])
    return r.stdout.strip()


def main() -> int:
    out_dir = ROOT / "var" / "restore_drill"
    out_dir.mkdir(parents=True, exist_ok=True)
    dump = out_dir / "trade_agent.dump"
    t0 = time.perf_counter()
    subprocess.run(["docker", "exec", CONTAINER, "pg_dump", "-U", "postgres", "-Fc", "-f", "/tmp/restore_drill.dump", ADMIN_DB],
                   check=True)
    subprocess.run(["docker", "cp", f"{CONTAINER}:/tmp/restore_drill.dump", str(dump)], check=True)
    backup_seconds = round(time.perf_counter() - t0, 2)
    backup_at = time.time()
    sha = hashlib.sha256(dump.read_bytes()).hexdigest()
    tables = [t for t in psql("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename").splitlines()]
    counts = {t: int(psql(f'SELECT COUNT(*) FROM "{t}"')) for t in tables}
    critical = {
        "do_not_contact": int(psql("SELECT COUNT(*) FROM contacts WHERE do_not_contact")),
        "outbox_rows": int(psql("SELECT COUNT(*) FROM outbox")),
        "audit_rows": int(psql("SELECT COUNT(*) FROM audit_events")),
        "alembic_revision": psql("SELECT version_num FROM alembic_version"),
    }
    # restore into a separate database (independent path), timing it
    t1 = time.perf_counter()
    psql(f'DROP DATABASE IF EXISTS "{RESTORE_DB}" WITH (FORCE)', "postgres")
    psql(f'CREATE DATABASE "{RESTORE_DB}"', "postgres")
    subprocess.run(["docker", "exec", CONTAINER, "pg_restore", "-U", "postgres", "-d", RESTORE_DB, "--no-owner", "/tmp/restore_drill.dump"],
                   check=True)
    psql("CREATE EXTENSION IF NOT EXISTS vector", RESTORE_DB)
    restore_seconds = round(time.perf_counter() - t1, 2)
    restored = {t: int(psql(f'SELECT COUNT(*) FROM "{t}"', RESTORE_DB)) for t in tables}
    diffs = {t: {"source": counts[t], "restored": restored.get(t)} for t in tables if counts[t] != restored.get(t, -1)}
    crit_restored = {
        "do_not_contact": int(psql("SELECT COUNT(*) FROM contacts WHERE do_not_contact", RESTORE_DB)),
        "outbox_rows": int(psql("SELECT COUNT(*) FROM outbox", RESTORE_DB)),
        "audit_rows": int(psql("SELECT COUNT(*) FROM audit_events", RESTORE_DB)),
        "alembic_revision": psql("SELECT version_num FROM alembic_version", RESTORE_DB),
    }
    rpo_seconds = round(max(0.0, time.time() - backup_at), 2)
    report = {
        "ok": not diffs and critical == crit_restored and counts == restored,
        "backup": {"file": str(dump.relative_to(ROOT)), "bytes": dump.stat().st_size, "sha256": sha,
                   "duration_seconds": backup_seconds, "at_epoch": int(backup_at)},
        "restore": {"target": RESTORE_DB, "duration_seconds": restore_seconds},
        "tables": len(tables), "row_count_diffs": diffs, "safety_critical": {"source": critical, "restored": crit_restored},
        "rpo_seconds_measured": rpo_seconds, "rto_seconds_measured": restore_seconds,
        "rpo_target_met": rpo_seconds <= 900, "rto_target_met": restore_seconds <= 7200,
        "scope_note": "Logical pg_dump backup of the local integration database; continuous WAL archiving / PITR, "
                      "backup encryption at rest and cross-host restore require managed PostgreSQL in the target environment "
                      "and were NOT executed here. RPO above is measured for this single backup, not a continuous-archive claim.",
        "cleanup": psql(f'DROP DATABASE IF EXISTS "{RESTORE_DB}" WITH (FORCE)', "postgres") == "",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("backup",)}, ensure_ascii=False)[:900])
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
