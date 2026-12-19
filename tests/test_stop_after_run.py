"""19 Dec, Sim Hours' advice after the outage: "Once a run is closed or its token returns 401 or expired, stop polling
and calling with it." Every harness restart brought back the apps of all our closed runs (25 processes), and they
kept calling the world with expired tokens (401 Unauthorized) for as long as the harness ran."""
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from harness import deploy
from harness.world import World, WorldError


def _product(pid, expires_at):
    return {"product_id": pid, "live_version": "1.0.0",
            "data": {"world_url": "http://w", "app_token": "t", "expires_at": expires_at}}


def test_restore_skips_products_whose_run_has_ended(monkeypatch):
    started = []
    monkeypatch.setattr(deploy.store, "all_products", lambda: [_product("old", "2026-12-16T15:32:56Z"),
                                                                _product("live", "2999-01-01T00:00:00Z"),
                                                                _product("no-expiry", None)])
    monkeypatch.setattr(deploy.store, "get_version", lambda pid, v: {"port": 1, "app_dir": "/tmp"})
    monkeypatch.setattr(deploy, "start", lambda pid, *a, **k: started.append(pid))

    async def healthy(*a, **k):
        return None
    monkeypatch.setattr(deploy, "wait_healthy", healthy)
    asyncio.run(deploy.restore())
    assert started == ["live", "no-expiry"]


class _Expired(BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):  # noqa: N802
        type(self).hits += 1
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = b'{"error": "token expired"}'
        self.send_response(401)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.send_response(405)
        self.end_headers()

    do_DELETE = do_GET

    def log_message(self, *a):
        pass


@pytest.fixture
def expired_world():
    _Expired.hits = 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Expired)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/api/mcp"
    srv.shutdown()


def test_after_a_401_the_world_is_not_called_again_for_a_while(expired_world):
    w = World(expired_world, "old-token", label="app:test")
    w._schemas = {}
    with pytest.raises(WorldError):
        asyncio.run(w.call("teamchat_get_approval", {"approval_id": "a1"}, retries=0))
    hits = _Expired.hits
    assert hits >= 1
    with pytest.raises(WorldError) as e:
        asyncio.run(w.call("teamchat_get_approval", {"approval_id": "a1"}, retries=4))
    assert _Expired.hits == hits            # refused locally, Sim Hours not called
    assert not e.value.transient and "401" in e.value.message
    with pytest.raises(Exception):
        asyncio.run(w.list_tools())
    assert _Expired.hits == hits
