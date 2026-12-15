"""Local HTTP load test: inbound acceptance latency (p95<=500ms target) and inbound->visible-next-action latency."""
from __future__ import annotations

import argparse, json, os, statistics, subprocess, sys, tempfile, threading, time, uuid
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parent.parent


def pct(vals, p):
    if not vals: return None
    s = sorted(vals); k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return round(s[k], 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=30.0)
    ap.add_argument("--rate", type=float, default=5.0)
    ap.add_argument("--burst", type=int, default=0)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--out", default="docs/reports/load_test.json")
    a = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="trade_load_")); port = a.port or 18099
    env = os.environ.copy(); env.update({"APP_ENV": "demo", "MODEL_MODE": "rules", "CLOCK_MODE": "demo", "CHANNEL_MODE": "local_sink",
        "DATABASE_URL": "sqlite:///" + (tmp / "load.sqlite3").as_posix(), "EXTERNAL_CALLS_ENABLED": "false", "MAX_EXTERNAL_COST_USD_PER_DAY": "0"})
    py = sys.executable
    for cmd in (["migrate", "--json"], ["seed", "--dataset", "trade_demo", "--json"]):
        subprocess.run([py, "-m", "app", *cmd], cwd=str(ROOT), env=env, check=True, capture_output=True)
    proc = subprocess.Popen([py, "-m", "app", "serve", "--host", "127.0.0.1", "--port", str(port)], cwd=str(ROOT), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                if httpx.get(base + "/api/v1/health/live", timeout=1, trust_env=False).status_code == 200: break
            except Exception: time.sleep(0.25)
        c = httpx.Client(base_url=base, timeout=15, trust_env=False)
        tok = c.post("/api/v1/demo/session", json={"alias": "alice_a"}).json()["token"]
        H = {"Authorization": "Bearer " + tok}
        accept_ms, e2e_ms, errors = [], [], []
        sent_ids = []
        lock = threading.Lock()
        def send_one(i):
            ts = time.monotonic(); conv_id = None
            try:
                r = c.post("/api/v1/inbound", headers={**H, "Idempotency-Key": f"load-{uuid.uuid4().hex}"}, json={
                    "channel_account": "demo_mail_a", "external_thread_id": f"load_t_{i}", "external_message_id": f"load_m_{i}",
                    "external_contact_id": f"load_buyer_{i}", "body": "Hi, could you quote 600 black 500 ml stainless bottles?",
                    "contact_name": f"Load Buyer {i}", "contact_email": f"load_buyer_{i}@buyers.example", "timezone": "Europe/Berlin"})
                dt = (time.monotonic() - ts) * 1000
                if r.status_code != 202: errors.append(f"HTTP {r.status_code}"); return
                conv_id = r.json()["conversation_id"]
                with lock: accept_ms.append(dt); sent_ids.append((conv_id, ts))
            except Exception as exc:  # noqa: BLE001
                with lock: errors.append(type(exc).__name__)
        t0 = time.time(); next_t = t0; i = 0; threads = []
        while time.time() - t0 < a.duration:
            now = time.time()
            if now >= next_t:
                th = threading.Thread(target=send_one, args=(i,)); th.start(); threads.append(th); i += 1; next_t += 1.0 / a.rate
            time.sleep(0.01)
        for idx in range(a.burst):
            th = threading.Thread(target=send_one, args=(100000 + idx,)); th.start(); threads.append(th)
        for th in threads: th.join()
        # poll for visible next action (conversation.next_action changes from classify_inquiry) with 15s budget
        pending = {cid: ts for cid, ts in sent_ids}
        deadline = time.time() + 20
        while pending and time.time() < deadline:
            done = []
            for cid, ts in pending.items():
                r = c.get(f"/api/v1/conversations/{cid}", headers=H)
                if r.status_code == 200 and r.json().get("next_action") not in ("classify_inquiry", None):
                    with lock: e2e_ms.append((time.monotonic() - ts) * 1000)
                    done.append(cid)
            for cid in done: pending.pop(cid, None)
            if pending: time.sleep(0.1)
        report = {"ok": not errors and not pending, "profile": {"duration_s": a.duration, "rate_per_s": a.rate, "burst": a.burst,
                  "total_sent": len(sent_ids), "env": "single local API (SQLite WAL, embedded worker, rules mode, no external calls)",
                  "spec_note": "Spec suggests 15 min @5/s with 50 concurrent sessions and 10 tenants on staging hardware; this run is a shortened local smoke profile, not the S-level capacity sign-off."},
                  "accepted": {"n": len(accept_ms), "p50_ms": pct(accept_ms, 50), "p95_ms": pct(accept_ms, 95), "p99_ms": pct(accept_ms, 99),
                               "target_p95_ms": 500, "met": (pct(accept_ms, 95) or 0) <= 500},
                  "inbound_to_next_action": {"n": len(e2e_ms), "p50_ms": pct(e2e_ms, 50), "p95_ms": pct(e2e_ms, 95), "target_p95_ms": 15000,
                                             "met": (pct(e2e_ms, 95) or 0) <= 15000},
                  "pending_after_20s": len(pending), "errors": errors[:10]}
        out = ROOT / a.out; out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False)[:1200]); return 0 if report["ok"] else 1
    finally:
        proc.terminate()


if __name__ == "__main__":
    raise SystemExit(main())
