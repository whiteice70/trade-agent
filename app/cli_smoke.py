"""`python -m app smoke --base-url http://127.0.0.1:8080` — HTTP smoke test against a running server."""
from __future__ import annotations

import json
import time
import uuid

import httpx

from .config import BASE_DIR


_BASE = "http://127.0.0.1:8080"


def _poll_job(client: httpx.Client, headers: dict, job_id: str, timeout: float = 20.0) -> dict:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        r = client.get(f"{_BASE}/api/v1/jobs/{job_id}", headers=headers)
        if r.status_code == 200:
            last = r.json()
            if last.get("state") in ("DONE", "FAILED", "CANCELLED"):
                return last
        time.sleep(0.25)
    return last or {"state": "TIMEOUT"}


def _poll_detail(client: httpx.Client, headers: dict, conv_id: str, predicate, timeout: float = 20.0) -> dict:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        r = client.get(f"{_BASE}/api/v1/conversations/{conv_id}", headers=headers)
        if r.status_code == 200:
            last = r.json()
            if predicate(last):
                return last
        time.sleep(0.3)
    return last or {}


def cmd_smoke(args) -> int:
    global _BASE
    base = args.base_url.rstrip("/")
    _BASE = base
    suffix = uuid.uuid4().hex[:6]
    thread = f"smoke_{suffix}"
    steps: list[dict] = []
    result = {"ok": False, "base_url": base, "steps": steps}

    def record(name: str, ok: bool, detail=None):
        steps.append({"step": name, "ok": bool(ok), **({"detail": detail} if detail is not None else {})})
        if not ok:
            raise AssertionError(f"smoke step failed: {name}: {detail}")

    try:
        with httpx.Client(timeout=20.0) as client:
            r = client.get(base + "/api/v1/health/live")
            record("health_live", r.status_code == 200 and r.json().get("status") == "ok", r.status_code)
            r = client.get(base + "/api/v1/health/ready")
            ready = r.json()
            record("health_ready", r.status_code == 200 and ready.get("checks", {}).get("database") == "ok",
                   ready.get("checks"))
            r = client.get(base + "/api/v1/demo/identities")
            aliases = [i["alias"] for i in r.json().get("items", [])]
            record("demo_identities", "alice_a" in aliases and "manager_a" in aliases, len(aliases))
            r = client.post(base + "/api/v1/demo/session", json={"alias": "alice_a"})
            record("login", r.status_code == 200 and "token" in r.json(), r.status_code)
            token = r.json()["token"]
            H = {"Authorization": f"Bearer {token}"}

            def inbound(mid: str, body: str) -> dict:
                resp = client.post(base + "/api/v1/inbound", headers={**H, "Idempotency-Key": f"smoke-{mid}-{suffix}"}, json={
                    "channel_account": "demo_mail_a", "external_thread_id": thread, "external_message_id": f"{mid}_{suffix}",
                    "external_contact_id": f"buyer_{suffix}", "body": body, "occurred_at": "2026-01-05T09:00:00Z",
                    "contact_name": "Smoke Buyer", "contact_email": f"buyer_{suffix}@buyers.example",
                    "timezone": "Europe/Berlin",
                })
                if resp.status_code != 202:
                    raise AssertionError(f"inbound failed: {resp.status_code} {resp.text[:300]}")
                return resp.json()

            r1 = inbound("m1", "Hi, could you quote 600 black 500 ml stainless bottles?")
            j1 = _poll_job(client, H, r1["job_id"])
            record("inbound_m1_job_done", j1.get("state") == "DONE", j1.get("state"))
            conv_id = r1["conversation_id"]
            d = _poll_detail(client, H, conv_id, lambda x: x.get("requirements_revision", 0) >= 1)
            record("round1_fields_score35", d.get("priority_score") == 35 and d.get("missing") == ["packaging", "destination_country"],
                   {"score": d.get("priority_score"), "missing": d.get("missing")})

            r2 = inbound("m2", "Standard individual boxes, shipping to Germany. Please send a formal quote.")
            j2 = _poll_job(client, H, r2["job_id"])
            record("inbound_m2_job_done", j2.get("state") == "DONE", j2.get("state"))
            d = _poll_detail(client, H, conv_id, lambda x: x.get("priority_score") == 75 and x.get("handoff") is not None)
            total = (d.get("quote_preview") or {}).get("totals") or {}
            record("round2_qualified_score75_total258000",
                   d.get("priority_score") == 75 and total.get("total_minor") == 258000 and (d.get("handoff") or {}).get("status") == "OPEN",
                   {"score": d.get("priority_score"), "total": total.get("total"), "handoff": bool(d.get("handoff"))})

            # create quote -> approve -> issue -> approve draft -> dispatch
            rev = d["requirements_revision"]
            r = client.post(base + f"/api/v1/conversations/{conv_id}/quotes", headers=H,
                            json={"revision": rev, "policy_version": d["quote_preview"]["policy"]["version"]})
            record("quote_create_preview", r.status_code == 201 and r.json()["quote"]["status"] == "PREVIEW", r.status_code)
            q = r.json()["quote"]
            r = client.post(base + f"/api/v1/quotes/{q['id']}/approve", headers=H,
                            json={"content_hash": q["commercial_hash"], "expected_version": q["version"]})
            record("quote_approve", r.status_code == 200 and r.json()["quote"]["status"] == "APPROVED", r.status_code)
            q = r.json()["quote"]
            r = client.post(base + f"/api/v1/quotes/{q['id']}/issue", headers=H, json={"expected_version": q["version"]})
            record("quote_issue", r.status_code == 200 and r.json()["quote"]["status"] == "ISSUED", r.status_code)
            draft = r.json()["draft"]
            r = client.post(base + f"/api/v1/drafts/{draft['id']}/approve", headers=H,
                            json={"content_hash": draft["content_hash"], "expected_version": draft["version"]})
            record("draft_approve", r.status_code == 200 and r.json()["draft"]["status"] == "APPROVED", r.status_code)
            r = client.post(base + f"/api/v1/drafts/{draft['id']}/dispatch", headers=H,
                            json={"content_hash": draft["content_hash"], "expected_version": draft["version"]})
            record("draft_dispatch", r.status_code in (200, 202) and bool(r.json().get("job_id")), r.status_code)
            jd = _poll_job(client, H, r.json()["job_id"])
            record("deliver_job_done", jd.get("state") == "DONE", jd.get("state"))
            d = _poll_detail(client, H, conv_id, lambda x: any(q["status"] == "SENT" for q in x.get("quotes", [])))
            sent_quotes = [q for q in d.get("quotes", []) if q["status"] == "SENT"]
            mode = (d.get("quotes") or [{}])[0].get("status")
            record("quote_delivered_sent", bool(sent_quotes), {"quote_status": mode})
            out_r = client.get(base + "/api/v1/outbox", headers=H, params={"status": "SENT", "limit": 50})
            record("outbox_receipt_visible",
                   any(o.get("conversation_id") == conv_id and o.get("status") == "SENT" for o in out_r.json().get("items", [])),
                   len(out_r.json().get("items", [])))

            # advance demo clock 24h -> follow-up draft appears (worker must be running, embedded by demo serve)
            r = client.post(base + "/api/v1/demo/clock/advance", headers=H, json={"seconds": 86400})
            record("clock_advance_24h", r.status_code == 200, r.status_code)
            d = _poll_detail(client, H, conv_id,
                             lambda x: any(dr["purpose"] == "followup_1" and dr["status"] == "PENDING_APPROVAL" for dr in x.get("drafts", [])),
                             timeout=25)
            fu = [dr for dr in d.get("drafts", []) if dr["purpose"] == "followup_1"]
            record("followup_draft_created", len(fu) == 1 and fu[0]["status"] == "PENDING_APPROVAL",
                   [(x["purpose"], x["status"]) for x in d.get("drafts", [])])

            r = client.get(base + "/api/v1/metrics/summary", headers=H)
            ms = r.json() if r.status_code == 200 else {}
            record("metrics_summary", r.status_code == 200 and (ms.get("funnel") or {}).get("quotes_sent", 0) >= 1,
                   (ms.get("funnel") or {}))

            r = client.get(base + "/", headers=H)
            record("web_ui_served", r.status_code == 200 and "TradeDesk Agent" in r.text, r.status_code)
            result.update({"ok": True, "conversation_id": conv_id, "thread": thread,
                           "checks_passed": sum(1 for s in steps if s["ok"]), "checks_total": len(steps)})
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for s in steps:
            print(("[OK] " if s["ok"] else "[FAIL] ") + s["step"] + (f" -> {s.get('detail')}" if s.get("detail") is not None else ""))
        print("SMOKE:", "PASS" if result["ok"] else "FAIL", f"({result.get('checks_passed', 0)}/{result.get('checks_total', len(steps))})",
              result.get("error", ""))
    return 0 if result["ok"] else 1
