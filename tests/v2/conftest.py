"""Fixtures for v2 PostgreSQL integration tests (local protocol stubs on loopback only)."""
from __future__ import annotations

import threading
import time

import httpx
import pytest
import uvicorn

from tests.v2 import pg_utils

pytestmark = pytest.mark.v2


def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(app, port: int):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health/live", trust_env=False, timeout=1).status_code == 200:
                return srv
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    raise RuntimeError(f"stub on {port} failed to start")


@pytest.fixture(scope="session")
def oidc_stub():
    import app.v2.oidc_stub as stub

    port = _free_port()
    srv = _serve(stub.app, port)
    yield {"url": f"http://127.0.0.1:{port}", "port": port, "state": stub.STATE}
    srv.should_exit = True


@pytest.fixture(scope="session")
def graph_stub():
    import app.integrations.graph_stub as gs

    port = _free_port()
    srv = _serve(gs.app, port)
    yield {"url": f"http://127.0.0.1:{port}", "port": port}
    srv.should_exit = True


@pytest.fixture(scope="session")
def erp_stub():
    import app.integrations.erp_stub as erp

    port = _free_port()
    srv = _serve(erp.app, port)
    yield {"url": f"http://127.0.0.1:{port}", "port": port, "state": erp.STATE}
    srv.should_exit = True


@pytest.fixture
def erp_admin(erp_stub):
    base = erp_stub["url"]

    def mode(m: str):
        r = httpx.post(base + "/_admin/mode", json={"mode": m}, trust_env=False, timeout=5)
        assert r.status_code == 200
        return r.json()

    mode("ok")
    return {"base": base, "mode": mode, "state": lambda: httpx.get(base + "/_admin/state", trust_env=False).json()}


@pytest.fixture
def graph_admin(graph_stub):
    base = graph_stub["url"]

    def call(path: str, body: dict | None = None):
        r = httpx.post(base + path, json=body or {}, trust_env=False, timeout=5)
        assert r.status_code == 200, r.text
        return r.json()

    def state():
        return httpx.get(base + "/_admin/state", trust_env=False, timeout=5).json()

    call("/_admin/reset")
    return {"base": base, "call": call, "state": state}


@pytest.fixture
def pg_ctx_factory(tmp_path):
    created = []

    def make(*, seed: bool = True, **overrides):
        ctx, name = pg_utils.make_pg_ctx(tmp_path, seed=seed, **overrides)
        created.append((ctx, name))
        return ctx

    yield make
    for ctx, name in created:
        pg_utils.dispose_pg_ctx(ctx, name)


def pytest_configure(config):
    config.addinivalue_line("markers", "v2: PostgreSQL/v2 production-upgrade integration tests")
