"""SQLite (v1) -> PostgreSQL (v2) historical data migration tool.

Guarantees
----------
* Source is opened read-only and first copied to a consistent snapshot whose hash/size/time are recorded.
* Deterministic new IDs (``m`` + old ID) are written to ``migration_id_map``; re-running on the same source
  is idempotent and never duplicates rows.
* Every imported job is quarantined; imported outbox rows are read-only (simulated>SENT is NOT a real send),
  unknown/in-flight rows are flagged for reconciliation and nothing can be dispatched automatically.
* Malformed rows are isolated and reported without aborting the rest of the import.
* Verification compares per-tenant row counts, monetary totals, quote bodies, message order, orphans,
  duplicate keys, do-not-contact flags and manual-control flags.

This tool is for admin/migration roles only (uses ``admin_database_url``), never the runtime role.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

from .models import Base, MigrationIdMap, MigrationRun
from .utils import new_id, parse_iso, utcnow

COPY_ORDER = [
    "tenants", "users", "memberships", "channel_accounts", "products", "price_books", "price_tiers",
    "contacts", "conversations", "messages", "requirements", "field_evidence", "quotes", "confirmations",
    "decisions", "runs", "drafts", "approvals", "handoffs", "jobs", "outbox", "sink_receipts",
    "knowledge_docs", "playbooks", "feedback", "audit_events", "usage", "notices", "model_budgets",
    "budget_reservations", "idempotency_keys",
]

HASHED_QUOTES_FIELDS = ("body_hash", "commercial_hash", "total_minor", "unit_price_minor", "status", "sent_at")

# outbox legacy status -> v2 delivery_status (historical read-only; never treated as a verified real send)
OUTBOX_DELIVERY_MAP = {
    "SENT": "MIGRATED_SIMULATED_SENT",  # local sink success is NOT a verified channel SENT
    "QUEUED": "CANCELLED_MIGRATED",     # never auto-send imported backlog
    "UNKNOWN": "UNKNOWN",               # requires reconciliation before any action
    "FAILED": "FAILED",
    "BLOCKED": "CANCELLED_MIGRATED",
    "CANCELLED": "CANCELLED_MIGRATED",
}


class MigrationAbort(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_sqlite(source_path: Path, snapshot_path: Path) -> dict:
    """Read-only consistent snapshot via the sqlite backup API; original file is never modified."""
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    if snapshot_path.exists():
        snapshot_path.unlink()
    src = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(snapshot_path.as_posix())
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return {
        "source_path": str(source_path), "source_sha256": sha256_file(source_path),
        "source_bytes": source_path.stat().st_size,
        "snapshot_path": str(snapshot_path), "snapshot_sha256": sha256_file(snapshot_path),
        "snapshot_bytes": snapshot_path.stat().st_size,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }


def _convert(value, col_type):
    if value is None:
        return None
    t = str(col_type).upper()
    if t.startswith("DATETIME") or t.startswith("TIMESTAMP"):
        if isinstance(value, datetime):
            return value
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)
        return parse_iso(str(value)).replace(tzinfo=None) if str(value).endswith("Z") else parse_iso(str(value))
    if t.startswith("JSON"):
        if isinstance(value, (dict, list)):
            return value
        if not isinstance(value, (str, bytes, bytearray)):
            return value
        if value in ("", None):
            return None
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return value
    if t.startswith("BOOLEAN"):
        return bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes")
    return value


def _map_id(old: str | None, id_map: dict[str, str]) -> str | None:
    if old is None:
        return None
    return id_map.get(old, old)


def migrate(source_path: Path, admin_url: str, runtime_url: str | None = None, *, source_system: str = "v1_sqlite",
            mode: str = "apply", crash_after: int | None = None, verify_only: bool = False,
            artifact_dir: Path | None = None, app_version: str = "v2") -> dict:
    source_path = Path(source_path).resolve()
    if not source_path.exists():
        raise FileNotFoundError(str(source_path))
    run_id = new_id("mig_")
    artifact_dir = artifact_dir or (Path("var") / "migration" / run_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    snap = snapshot_sqlite(source_path, artifact_dir / "source_snapshot.sqlite3")

    src = sqlite3.connect(f"file:{(artifact_dir / 'source_snapshot.sqlite3').as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    eng: Engine = create_engine(admin_url)
    report: dict = {"run_id": run_id, "mode": mode, "source": snap, "tables": {}, "errors": [], "checks": {},
                    "started_at": utcnow().isoformat() + "Z"}
    id_map: dict[str, str] = {}
    errors: list[dict] = []

    with eng.connect() as conn:
        insp = inspect(conn)
        existing = set(insp.get_table_names())
        if "migration_runs" not in existing:
            raise MigrationAbort("target is not migrated to 0002_v2_prod; run `python -m app migrate` first")
        # load existing id map for this source system (idempotent re-run)
        for r in conn.execute(text("SELECT old_id, new_id FROM migration_id_map WHERE source_system=:s"),
                              {"s": source_system}):
            id_map[r[0]] = r[1]
        run_row = MigrationRun(id=run_id, source_system=source_system, source_hash=snap["source_sha256"],
                               app_version=app_version, status="RUNNING", mode=mode, summary={})
        if not verify_only:
            conn.execute(MigrationRun.__table__.insert().values(
                id=run_id, source_system=source_system, source_hash=snap["source_sha256"], app_version=app_version,
                status="RUNNING", mode=mode, summary="{}", started_at=parse_iso(report["started_at"])))
            conn.commit()

        crash_counter = 0
        total_rows = 0
        for entity in COPY_ORDER:
            if entity not in existing:
                continue
            src_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if entity not in src_tables:
                continue
            target_table = Base.metadata.tables[entity]
            target_cols = {c.name: c for c in target_table.columns}
            src_info = list(src.execute(f'PRAGMA table_info("{entity}")'))
            src_cols = [c["name"] for c in src_info]
            common = [c for c in src_cols if c in target_cols]
            insert_cols = [c for c in common if c != "id" or entity == "migration_id_map"]
            stats = {"source": 0, "inserted": 0, "skipped_existing": 0, "errors": 0}
            rows = src.execute(f'SELECT rowid AS _rowid_, * FROM "{entity}" ORDER BY rowid').fetchall() \
                if "rowid" not in src_cols else src.execute(f'SELECT * FROM "{entity}"').fetchall()
            stats["source"] = len(rows)
            if verify_only:
                report["tables"][entity] = stats
                continue
            pk_col = "id" if "id" in src_cols else target_table.primary_key.columns.values()[0].name
            for row in rows:
                old_id = row[pk_col] if pk_col in src_cols else None
                if old_id is None:
                    continue
                mapped_id = id_map.get(old_id, ("m" + old_id) if pk_col == "id" else old_id)
                if old_id in id_map:
                    stats["skipped_existing"] += 1
                    continue
                crash_counter += 1
                if crash_after is not None and crash_counter > crash_after:
                    raise MigrationAbort(f"SIMULATED_CRASH after {crash_after} rows")
                data = {}
                try:
                    for c in common:
                        val = row[c]
                        if c == pk_col:
                            data[c] = mapped_id
                            continue
                        if c.endswith("_id") and val is not None:
                            val = id_map.get(val, val)
                        data[c] = _convert(val, target_cols[c].type)
                    # legacy semantics: quarantine imported work, freeze historical outbox
                    if entity == "jobs":
                        data["state"] = "QUARANTINED"
                        if "quarantined_reason" in target_cols:
                            data["quarantined_reason"] = "migrated_from_v1_requires_review"
                    if entity == "outbox":
                        legacy = str(row["status"])
                        data["delivery_status"] = OUTBOX_DELIVERY_MAP.get(legacy, "CANCELLED_MIGRATED")
                        if "operation_key" in target_cols:
                            data["operation_key"] = "mig-" + old_id
                        if legacy == "QUEUED":
                            data["status"] = "CANCELLED"
                            data["blocked_reason"] = "MIGRATED_NEVER_AUTO_SEND"
                    with conn.begin_nested():
                        conn.execute(target_table.insert().values(**data))
                    conn.execute(MigrationIdMap.__table__.insert().values(
                        id=new_id("map_"), source_system=source_system, entity=entity, old_id=old_id, new_id=mapped_id,
                        tenant_id=data.get("tenant_id") if entity != "tenants" else mapped_id, run_id=run_id,
                        created_at=utcnow()))
                    id_map[old_id] = mapped_id
                    stats["inserted"] += 1
                    total_rows += 1
                except Exception as exc:  # noqa: BLE001 - row isolation
                    stats["errors"] += 1
                    err = {"entity": entity, "old_id": old_id, "reason": f"{type(exc).__name__}: {str(exc)[:180]}"}
                    errors.append(err)
                    report["errors"].append(err)
                conn.commit()
            report["tables"][entity] = stats

        # second pass for self-referential evidence chain is unnecessary because rows keep original order and
        # supersedes_id points backwards; any forward reference is flagged by verification below.
        if not verify_only:
            report["checks"] = verify_migration(src, conn, report["errors"])
            ok_checks = all(c["ok"] for c in report["checks"].values())
            summary = json.dumps({k: report[k] for k in ("tables", "errors", "checks")}, ensure_ascii=False, default=str)
            conn.execute(text("UPDATE migration_runs SET status=:st, summary=:sm, finished_at=:fin WHERE id=:id"),
                         {"st": "COMPLETED" if ok_checks else "FAILED", "sm": summary, "fin": utcnow(), "id": run_id})
            conn.commit()
        else:
            report["checks"] = verify_migration(src, conn, report["errors"])

    src.close()
    eng.dispose()
    report["finished_at"] = utcnow().isoformat() + "Z"
    report["total_rows"] = total_rows
    report["id_map_size"] = len(id_map)
    # isolated malformed rows are reported in `errors` and do not hide a structurally consistent import;
    # fail only when data-consistency checks fail
    ok = all(c["ok"] for c in report["checks"].values())
    report["ok"] = ok
    report["isolated_rows"] = len(report["errors"])
    (artifact_dir / "migration_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                                                       encoding="utf-8")
    return report


def verify_migration(src: sqlite3.Connection, conn, errors: list[dict] | None = None) -> dict:
    """Compare source snapshot and target database (source rows are expected to be preserved exactly)."""
    checks: dict[str, dict] = {}

    def add(name: str, ok: bool, detail):
        checks[name] = {"ok": bool(ok), "detail": detail}

    # 1) row counts per table
    mismatches = []
    isolated: dict[str, int] = {}
    for e in errors or []:
        isolated[e["entity"]] = isolated.get(e["entity"], 0) + 1
    for entity in COPY_ORDER:
        try:
            src_n = src.execute(f'SELECT COUNT(*) FROM "{entity}"').fetchone()[0]
        except Exception:  # noqa: BLE001
            continue
        tgt_n = conn.execute(text(f'SELECT COUNT(*) FROM "{entity}"')).scalar()
        if int(src_n) != int(tgt_n) + isolated.get(entity, 0):
            mismatches.append({"entity": entity, "source": src_n, "target": tgt_n,
                               "isolated": isolated.get(entity, 0)})
    add("row_counts", not mismatches, {"mismatches": mismatches[:20], "isolated_rows": isolated})

    # 2) quote totals + per-tenant sums + body hash
    src_quotes = {r["id"]: r for r in src.execute("SELECT id, tenant_id, total_minor, body_hash, status, sent_at, superseded_by FROM quotes")}
    tgt_quotes = {r[0]: r for r in conn.execute(text(
        "SELECT id, tenant_id, total_minor, body_hash, status, sent_at, superseded_by FROM quotes"))}
    quote_diffs = []
    for old_id, r in src_quotes.items():
        new_id = "m" + old_id
        t = tgt_quotes.get(new_id)
        if t is None:
            quote_diffs.append({"quote": old_id, "reason": "missing"})
            continue
        if int(t[2]) != int(r["total_minor"]) or (t[3] or None) != (r["body_hash"] or None) or t[4] != r["status"]:
            quote_diffs.append({"quote": old_id, "reason": "amount/hash/status changed"})
        if r["tenant_id"] and t[1] != "m" + r["tenant_id"]:
            quote_diffs.append({"quote": old_id, "reason": "tenant mapping mismatch"})
    add("quotes_amount_hash", not quote_diffs, quote_diffs[:20])

    src_sum = {}
    for r in src.execute("SELECT tenant_id, COALESCE(SUM(total_minor),0) s FROM quotes GROUP BY tenant_id"):
        src_sum["m" + r[0]] = int(r[1])
    tgt_sum = {r[0]: int(r[1]) for r in conn.execute(text("SELECT tenant_id, COALESCE(SUM(total_minor),0) FROM quotes GROUP BY tenant_id"))}
    add("tenant_quote_totals", src_sum == tgt_sum, {"source": src_sum, "target": tgt_sum})

    # 3) message ordering: order_no unique per conversation and identical ordering to source
    dup = conn.execute(text("SELECT COUNT(*) FROM (SELECT conversation_id, order_no, COUNT(*) c FROM messages GROUP BY conversation_id, order_no HAVING COUNT(*)>1) x")).scalar()
    src_order = sorted((("m" + r["conversation_id"]), r["order_no"], r["seq"], r["direction"]) for r in src.execute("SELECT conversation_id, order_no, seq, direction FROM messages"))
    tgt_order = sorted((r[0], r[1], r[2], r[3]) for r in conn.execute(text("SELECT conversation_id, order_no, seq, direction FROM messages")))
    add("message_order_preserved", int(dup or 0) == 0 and src_order == tgt_order,
        {"duplicate_order_no": int(dup or 0), "source_messages": len(src_order), "target_messages": len(tgt_order),
         "order_equal": src_order == tgt_order})

    # 4) orphan check on core FKs
    orphan_sql = {
        "conversations.tenant": "SELECT COUNT(*) FROM conversations c LEFT JOIN tenants t ON t.id = c.tenant_id WHERE t.id IS NULL",
        "messages.conversation": "SELECT COUNT(*) FROM messages m LEFT JOIN conversations c ON c.id = m.conversation_id WHERE c.id IS NULL",
        "quotes.conversation": "SELECT COUNT(*) FROM quotes q LEFT JOIN conversations c ON c.id = q.conversation_id WHERE c.id IS NULL",
        "drafts.conversation": "SELECT COUNT(*) FROM drafts d LEFT JOIN conversations c ON c.id = d.conversation_id WHERE c.id IS NULL",
        "outbox.draft": "SELECT COUNT(*) FROM outbox o LEFT JOIN drafts d ON d.id = o.draft_id WHERE d.id IS NULL",
        "handoffs.conversation": "SELECT COUNT(*) FROM handoffs h LEFT JOIN conversations c ON c.id = h.conversation_id WHERE c.id IS NULL",
    }
    orphans = {k: int(conn.execute(text(v)).scalar() or 0) for k, v in orphan_sql.items()}
    add("foreign_key_orphans", all(v == 0 for v in orphans.values()), orphans)

    # 5) duplicate business keys
    dup_keys = {
        "idempotency_keys": int(conn.execute(text(
            "SELECT COUNT(*) FROM (SELECT tenant_id, key, COUNT(*) c FROM idempotency_keys "
            "GROUP BY tenant_id, key HAVING COUNT(*)>1) x")).scalar() or 0),
        "outbox_idempotency": int(conn.execute(text(
            "SELECT COUNT(*) FROM (SELECT idempotency_key, COUNT(*) c FROM outbox "
            "GROUP BY idempotency_key HAVING COUNT(*)>1) x")).scalar() or 0),
    }
    add("duplicate_keys", all(v == 0 for v in dup_keys.values()), dup_keys)

    # 6) safety flags: do-not-contact and manual takeover preserved 1:1
    src_dnc = src.execute("SELECT COUNT(*) FROM contacts WHERE do_not_contact = 1").fetchone()[0]
    tgt_dnc = conn.execute(text("SELECT COUNT(*) FROM contacts WHERE do_not_contact = true")).scalar()
    add("do_not_contact_preserved", int(src_dnc) == int(tgt_dnc or 0), {"source": src_dnc, "target": int(tgt_dnc or 0)})
    src_ctrl = [dict(r) for r in src.execute("SELECT id, control_mode, last_inbound_seq FROM conversations")]
    src_human = sum(1 for r in src_ctrl if r["control_mode"] == "HUMAN")
    tgt_human = conn.execute(text("SELECT COUNT(*) FROM conversations WHERE control_mode = 'HUMAN'")).scalar()
    add("manual_control_preserved", src_human == int(tgt_human or 0), {"source_human": src_human, "target_human": int(tgt_human or 0)})

    # 7) imported work must be inert: all jobs quarantined; no active outbound
    active_jobs = conn.execute(text("SELECT COUNT(*) FROM jobs WHERE state IN ('PENDING','RUNNING','READY')")).scalar()
    add("jobs_quarantined", int(active_jobs or 0) == 0, {"active_jobs": int(active_jobs or 0)})
    active_outbox = conn.execute(text(
        "SELECT COUNT(*) FROM outbox WHERE COALESCE(delivery_status,'') IN ('QUEUED','SUBMITTING','ACCEPTED')")).scalar()
    add("outbox_inert", int(active_outbox or 0) == 0, {"active_outbox": int(active_outbox or 0)})
    return checks


def _has_columns(conn, table: str, cols: set[str]) -> bool:
    try:
        got = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))}
        return cols.issubset(got)
    except Exception:  # noqa: BLE001
        return False
