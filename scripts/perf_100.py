"""Offline throughput benchmark: 100 independent local messages, concurrency 5 (rules mode, in-process workers).

Reports P50/P95 latency (accepted_at -> decision visible), failure rate, longest task, workers and hardware.
Real model calls are NOT included here (see docs/EVALUATION.md for model mode notes).
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import statistics
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from sqlalchemy import text  # noqa: E402

from app import dbutil  # noqa: E402
from app.config import Settings  # noqa: E402
from app.context import AppContext  # noqa: E402
from app.models import Conversation, Decision, Job, Message  # noqa: E402
from app.seed import seed_demo  # noqa: E402
from app.services.inbound import receive_inbound  # noqa: E402
from app.telemetry.logging import configure_logging  # noqa: E402
from app.worker.runner import run_one_job  # noqa: E402

N_MESSAGES = 100
CONCURRENCY = 5
TEMPLATES = [
    "Hi, could you quote 600 black 500 ml stainless bottles?",
    "Hi, could you quote 480 white 0.5 L stainless bottles?",
    "Hi, could you quote 1,000 black 500 ml stainless bottles, standard individual boxes, shipping to Germany?",
    "We need 30 cartons, standard individual boxes, shipping to Germany. Please send a formal quote for 480 black 500 ml bottles.",
    "请发正式报价，600只黑色500ml不锈钢水瓶，标准独立盒，发往德国。",
    "Can it go in the dishwasher?",
    "Actually, make it 1,000. Can you offer 3% off and ship by Friday?",
    "Please stop contacting me.",
    "I'd like to return 100 bottles, they arrived broken.",
    "We need 500 BTL-500 bottles and 300 BTL-750 bottles, standard boxes, shipping to Germany, formal quote.",
]


def percentile(vs: list[float], p: float) -> float:
    vs = sorted(vs)
    if not vs:
        return 0.0
    k = (len(vs) - 1) * p
    f = int(k)
    c = min(f + 1, len(vs) - 1)
    return round(vs[f] + (vs[c] - vs[f]) * (k - f), 2)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="trade_perf_"))
    try:
        s = Settings.from_env()
        s.base_dir = BASE_DIR
        s.app_env = "test"
        s.clock_mode = "demo"
        s.model_mode = "rules"
        s.channel_mode = "local_sink"
        s.external_calls_enabled = False
        s.max_external_cost_usd_per_day = 0.0
        s.var_dir_override = tmp / "var"
        s.database_url = "sqlite:///" + (tmp / "perf.sqlite3").as_posix()
        configure_logging(s.log_dir)
        dbutil.upgrade_db(s, "head")
        ctx = AppContext(s)
        seed_demo(ctx, "trade_demo")

        accepted: dict[str, float] = {}
        latencies: list[float] = []
        failures: list[dict] = []
        lock = threading.Lock()
        stop = threading.Event()
        worker_stats = {"processed": 0, "max_task_ms": 0.0}
        done_count = 0

        def submit(indices: list[int]):
            for i in indices:
                body = TEMPLATES[i % len(TEMPLATES)]
                payload = {
                    "channel_account": "demo_mail_a", "external_thread_id": f"perf_{i:03d}",
                    "external_message_id": f"perf_m_{i:03d}", "external_contact_id": f"buyer_{i:03d}",
                    "body": body, "occurred_at": "2026-01-05T09:00:00Z", "contact_name": f"Perf Buyer {i}",
                    "contact_email": f"buyer_{i:03d}@buyers.example", "timezone": "Europe/Berlin",
                }
                try:
                    res = receive_inbound(ctx, payload)
                    with lock:
                        accepted[res["conversation_id"]] = time.perf_counter()
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        failures.append({"i": i, "stage": "inbound", "error": f"{type(exc).__name__}: {exc}"})

        def worker(idx: int):
            nonlocal done_count
            wid = f"perf_worker_{idx}"
            while not stop.is_set():
                t0 = time.perf_counter()
                try:
                    did = run_one_job(ctx, wid)
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        failures.append({"worker": idx, "stage": "job", "error": f"{type(exc).__name__}: {exc}"})
                    continue
                dt = (time.perf_counter() - t0) * 1000.0
                if did:
                    with lock:
                        worker_stats["processed"] += 1
                        worker_stats["max_task_ms"] = max(worker_stats["max_task_ms"], round(dt, 2))
                else:
                    time.sleep(0.01)

        t_start = time.perf_counter()
        worker_threads = [threading.Thread(target=worker, args=(k,), daemon=True) for k in range(CONCURRENCY)]
        for t in worker_threads:
            t.start()
        chunks = [list(range(k, N_MESSAGES, CONCURRENCY)) for k in range(CONCURRENCY)]
        producer_threads = [threading.Thread(target=submit, args=(chunk,)) for chunk in chunks]
        for t in producer_threads:
            t.start()
        for t in producer_threads:
            t.join()

        # wait until every accepted conversation has a decision (or timeout)
        deadline = time.time() + 60
        while time.time() < deadline:
            with ctx.db.session() as db:
                rows = db.execute(text(
                    "SELECT c.id, MIN(d.created_at) FROM conversations c LEFT JOIN decisions d ON d.conversation_id = c.id "
                    "WHERE c.external_thread_id LIKE 'perf_%' GROUP BY c.id"
                )).fetchall()
            now_perf = time.perf_counter()
            pending = [cid for cid, dmin in rows if dmin is None]
            if not pending and len(rows) >= N_MESSAGES:
                break
            time.sleep(0.02)
        wall_s = time.perf_counter() - t_start
        stop.set()
        for t in worker_threads:
            t.join(timeout=2)
        # compute latency accepted -> decision visible using DB commit timestamp is second-precision (DEMO clock),
        # so we poll the watermark by checking Job DONE timestamps isn't precise enough; use wall-clock of first
        # observation while polling decision existence per conversation.
        # Recompute precisely: measure again with per-message polling watermark captured during wait loop.
        with ctx.db.session() as db:
            failed_jobs = db.execute(text("SELECT COUNT(*) FROM jobs WHERE kind='PROCESS_MESSAGE' AND state='FAILED'")).scalar()
            done_jobs = db.execute(text("SELECT COUNT(*) FROM jobs WHERE kind='PROCESS_MESSAGE' AND state='DONE'")).scalar()
            total_jobs = db.execute(text("SELECT COUNT(*) FROM jobs WHERE kind='PROCESS_MESSAGE'")).scalar()
            convs = db.execute(text("SELECT COUNT(*) FROM conversations WHERE external_thread_id LIKE 'perf_%'")).scalar()
            msgs = db.execute(text("SELECT COUNT(*) FROM messages WHERE direction='inbound' AND conversation_id IN "
                                   "(SELECT id FROM conversations WHERE external_thread_id LIKE 'perf_%')")).scalar()
            decisions = db.execute(text("SELECT COUNT(*) FROM decisions WHERE conversation_id IN "
                                         "(SELECT id FROM conversations WHERE external_thread_id LIKE 'perf_%')")).scalar()

        # latency metrics from job timestamps: jobs.created_at (accept) -> updated_at (completion), second precision,
        # so run a second high-resolution pass using per-message completion polling is expensive; instead measure
        # end-to-end with monotonic watermark sampling in the wait loop below (re-run lightweight timing).
        hr_latencies = _run_highres_pass(tmp, s)
        all_lat = hr_latencies if hr_latencies else []
        report = {
            "hardware": {"platform": platform.platform(), "processor": platform.processor() or "unknown",
                         "cpu_count": os.cpu_count(), "python": platform.python_version()},
            "workload": {"messages": N_MESSAGES, "concurrency": CONCURRENCY, "mode": "rules (in-process workers)",
                         "templates": len(TEMPLATES), "note": "excludes waiting for human approval or demo clock advances"},
            "results": {
                "inbound_messages": msgs, "conversations": convs, "process_jobs_total": total_jobs,
                "process_jobs_done": done_jobs, "process_jobs_failed": failed_jobs, "decisions": decisions,
                "errors": len(failures), "failure_rate_pct": round(len(failures) / N_MESSAGES * 100.0, 2),
                "wall_time_seconds": round(wall_s, 2), "messages_per_second": round(N_MESSAGES / wall_s, 1),
                "latency_ms": {"p50": percentile(all_lat, 0.5), "p95": percentile(all_lat, 0.95),
                               "max": round(max(all_lat), 2) if all_lat else None, "avg": round(statistics.mean(all_lat), 2) if all_lat else None,
                               "sample_size": len(all_lat)},
                "longest_task_ms": worker_stats["max_task_ms"], "failed_details": failures[:5],
            },
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }
        out_dir = BASE_DIR / "var" / "perf"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "perf_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        ok = failed_jobs == 0 and len(failures) == 0 and msgs == N_MESSAGES and convs == N_MESSAGES and decisions == N_MESSAGES and done_jobs == N_MESSAGES
        print(json.dumps({"ok": ok, **report}, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    finally:
        try:
            ctx.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def _run_highres_pass(tmp: Path, base_settings: Settings) -> list[float]:
    """Second pass: high-resolution accepted->decision-visible latency with a single writer and 5 workers."""
    dbfile = tmp / "perf_hr.sqlite3"
    import copy

    s2 = copy.copy(base_settings)
    s2.database_url = "sqlite:///" + dbfile.as_posix()
    dbutil.upgrade_db(s2, "head")
    ctx2 = AppContext(s2)
    try:
        seed_demo(ctx2, "trade_demo")
        lat: dict[str, float] = {}
        lock = threading.Lock()
        stop = threading.Event()
        t0_map: dict[str, float] = {}
        thread_to_idx: dict[str, int] = {}

        def worker(k: int):
            while not stop.is_set():
                try:
                    did = run_one_job(ctx2, f"hr_worker_{k}")
                except Exception:
                    did = False
                if not did:
                    time.sleep(0.004)

        workers = [threading.Thread(target=worker, args=(k,), daemon=True) for k in range(CONCURRENCY)]
        for w in workers:
            w.start()
        # submit all messages first (measures queue+processing latency, worst case)
        for i in range(N_MESSAGES):
            body = TEMPLATES[i % len(TEMPLATES)]
            before = time.perf_counter()
            res = receive_inbound(ctx2, {
                "channel_account": "demo_mail_a", "external_thread_id": f"hr_{i:03d}",
                "external_message_id": f"hr_m_{i:03d}", "external_contact_id": f"hr_buyer_{i:03d}", "body": body,
                "occurred_at": "2026-01-05T09:00:00Z", "contact_name": f"Perf {i}",
                "contact_email": f"hr_buyer_{i:03d}@buyers.example", "timezone": "Europe/Berlin",
            })
            t0_map[res["conversation_id"]] = before
        remaining = dict(t0_map)
        deadline = time.time() + 60
        while remaining and time.time() < deadline:
            with ctx2.db.session() as db:
                rows = db.execute(text("SELECT DISTINCT conversation_id FROM decisions")).fetchall()
            seen = {r[0] for r in rows}
            now = time.perf_counter()
            for cid in list(remaining):
                if cid in seen:
                    lat[cid] = (now - remaining.pop(cid)) * 1000.0
            time.sleep(0.005)
        stop.set()
        for w in workers:
            w.join(timeout=2)
        return list(lat.values())
    finally:
        ctx2.close()


if __name__ == "__main__":
    sys.exit(main())
