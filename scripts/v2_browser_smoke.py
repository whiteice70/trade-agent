"""M5 browser walkthrough of the Next.js workbench (Edge/Chrome headless via CDP): desktop + mobile screenshots.

Assumes a built Next.js app at apps/web/.next and starts its own isolated SQLite demo API + `next start`.
Usage: python scripts/v2_browser_smoke.py [--out docs/screenshots_v2]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "scripts"))

from ui_smoke import CDP, EDGE_CANDIDATES, free_port, http_json, wait_http  # noqa: E402


def wait_text(cdp: CDP, text: str, timeout: float = 20, label: str = "") -> None:
    cdp.wait_for(f"document.body.innerText.includes({json.dumps(text)})", timeout, label or text)


def click(cdp: CDP, selector: str) -> None:
    ok = cdp.eval(f"""(() => {{ const el = document.querySelector({json.dumps(selector)}); if (!el || el.disabled) return false; el.click(); return true; }})()""")
    if not ok:
        raise AssertionError(f"element not clickable: {selector}")


def click_text(cdp: CDP, text: str, selector: str = "button") -> None:
    ok = cdp.eval(f"""(() => {{ const b = Array.from(document.querySelectorAll({json.dumps(selector)})).find(x => x.textContent.includes({json.dumps(text)}) && !x.disabled); if (!b) return false; b.click(); return true; }})()""")
    if not ok:
        raise AssertionError(f"button not clickable: {text}")


def set_field(cdp: CDP, selector: str, value: str) -> None:
    # React controlled inputs need the native setter + input event
    ok = cdp.eval(f"""(() => {{
        const el = document.querySelector({json.dumps(selector)});
        if (!el) return false;
        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, {json.dumps(value)});
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        return true;
    }})()""")
    if not ok:
        raise AssertionError(f"field not found: {selector}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/screenshots_v2")
    ap.add_argument("--report", default="docs/reports/ui_v2_smoke.json")
    args = ap.parse_args()
    out_dir = (BASE_DIR / args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = (BASE_DIR / args.report).resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    browser = next((p for p in EDGE_CANDIDATES if Path(p).exists()), None)
    if browser is None:
        print(json.dumps({"ok": False, "error": "no local Edge/Chrome found"}))
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="trade_v2_ui_"))
    api_port = 8080  # must match the API_ORIGIN baked into Next rewrites at build time
    web_port = free_port()
    cdp_port = free_port()
    db_url = "sqlite:///" + (tmp / "ui_demo.sqlite3").as_posix()
    env = os.environ.copy()
    env.update({"APP_ENV": "demo", "MODEL_MODE": "rules", "CLOCK_MODE": "demo", "CHANNEL_MODE": "local_sink",
                "DATABASE_URL": db_url, "MAX_EXTERNAL_COST_USD_PER_DAY": "0", "EXTERNAL_CALLS_ENABLED": "false",
                "METRICS_ENABLED": "true", "RELEASE_VERSION": "v2-ui-smoke"})
    py = sys.executable
    api_proc = web_proc = browser_proc = None
    cdp = None
    report: dict = {"ok": False, "steps": [], "screenshots": [], "console_exceptions": []}
    try:
        for cmd in (["migrate", "--json"], ["seed", "--dataset", "trade_demo", "--json"]):
            r = subprocess.run([py, "-m", "app", *cmd], cwd=str(BASE_DIR), env=env, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"setup failed: {cmd}: {r.stdout[-500:]} {r.stderr[-500:]}")
        api_proc = subprocess.Popen([py, "-m", "app", "serve", "--host", "127.0.0.1", "--port", str(api_port)],
                                    cwd=str(BASE_DIR), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        api_base = f"http://127.0.0.1:{api_port}"
        wait_http(api_base + "/api/v1/health/live", 45)
        web_env = os.environ.copy()
        web_env.update({"API_ORIGIN": api_base, "NODE_ENV": "production", "NEXT_TELEMETRY_DISABLED": "1"})
        web_env.pop("NODE_OPTIONS", None)
        node = shutil_which_node()
        web_proc = subprocess.Popen([node, "node_modules/next/dist/bin/next", "start", "-p", str(web_port)],
                                    cwd=str(BASE_DIR / "apps" / "web"), env=web_env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        web_base = f"http://127.0.0.1:{web_port}"
        wait_http(web_base + "/login", 45)
        report["base"] = web_base

        user_data = tmp / "edge_profile"
        browser_proc = subprocess.Popen([
            browser, "--headless=new", f"--remote-debugging-port={cdp_port}", f"--user-data-dir={user_data}",
            "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--hide-scrollbars",
            "--window-size=1440,900", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(100):
            try:
                page = next((t for t in http_json(f"http://127.0.0.1:{cdp_port}/json/list") if t.get("type") == "page"), None)
                if page:
                    ws_url = page["webSocketDebuggerUrl"]
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.25)
        if not ws_url:
            raise RuntimeError("browser devtools not ready")
        cdp = CDP(ws_url)
        for m in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
            cdp.send(m)
        cdp.send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})

        def shot(name: str):
            p = out_dir / name
            cdp.screenshot(p)
            report["screenshots"].append(str(p.relative_to(BASE_DIR)).replace("\\", "/"))
            report["steps"].append({"step": "screenshot", "name": name})

        cdp.send("Page.navigate", {"url": web_base + "/login"})
        cdp.wait_for("document.body.innerText.includes('alice_a')", 20, "login page identities")
        shot("01_login_1440x900.png")
        click_text(cdp, "alice_a", ".identity")
        cdp.wait_for("location.pathname === '/workbench' && document.body.innerText.includes('演示控制')", 20, "workbench loaded")
        cdp.wait_for("document.body.innerText.includes('模型：rules')", 10, "me header")
        shot("02_workbench_empty_1440x900.png")

        # real UI flow: new case -> second message -> quote -> approve -> issue -> draft edit conflict -> approve -> dispatch
        click(cdp, "[data-testid=demo-new-case]")
        wait_text(cdp, "客户来信", 20, "first inbound visible")
        wait_text(cdp, "review_clarification", 15, "clarification next action")
        click(cdp, "[data-testid=demo-inject-boxes]")
        wait_text(cdp, "Standard individual boxes", 20, "second inbound visible")
        wait_text(cdp, "2,580.00", 20, "quote preview total 2,580.00")
        wait_text(cdp, "30 箱", 10, "cartons 30")
        shot("03_round2_quote_preview_1440x900.png")

        click(cdp, "[data-testid=create-quote]")
        cdp.wait_for("document.body.innerText.includes('批准报价（核验总额）')", 20, "quote PREVIEW action")
        click_text(cdp, "批准报价（核验总额）")
        cdp.wait_for("document.body.innerText.includes('签发并生成待审草稿')", 20, "quote APPROVED action")
        click_text(cdp, "签发并生成待审草稿")
        cdp.wait_for("document.body.innerText.includes('批准草稿')", 20, "draft pending approval")
        wait_text(cdp, "2,580.00", 10, "issued quote total")

        # open draft editor; concurrently modify the draft through the real API; save -> 409 must keep local text
        edit_sel = "[data-testid^=edit-draft-]"
        cdp.wait_for(f"document.querySelector({json.dumps(edit_sel)}) !== null", 10, "draft edit button")
        draft_id = cdp.eval(f"document.querySelector({json.dumps(edit_sel)}).getAttribute('data-testid').replace('edit-draft-', '')")
        conv_id = cdp.eval("(() => { const b = document.querySelector('[data-testid^=conv-]'); return b ? b.getAttribute('data-testid').replace('conv-', '') : null; })()")
        click(cdp, edit_sel)
        cdp.wait_for("document.querySelector('[data-testid=draft-editor]') !== null", 10, "draft editor open")
        base_content = cdp.eval(f"""(async () => {{
            const detail = await (await fetch('/api/v2/conversations/{conv_id}', {{credentials: 'include'}})).json();
            return detail.drafts.find(x => x.id === '{draft_id}').content;
        }})()""")
        local_text = base_content + "\n\n[LOCAL UNSAVED EDIT - must survive 409]"
        set_field(cdp, "[data-testid=draft-editor]", local_text)
        # concurrent edit from "another tab" via the same cookie-authenticated API (append a line, keep protected facts)
        server_text = base_content + "\n\n[CONCURRENT SERVER VERSION]"
        res = cdp.eval(f"""(async () => {{
            const me = await (await fetch('/api/v2/me', {{credentials: 'include'}})).json();
            const detail = await (await fetch('/api/v2/conversations/{conv_id}', {{credentials: 'include'}})).json();
            const d = detail.drafts.find(x => x.id === '{draft_id}');
            const r = await fetch('/api/v1/drafts/{draft_id}', {{method: 'PATCH', credentials: 'include',
                headers: {{'Content-Type': 'application/json', 'X-CSRF-Token': me.csrf_token}},
                body: JSON.stringify({{content: {json.dumps(server_text)}, expected_version: d.version}})}});
            const j = await r.json();
            return {{status: r.status, version: j.version, content: j.content, draft_status: d.status, draft_version: d.version, resp: j}};
        }})()""")
        assert res["status"] == 200 and "[CONCURRENT SERVER VERSION]" in res["content"], res
        report["steps"].append({"step": "concurrent_edit_applied", "draft_version": res["version"]})
        click_text(cdp, "保存草稿")
        cdp.wait_for("document.querySelector('[data-testid=draft-conflict]') !== null", 15, "409 conflict banner shown")
        kept = cdp.eval("document.querySelector('[data-testid=draft-editor]').value")
        assert "[LOCAL UNSAVED EDIT - must survive 409]" in kept, kept
        conflict_text = cdp.eval("document.querySelector('[data-testid=draft-conflict]').innerText")
        assert "[CONCURRENT SERVER VERSION]" in conflict_text
        report["steps"].append({"step": "draft_conflict_preserved_local_text", "ok": True})
        shot("04_draft_conflict_409_1440x900.png")
        click_text(cdp, "放弃本地修改")
        cdp.wait_for("document.querySelector('[data-testid=draft-editor]') === null", 10, "editor closed")
        # the refreshed draft shows the concurrent SERVER version; approve + dispatch it
        wait_text(cdp, "[CONCURRENT SERVER VERSION]", 10, "server draft version shown after refresh")
        click_text(cdp, "批准草稿")
        cdp.wait_for("document.body.innerText.includes('批准投递（受控渠道）')", 20, "draft APPROVED action")
        click_text(cdp, "批准投递（受控渠道）")
        cdp.wait_for("document.body.innerText.includes('已进入投递队列') || document.body.innerText.includes('SENT')", 15, "dispatch queued")
        cdp.wait_for("Array.from(document.querySelectorAll('[data-testid^=delivery-]')).some(el => /^delivery-[0-9a-f]{24}$/.test(el.getAttribute('data-testid')||'') && el.innerText.includes('SENT'))", 25, "delivery SENT after worker")
        click_text(cdp, "查看回执证据")
        cdp.wait_for("document.querySelector('[data-testid=delivery-detail]') !== null", 10, "delivery evidence shown")
        detail_text = cdp.eval("document.querySelector('[data-testid=delivery-detail]').innerText")
        assert "SENT" in detail_text and "simulated_sink_receipt" in detail_text, detail_text
        # show evidence/trace of the latest decision
        click(cdp, "[data-testid=view-evidence]")
        cdp.wait_for("document.querySelector('[data-testid=evidence-box]') !== null", 10, "evidence box")
        shot("05_delivery_sent_evidence_1440x900.png")
        report["steps"].append({"step": "desktop_flow_complete", "ok": True})

        # desktop overflow check
        overflow_desktop = cdp.eval("document.documentElement.scrollWidth - window.innerWidth")
        report["desktop_overflow_px"] = overflow_desktop

        # mobile 390x844
        cdp.send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        cdp.send("Page.reload", {"ignoreCache": True})
        cdp.wait_for("document.body.innerText.includes('对话') && document.querySelector('[data-testid=tab-req]') !== null", 25, "mobile workbench loaded")
        cdp.wait_for("document.querySelector('[data-testid=conv-header]') !== null", 15, "detail loaded on mobile")
        overflow_mobile = cdp.eval("document.documentElement.scrollWidth - window.innerWidth")
        report["mobile_overflow_px"] = overflow_mobile
        assert overflow_mobile <= 1, f"mobile horizontal overflow: {overflow_mobile}px"
        shot("06_mobile_conversation_390x844.png")
        click(cdp, "[data-testid=tab-req]")
        cdp.wait_for("document.querySelector('[data-testid=requirement-card]').offsetParent !== null", 10, "requirements tab visible")
        shot("07_mobile_requirements_390x844.png")
        click(cdp, "[data-testid=tab-todo]")
        cdp.wait_for("document.querySelector('[data-testid=delivery-card]').offsetParent !== null", 10, "todo tab visible")
        shot("08_mobile_delivery_390x844.png")
        report["steps"].append({"step": "mobile_flow_complete", "ok": True})

        # console/runtime exceptions collected by CDP
        exceptions = [e for e in cdp.events if e.get("method") == "Runtime.exceptionThrown"]
        report["console_exceptions"] = [json.dumps(e.get("params", {}).get("exceptionDetails", {}), ensure_ascii=False)[:300] for e in exceptions]
        assert not exceptions, report["console_exceptions"]
        report["ok"] = True
        return 0
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
        try:
            if cdp is not None:
                report["page_text"] = cdp.eval("document.body.innerText.slice(0, 2000)")
                cdp.screenshot(out_dir / "99_failure.png")
        except Exception:  # noqa: BLE001
            pass
        return 1
    finally:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        for p in (web_proc, api_proc, browser_proc):
            if p is not None:
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
        print(json.dumps({k: v for k, v in report.items() if k != "page_text"}, ensure_ascii=False)[:1800])


def shutil_which_node() -> str:
    import shutil

    node = shutil.which("node")
    if not node:
        raise RuntimeError("node not found on PATH")
    return node


if __name__ == "__main__":
    raise SystemExit(main())
