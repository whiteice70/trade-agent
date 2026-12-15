"""T35 browser walkthrough: real UI on a real server (Edge headless via CDP), desktop 1440x900 + mobile 390x844.

Usage: python scripts/ui_smoke.py [--out docs/screenshots] [--port 8099] [--keep-open]
Requires Microsoft Edge (or Chrome) installed locally; uses only stdlib + websockets (bundled with uvicorn[standard]).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from websockets.sync.client import connect  # noqa: E402

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "/usr/bin/google-chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http_json(url: str, method: str = "GET", timeout: float = 5):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def wait_http(url: str, timeout: float = 30) -> None:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.25)
    raise RuntimeError(f"server not ready: {url} ({last})")


class CDP:
    def __init__(self, ws_url: str):
        self.ws = connect(ws_url, max_size=None, open_timeout=10)
        self._id = 0
        self.events: list[dict] = []

    def send(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = json.loads(self.ws.recv(timeout=max(0.1, deadline - time.time())))
            except TimeoutError:
                break
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)
        raise TimeoutError(f"CDP {method} timed out")

    def eval(self, expr: str, await_promise: bool = True):
        r = self.send("Runtime.evaluate", {"expression": expr, "awaitPromise": await_promise, "returnByValue": True})
        if "exceptionDetails" in r:
            raise RuntimeError(f"JS exception: {json.dumps(r['exceptionDetails'])[:600]}")
        return r.get("result", {}).get("value")

    def wait_for(self, js_condition: str, timeout: float = 15, label: str = "") -> None:
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if self.eval(f"Boolean({js_condition})"):
                    return
            except Exception:
                pass
            time.sleep(0.2)
        raise AssertionError(f"UI condition not met within {timeout}s: {label or js_condition}")

    def click_button(self, text: str, scope: str = "#panel-content") -> None:
        js = f"""(() => {{
            const btns = Array.from(document.querySelectorAll({json.dumps(scope + ' button')}));
            const b = btns.find(x => x.textContent.includes({json.dumps(text)}) && !x.disabled);
            if (!b) return false;
            b.click(); return true;
        }})()"""
        if not self.eval(js):
            raise AssertionError(f"button not found or disabled: {text}")
        time.sleep(0.15)

    def screenshot(self, out_path: Path) -> None:
        res = self.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(base64.b64decode(res["data"]))


def set_input(cdp: CDP, selector: str, value: str) -> None:
    js = f"""(() => {{
        const el = document.querySelector({json.dumps(selector)});
        if (!el) return false;
        el.value = {json.dumps(value)};
        el.dispatchEvent(new Event('input', {{bubbles: true}}));
        el.dispatchEvent(new Event('change', {{bubbles: true}}));
        return true;
    }})()"""
    if not cdp.eval(js):
        raise AssertionError(f"input not found: {selector}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/screenshots")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--keep-open", action="store_true")
    args = ap.parse_args()
    out_dir = (BASE_DIR / args.out).resolve() if not Path(args.out).is_absolute() else Path(args.out)
    browser = next((p for p in EDGE_CANDIDATES if Path(p).exists()), None)
    if browser is None:
        print(json.dumps({"ok": False, "error": "no local Edge/Chrome browser found"}))
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="trade_ui_"))
    port = args.port or free_port()
    cdp_port = free_port()
    db_url = "sqlite:///" + (tmp / "ui_demo.sqlite3").as_posix()
    env = os.environ.copy()
    env.update({"APP_ENV": "demo", "MODEL_MODE": "rules", "CLOCK_MODE": "demo", "CHANNEL_MODE": "local_sink",
                "DATABASE_URL": db_url, "MAX_EXTERNAL_COST_USD_PER_DAY": "0", "EXTERNAL_CALLS_ENABLED": "false"})
    py = sys.executable
    proc = None
    browser_proc = None
    cdp = None
    try:
        for cmd in (["migrate", "--json"], ["seed", "--dataset", "trade_demo", "--json"]):
            r = subprocess.run([py, "-m", "app", *cmd], cwd=str(BASE_DIR), env=env, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"setup command failed: {cmd}: {r.stdout} {r.stderr}")
        proc = subprocess.Popen([py, "-m", "app", "serve", "--host", "127.0.0.1", "--port", str(port)], cwd=str(BASE_DIR),
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{port}"
        wait_http(base + "/api/v1/health/live", 40)
        user_data = tmp / "edge_profile"
        browser_proc = subprocess.Popen([
            browser, "--headless=new", f"--remote-debugging-port={cdp_port}", f"--user-data-dir={user_data}",
            "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--hide-scrollbars",
            "--window-size=1440,900", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(80):
            try:
                targets = http_json(f"http://127.0.0.1:{cdp_port}/json/list")
                page = next((t for t in targets if t.get("type") == "page"), None)
                if page:
                    ws_url = page["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ws_url:
            raise RuntimeError("browser devtools endpoint not ready")
        cdp = CDP(ws_url)
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Log.enable")
        cdp.send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        cdp.send("Page.navigate", {"url": base + "/"})
        cdp.wait_for("document.querySelectorAll('#identity-cards .identity-card').length >= 6", 15, "login cards rendered")
        cdp.screenshot(out_dir / "01_login_desktop_1440x900.png")

        # login as alice_a via UI card click
        cdp.eval("document.querySelector('.identity-card[data-alias=\"alice_a\"]').click()")
        cdp.wait_for("!document.querySelector('#app').classList.contains('hidden') && document.querySelector('#clock-badge').textContent.includes('演示时钟')", 15, "app shell visible")
        # new isolated case + round 1 inbound through the UI
        cdp.eval("document.querySelector('#btn-new-case').click()")
        set_input(cdp, "#inbound-body", "Hi, could you quote 600 black 500 ml stainless bottles?")
        cdp.eval("document.querySelector('#btn-send-inbound').click()")
        cdp.wait_for("document.body.innerText.includes('意向 35') && document.body.innerText.includes('需求卡')", 20, "round1 processed (score 35)")
        txt1 = cdp.eval("document.body.innerText")
        assert "600" in txt1 and "BTL-500" in txt1 and "包装" in txt1
        assert "澄清草稿" in txt1
        cdp.screenshot(out_dir / "02_round1_clarification_1440x900.png")

        # round 2
        set_input(cdp, "#inbound-body", "Standard individual boxes, shipping to Germany. Please send a formal quote.")
        cdp.eval("document.querySelector('#btn-send-inbound').click()")
        cdp.wait_for("document.body.innerText.includes('意向 75') && document.body.innerText.includes('交接卡')", 20, "round2 processed (score 75 + handoff)")
        cdp.wait_for("document.body.innerText.includes('2,580.00') && document.body.innerText.includes('30 箱')", 10, "handoff summary shows 2,580.00 and 30 cartons")
        cdp.screenshot(out_dir / "03_round2_handoff_1440x900.png")

        # quote Q1: create -> approve -> issue -> approve draft -> dispatch through UI buttons
        cdp.click_button("创建报价候选")
        cdp.wait_for("document.body.innerText.includes('Q1') && document.body.innerText.includes('批准报价')", 12, "quote Q1 PREVIEW rendered")
        cdp.screenshot(out_dir / "04_quote_preview_1440x900.png")
        cdp.click_button("批准报价")
        cdp.wait_for("document.body.innerText.includes('签发并生成外发草稿')", 12, "quote APPROVED")
        cdp.click_button("签发并生成外发草稿")
        cdp.wait_for("document.body.innerText.includes('报价外发草稿') && document.body.innerText.includes('批准草稿')", 12, "quote ISSUED + draft")
        cdp.click_button("批准草稿")
        cdp.wait_for("Array.from(document.querySelectorAll('#panel-content button')).some(b => b.textContent.includes('投递到模拟箱') && !b.disabled)", 12, "draft APPROVED")
        cdp.click_button("投递到模拟箱")
        cdp.wait_for("document.body.innerText.includes('已投递') && document.body.innerText.includes('Q1')", 20, "outbox delivered + quote SENT")
        cdp.wait_for("document.body.innerText.includes('待客户回复') || document.body.innerText.includes('等待回复') || document.body.innerText.includes('已报价')", 10, "stage QUOTED")
        cdp.screenshot(out_dir / "05_quote_sent_1440x900.png")

        # advance demo clock 24h -> exactly one pending follow-up draft appears
        cdp.eval("document.querySelector('#btn-advance-24h').click()")
        cdp.wait_for("document.body.innerText.includes('第一次跟进草稿') && document.body.innerText.includes('PENDING_APPROVAL')", 25, "follow-up draft after +24h")
        cdp.screenshot(out_dir / "06_followup_draft_1440x900.png")

        # mobile 390x844 checks: layout switches via tabs, no horizontal overflow, key amounts readable
        cdp.send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        time.sleep(0.6)
        cdp.eval("document.querySelector('.mobile-tabs button[data-mobile=\"chat\"]').click()")
        time.sleep(0.5)
        assert cdp.eval("document.querySelector('.layout').dataset.view") == "chat"
        overflow_chat = cdp.eval("document.documentElement.scrollWidth - window.innerWidth")
        cdp.screenshot(out_dir / "07_mobile_chat_390x844.png")
        cdp.eval("document.querySelector('.mobile-tabs button[data-mobile=\"panel\"]').click()")
        time.sleep(0.5)
        assert cdp.eval("document.querySelector('.layout').dataset.view") == "panel"
        panel_text = cdp.eval("document.querySelector('#panel-content').innerText")
        assert "需求卡" in panel_text and "报价卡" in panel_text and "第一次跟进草稿" in panel_text
        assert "2580.00" in panel_text or "2,580.00" in panel_text
        overflow_panel = cdp.eval("document.documentElement.scrollWidth - window.innerWidth")
        cdp.screenshot(out_dir / "08_mobile_panel_390x844.png")
        cdp.eval("document.querySelector('.mobile-tabs button[data-mobile=\"inbox\"]').click()")
        time.sleep(0.5)
        cdp.screenshot(out_dir / "09_mobile_inbox_390x844.png")
        assert overflow_chat <= 2 and overflow_panel <= 2, (overflow_chat, overflow_panel)

        # page error collection
        errors = []
        for ev in cdp.events:
            if ev.get("method") == "Runtime.exceptionThrown":
                errors.append(ev["params"].get("exceptionDetails", {}).get("text", "exception"))
            if ev.get("method") == "Runtime.consoleAPICalled" and ev["params"].get("type") == "error":
                errors.append("console.error")
        assert not errors, errors

        result = {
            "ok": True, "base_url": base, "screenshots": sorted(p.name for p in out_dir.glob("*.png")),
            "checks": ["login", "round1_score_35", "round2_score_75_handoff_2580_30cartons", "quote_create_approve_issue",
                       "draft_approve_dispatch_delivered", "clock_advance_24h_followup_draft",
                       "mobile_390x844_tabs_no_overflow", "no_page_errors"],
            "overflow_px": {"chat": overflow_chat, "panel": overflow_panel},
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.keep_open:
            input("press enter to close...")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    finally:
        try:
            if cdp is not None:
                cdp.ws.close()
        except Exception:
            pass
        for p in (browser_proc, proc):
            if p is not None:
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
