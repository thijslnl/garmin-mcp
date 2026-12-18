"""Both ways to connect: OAuth over HTTP, and stdio."""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pyotp
import pytest
import uvicorn

from garmin_mcp import settings
from garmin_mcp.auth import AuthStore, hash_password, revoke_all
from garmin_mcp.http_app import build_app
from garmin_mcp.server import TOOLS

PW, SECRET = "correct horse battery staple", pyotp.random_base32()
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
BASE = [""]
NAMES = {f.__name__ for f in TOOLS}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def req(method, path, data=None, headers=None, form=False):
    h = dict(headers or {})
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE[0] + path, data=body, method=method, headers=h)
    try:
        resp = opener.open(r, timeout=20)
        return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def mcp_call(token, method, params=None, rid=1):
    s, h, b = req("POST", "/mcp", {"jsonrpc": "2.0", "id": rid, "method": method,
                                   "params": params or {}},
                  {"Authorization": f"Bearer {token}",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2025-06-18"})
    return s, (json.loads(b) if b.startswith("{") else b)


def pkce():
    v = secrets.token_urlsafe(48)
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
    return v, c


def authorize(client_id, challenge, state="st8"):
    q = urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "scope": "garmin.read", "resource": "http://localhost:8790/mcp"})
    s, h, _ = req("GET", f"/authorize?{q}")
    assert s in (302, 307), (s, h)
    loc = h["location"]
    assert loc.startswith("http://localhost:8790/login?req="), loc
    return urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["req"][0]


@pytest.fixture
def auth_store(filled):
    store = AuthStore()
    store.execute("INSERT INTO owner (id, password_hash, totp_secret) VALUES (1, ?, ?)",
                  (hash_password(PW), SECRET))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(build_app(store), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    BASE[0] = f"http://127.0.0.1:{port}"
    yield store
    server.should_exit = True
    thread.join(5)


def register(uri=CALLBACK):
    s, _, b = req("POST", "/register", {
        "redirect_uris": [uri], "token_endpoint_auth_method": "none", "client_name": "Claude",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    return s, json.loads(b).get("client_id")


def login(rid, password=PW, code=None):
    return req("POST", "/login", {"req": rid, "password": password, "action": "allow",
                                  "totp": code or pyotp.TOTP(SECRET).now()}, form=True)


def connect(store):
    """The whole flow; returns (client id, token answer, token form)."""
    _, client_id = register()
    verifier, challenge = pkce()
    store.execute("UPDATE owner SET last_totp_step = NULL")  # no waiting for the next code
    s, h, _ = login(authorize(client_id, challenge))
    assert s == 303 and h["location"].startswith(CALLBACK)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(h["location"]).query)
    assert q["state"] == ["st8"]
    form = {"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": CALLBACK,
            "client_id": client_id, "code_verifier": verifier}
    assert req("POST", "/token", {**form, "code_verifier": "x" * 50}, form=True)[0] == 400
    s, _, b = req("POST", "/token", form, form=True)
    assert s == 200, b
    return client_id, json.loads(b), form


def test_token_is_needed(auth_store):
    s, h, _ = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert s == 401 and "resource_metadata=" in h["www-authenticate"]
    assert mcp_call("bogus", "tools/list")[0] == 401
    assert register("https://evil.example/cb")[0] == 400


def test_login_page(auth_store):
    _, client_id = register()
    rid = authorize(client_id, pkce()[1])
    s, h, b = req("GET", f"/login?req={rid}")
    csp = h["content-security-policy"]
    assert s == 200 and "Allow</button>" in b and "https://claude.ai" in csp and "frame-ancestors 'none'" in csp
    assert login(rid, "wrong")[0] == 401
    code = pyotp.TOTP(SECRET).now()
    assert login(rid, code=code)[0] == 303
    assert login(authorize(client_id, pkce()[1]), code=code)[0] == 401  # a code works once
    assert req("GET", "/login?req=unknown")[0] == 400


def test_tools_over_http(auth_store):
    _, tokens, form = connect(auth_store)
    assert req("POST", "/token", form, form=True)[0] == 400  # the code works once
    token = tokens["access_token"]
    s, r = mcp_call(token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "test", "version": "0"}})
    assert s == 200 and r["result"]["serverInfo"]["name"] == "garmin-mcp"
    listed = mcp_call(token, "tools/list")[1]["result"]["tools"]
    assert {t["name"] for t in listed} == NAMES and all(t["annotations"]["readOnlyHint"] for t in listed)
    days = {"start": "2026-05-12", "end": "2026-05-17"}
    for name, args in {"get_athlete_profile": {}, "list_activities": days, "get_activity": {"activity_id": "1000001"},
                       "get_activity_samples": {"activity_id": "1000001"}, "get_wellness": days,
                       "get_training_summary": days, "get_strength_sessions": days}.items():
        r = mcp_call(token, "tools/call", {"name": name, "arguments": args})[1]["result"]
        assert not r["isError"] and len(r["content"][0]["text"]) > 100, (name, r)
    r = mcp_call(token, "tools/call", {"name": "get_wellness", "arguments": {"start": "2020-01-01"}})[1]["result"]
    assert r["isError"] and "range too long" in r["content"][0]["text"]


def test_refresh_and_revoke(auth_store):
    client_id, old, _ = connect(auth_store)
    form = {"grant_type": "refresh_token", "refresh_token": old["refresh_token"], "client_id": client_id}
    new = json.loads(req("POST", "/token", form, form=True)[2])
    assert mcp_call(old["access_token"], "tools/list")[0] == 401
    assert mcp_call(new["access_token"], "tools/list")[0] == 200
    # Using the old refresh token again looks like theft: everything ends.
    assert req("POST", "/token", form, form=True)[0] == 400
    assert mcp_call(new["access_token"], "tools/list")[0] == 401
    _, tokens, _ = connect(auth_store)
    revoke_all(auth_store)
    assert mcp_call(tokens["access_token"], "tools/list")[0] == 401


def test_lockout_and_rate_limit(auth_store):
    _, client_id = register()
    rid = authorize(client_id, pkce()[1])
    assert [login(rid, "wrong")[0] for _ in range(5)] == [401] * 5
    s, _, b = login(rid)
    assert s == 429 and "Too many failed attempts" in b
    assert "rate_limited" in [login(rid)[2] for _ in range(6)][-1]


def test_stdio(filled):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    root = Path(__file__).resolve().parent.parent
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "garmin_mcp.server", "--stdio"], cwd=root,
        env={**os.environ, "GARMIN_MCP_DB": str(settings.DB_PATH), "GARMIN_MCP_CONFIG": str(settings.CONFIG_PATH)})

    async def run():
        async with stdio_client(server) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == NAMES
            out = await session.call_tool("get_activity", {"activity_id": "1000001"})
            assert "Evening run" in out.content[0].text

    asyncio.run(asyncio.wait_for(run(), 60))
