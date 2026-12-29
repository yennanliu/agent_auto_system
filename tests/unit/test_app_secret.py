"""With the public default APP_SECRET the server must only answer this machine."""
import os
import subprocess
import sys

import pytest
from httpx import ASGITransport, AsyncClient

from src import app_secret as a


async def _ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _get(client="127.0.0.1", host="localhost:8000", headers=None):
    transport = ASGITransport(app=a.LocalOnlyGuard(_ok), client=(client, 1234))
    async with AsyncClient(transport=transport, base_url="http://localhost") as c:
        return await c.get("/", headers={"Host": host, **(headers or {})})


@pytest.mark.parametrize("client,host", [
    ("127.0.0.1", "localhost:8000"), ("127.0.0.1", "127.0.0.1:8137"),
    ("::1", "[::1]:8000"), ("::ffff:127.0.0.1", "LOCALHOST"),
])
async def test_this_machine_is_served(client, host):
    assert (await _get(client, host)).status_code == 200


@pytest.mark.parametrize("client,host,headers", [
    ("192.168.1.20", "192.168.1.5:8000", {}),             # LAN
    ("172.17.0.1", "localhost:8000", {}),                 # Docker port mapping
    ("192.168.1.20", "localhost:8000", {}),               # spoofed Host
    ("127.0.0.1", "abc.ngrok.app", {}),                   # tunnel keeping the Host
    ("127.0.0.1", "localhost.evil.example", {}),
    ("127.0.0.1", "localhost:8000", {"X-Forwarded-For": "203.0.113.9"}),  # proxy
    ("127.0.0.1", "localhost:8000", {"Forwarded": "for=203.0.113.9"}),
    ("testclient", "localhost:8000", {}),                 # unknown peer
])
async def test_everyone_else_is_refused(client, host, headers):
    r = await _get(client, host, headers)
    assert r.status_code == 503
    assert "APP_SECRET" in r.json()["detail"]


def test_missing_peer_or_host_counts_as_remote():
    assert not a.is_local_request({"type": "http", "client": None,
                                   "headers": [(b"host", b"localhost")]})
    assert not a.is_local_request({"type": "http", "client": ("127.0.0.1", 1), "headers": []})


async def test_websocket_is_closed_and_lifespan_passes():
    sent, reached = [], []

    async def app(scope, _r, _s): reached.append(scope["type"])
    async def send(m): sent.append(m)
    guard = a.LocalOnlyGuard(app)
    await guard({"type": "websocket", "client": ("10.0.0.1", 1), "headers": []}, None, send)
    await guard({"type": "lifespan"}, None, send)
    assert sent == [{"type": "websocket.close", "code": 1008}] and reached == ["lifespan"]


@pytest.mark.parametrize("value", [None, "", "  ", a.DEV_SECRET])
def test_unset_blank_and_default_are_insecure(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("APP_SECRET", raising=False)
    else:
        monkeypatch.setenv("APP_SECRET", value)
    assert a.is_insecure(a.get_app_secret())


@pytest.mark.parametrize("secret,guarded", [("", True), (a.DEV_SECRET, True), ("real", False)])
def test_app_installs_the_guard_outermost_only_when_needed(secret, guarded):
    code = ("from src.main import app; from src.app_secret import LocalOnlyGuard as G; "
            "m = [x.cls for x in app.user_middleware]; print('GUARD', G in m, m[0] is G)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         env={**os.environ, "APP_SECRET": secret, "DATABASE_URL": "sqlite://"})
    assert f"GUARD {guarded} {guarded}" in out.stdout, out.stderr[-2000:]
