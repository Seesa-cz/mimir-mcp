"""Access checks on the HTTP app that main() serves."""

from dataclasses import replace

import pytest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from mimir import usage
from mimir.server import build_app, main
from test_tools import make_cfg

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "1"}}}
LAN = "192.0.2.10:65501"
LOCAL = "127.0.0.1:65501"


@pytest.fixture
def client(tmp_path):
    clients = []

    def make(bind_host, token):
        cfg = replace(make_cfg(tmp_path), port=65501, bind_host=bind_host, auth_token=token)
        mcp = usage.TrackedFastMCP("t", host=cfg.bind_host, port=cfg.port)

        @mcp.custom_route("/health", methods=["GET"])
        async def health(request):
            return JSONResponse({})

        c = TestClient(build_app(mcp, cfg))
        c.__enter__()
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.__exit__(None, None, None)


def init(client, host, auth=None):
    headers = {"Host": host, "Accept": "application/json, text/event-stream"}
    if auth is not None:
        headers["Authorization"] = auth
    return client.post("/mcp", json=INIT, headers=headers).status_code


def test_all_interfaces_require_token(client):
    c = client("0.0.0.0", "secret")
    for host in (LAN, LOCAL):
        assert init(c, host) == 401
        assert init(c, host, "Bearer wrong") == 401
        assert init(c, host, b"Bearer \xe9") == 401
        assert init(c, host, "Bearer secret") == 200
    assert c.get("/health", headers={"Host": LAN}).status_code == 200


def test_loopback_checks_host(client):
    c = client("127.0.0.1", None)
    assert init(c, LOCAL) == 200
    assert init(c, LAN) == 403


def test_loopback_with_token(client):
    c = client("127.0.0.1", "secret")
    assert init(c, LOCAL) == 401
    assert init(c, LOCAL, "Bearer secret") == 200


def test_no_start_without_token(tmp_path, monkeypatch):
    cfg = replace(make_cfg(tmp_path), bind_host="0.0.0.0")
    monkeypatch.setattr("mimir.server.load_config", lambda: cfg)
    with pytest.raises(RuntimeError, match="MIMIR_AUTH_TOKEN"):
        main()
