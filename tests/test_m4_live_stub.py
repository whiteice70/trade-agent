"""M4 live-adapter protocol tests against a local OpenAI-compatible HTTP stub (no real model, no external network)."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.api.app import create_app
from app.models import Run, Usage
from app.worker.runner import drain
from tests.conftest import make_ctx
from tests.helpers import Api, detail, send_inbound

VALID_EXTRACTION = {
    "schema_version": 1, "language": "en", "intent": "request_quote",
    "changes": [
        {"field": "quantity", "value": 600, "source": "M1", "span": "600", "op": "set"},
        {"field": "capacity_ml", "value": 500, "source": "M1", "span": "500 ml", "op": "set"},
        {"field": "color", "value": "black", "source": "M1", "span": "black", "op": "set"},
        {"field": "sku", "value": "BTL-500", "source": "M1", "span": "stainless bottles", "op": "set"},
    ],
    "signals": [], "risks": [], "suggested_action": "prepare_quote", "clarification_fields": [],
}


class StubState:
    mode = "ok"
    calls: list[dict] = []
    fail_first = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence test output
        return

    def _send(self, code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        body = json.loads(raw)
        StubState.calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        mode = StubState.mode
        if mode == "auth":
            self._send(401, {"error": {"message": "invalid api key"}})
            return
        if mode == "500":
            self._send(500, {"error": {"message": "upstream error"}})
            return
        if mode == "slow":
            time.sleep(1.8)
            self._send(200, {"choices": [{"message": {"content": json.dumps(VALID_EXTRACTION)}}],
                             "usage": {"prompt_tokens": 123, "completion_tokens": 45}})
            return
        if mode == "bad_json" or (mode == "bad_once" and len(StubState.calls) == 1):
            content = "this is not json {"
        else:
            content = json.dumps(VALID_EXTRACTION)
        self._send(200, {"choices": [{"message": {"role": "assistant", "content": content}}],
                         "usage": {"prompt_tokens": 123, "completion_tokens": 45}})


@pytest.fixture
def stub_server():
    StubState.mode = "ok"
    StubState.calls = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _live_ctx(tmp_path, base_url, **over):
    params = dict(model_mode="live", model_base_url=base_url, model_name="stub-model", model_api_key="sk-local-stub",
                  external_calls_enabled=True, max_external_cost_usd_per_day=5.0, model_timeout_seconds=2)
    params.update(over)
    ctx = make_ctx(tmp_path, **params)
    api = Api(create_app(ctx.settings, ctx))
    return ctx, api


def test_live_stub_success_request_shape_usage_and_cost(tmp_path, stub_server):
    ctx, api = _live_ctx(tmp_path, stub_server)
    try:
        r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live", contact="buyer_live")
        d = detail(api, r["conversation_id"])
        f = d["requirement"]["fields"]
        assert (f["quantity"], f["capacity_ml"], f["color"], f["sku"]) == (600, 500, "black", "BTL-500")
        dec = d["decisions"][0]
        assert dec["model_mode"] == "live" and dec["model_name"] == "stub-model"
        assert dec["validation"]["attempts"] == 1 and dec["validation"]["degraded"] is False
        assert len(StubState.calls) == 1
        call = StubState.calls[0]
        assert call["path"] == "/v1/chat/completions"
        assert call["auth"] == "Bearer sk-local-stub"
        assert call["body"]["model"] == "stub-model"
        assert call["body"]["response_format"] == {"type": "json_object"}
        assert call["body"]["messages"][0]["role"] == "system" and "只输出" in call["body"]["messages"][0]["content"]
        user_msg = call["body"]["messages"][1]["content"]
        assert "[M1]" in user_msg and "600 black 500 ml stainless bottles" in user_msg
        # only necessary business fields are sent: no price tables or internal margin notes
        sent = json.dumps(call["body"], ensure_ascii=False)
        assert "毛利" not in sent and "unit_price" not in sent and "TENANT_B_ONLY" not in sent
        with ctx.db.session() as db:
            run = db.query(Run).filter(Run.conversation_id == r["conversation_id"]).one()
            assert run.model_mode == "live" and run.calls == 1 and run.status == "OK"
            assert run.input_tokens == 123 and run.output_tokens == 45
            assert run.cost_source == "estimated" and run.cost_micros and run.cost_micros > 0
            usage = db.query(Usage).filter(Usage.run_id == run.id).one()
            assert usage.cost_source == "estimated" and usage.cost_micros == run.cost_micros
            assert usage.input_tokens == 123 and usage.output_tokens == 45
            expected = int(round((123 / 1000) * 0.001 * 1_000_000 + (45 / 1000) * 0.002 * 1_000_000))
            assert run.cost_micros == expected
        # secrets never appear in runtime logs
        logs = (ctx.settings.log_dir / "app.jsonl").read_text(encoding="utf-8")
        assert "sk-local-stub" not in logs
    finally:
        ctx.close()


def test_live_stub_invalid_json_is_repaired_once(tmp_path, stub_server):
    StubState.mode = "bad_once"
    ctx, api = _live_ctx(tmp_path, stub_server)
    try:
        r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live2", contact="buyer_live2")
        d = detail(api, r["conversation_id"])
        assert d["requirement"]["fields"]["quantity"] == 600
        dec = d["decisions"][0]
        assert dec["model_mode"] == "live" and dec["validation"]["attempts"] == 2
        assert len(StubState.calls) == 2
        assert "修正后的合法 JSON" in StubState.calls[1]["body"]["messages"][-1]["content"]
        with ctx.db.session() as db:
            run = db.query(Run).filter(Run.conversation_id == r["conversation_id"]).one()
            assert run.calls == 2 and run.status == "OK"
            assert run.input_tokens == 246 and run.output_tokens == 90
    finally:
        ctx.close()


def test_live_stub_timeout_degrades_with_unknown_cost(tmp_path, stub_server):
    StubState.mode = "slow"
    ctx, api = _live_ctx(tmp_path, stub_server, model_timeout_seconds=1)
    try:
        r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live3", contact="buyer_live3")
        d = detail(api, r["conversation_id"])
        # deterministic rules fallback still processes the message; no dangerous side effects
        assert d["requirement"]["fields"]["quantity"] == 600 and d["requirement"]["fields"]["sku"] == "BTL-500"
        dec = d["decisions"][0]
        assert dec["model_mode"] == "rules" and "MODEL_TIMEOUT_FALLBACK" in dec["reason_codes"]
        assert len(StubState.calls) == 1  # bounded: did not exceed the turn time budget
        with ctx.db.session() as db:
            run = db.query(Run).filter(Run.conversation_id == r["conversation_id"]).one()
            assert run.status == "DEGRADED" and run.cost_micros is None and run.cost_source == "unknown"
            usage = db.query(Usage).filter(Usage.run_id == run.id).one()
            assert usage.cost_source == "unknown" and usage.cost_micros is None  # unknown cost is never recorded as 0
    finally:
        time.sleep(0.9)
        ctx.close()


def test_live_stub_auth_failure_is_not_retried(tmp_path, stub_server):
    StubState.mode = "auth"
    ctx, api = _live_ctx(tmp_path, stub_server)
    try:
        r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live4", contact="buyer_live4")
        d = detail(api, r["conversation_id"])
        dec = d["decisions"][0]
        assert dec["model_mode"] == "rules" and "MODEL_AUTH_FAILED_FALLBACK" in dec["reason_codes"]
        assert len(StubState.calls) == 1  # auth failures are never retried
        assert d["requirement"]["fields"]["quantity"] == 600
    finally:
        ctx.close()


def test_live_stub_5xx_retries_bounded_then_degrades(tmp_path, stub_server):
    StubState.mode = "500"
    ctx, api = _live_ctx(tmp_path, stub_server)
    try:
        r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live5", contact="buyer_live5")
        d = detail(api, r["conversation_id"])
        dec = d["decisions"][0]
        assert dec["model_mode"] == "rules" and "MODEL_HTTP_5XX_FALLBACK" in dec["reason_codes"]
        assert len(StubState.calls) == 2  # one retry with backoff, then stop
        with ctx.db.session() as db:
            run = db.query(Run).filter(Run.conversation_id == r["conversation_id"]).one()
            assert run.status == "DEGRADED" and run.cost_micros is None and run.cost_source == "unknown"
    finally:
        ctx.close()


def test_live_budget_zero_and_unknown_price_block_external_calls(tmp_path, stub_server):
    ctx, api = _live_ctx(tmp_path, stub_server, max_external_cost_usd_per_day=0.0)
    try:
        r = send_inbound(api, ctx, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live6", contact="buyer_live6")
        d = detail(api, r["conversation_id"])
        dec = d["decisions"][0]
        assert dec["model_mode"] == "rules" and "MODEL_UNAVAILABLE:BUDGET_ZERO" in dec["reason_codes"]
        assert StubState.calls == []
        assert d["requirement"]["fields"]["quantity"] == 600
        with ctx.db.session() as db:
            run = db.query(Run).filter(Run.conversation_id == r["conversation_id"]).one()
            assert run.calls == 0 and run.cost_source == "no_external_call" and run.cost_micros == 0
            assert db.query(Usage).filter(Usage.run_id == run.id).count() == 0
    finally:
        ctx.close()
    # model without configured pricing -> external calls paused (PRICE_UNKNOWN), no request sent
    StubState.calls = []
    ctx2, api2 = _live_ctx(tmp_path / "unknown", stub_server, model_name="unpriced-model")
    try:
        r = send_inbound(api2, ctx2, "m_001", "Hi, could you quote 600 black 500 ml stainless bottles?", thread="t_live7", contact="buyer_live7")
        d = detail(api2, r["conversation_id"])
        dec = d["decisions"][0]
        assert "MODEL_UNAVAILABLE:PRICE_UNKNOWN" in dec["reason_codes"] and StubState.calls == []
        assert d["requirement"]["fields"]["quantity"] == 600
    finally:
        ctx2.close()
