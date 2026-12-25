"""Connecting an MCP client over OAuth, the way ChatGPT does it."""

import asyncio
import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata
from starlette.testclient import TestClient

from mailhub import connect, web
from test_web import PASSWORD, client, login, rt, settings, store  # noqa: F401 (fixtures)

BASE = "https://mail.example.com"
BACK = "https://chatgpt.com/connector/oauth/abc"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


@pytest.fixture
def site(client):  # noqa: F811
    client.base_url = BASE
    client.follow_redirects = False
    return client


def mcp(site, token):
    return site.post("/mcp", json=INIT, headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}).status_code


def register(site, **kw):
    return site.post("/register", json={"client_name": "ChatGPT", "redirect_uris": [BACK], "token_endpoint_auth_method": "none", **kw})


def start(site, client_id, **kw):
    return site.get("/authorize", params={"client_id": client_id, "redirect_uri": BACK, "response_type": "code", "state": "st",
                                          "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": BASE + "/mcp", **kw})


def query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def approve(site, client_id, allow=True):
    page = start(site, client_id).headers["location"]
    assert page.startswith(BASE + "/connect?request=")
    r = site.post("/api/connect/decide", json={"request": query(page)["request"], "allow": allow})
    assert r.status_code == 200
    return query(r.json()["url"])


def redeem(site, client_id, code, **kw):
    return site.post("/token", data={"grant_type": "authorization_code", "client_id": client_id, "code": code,
                                     "redirect_uri": BACK, "code_verifier": VERIFIER, **kw})


def refresh(site, client_id, token):
    return site.post("/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token})


@pytest.fixture
def connected(site):
    login(site)
    id = register(site).json()["client_id"]
    return id, redeem(site, id, approve(site, id)["code"]).json()


def test_a_real_client_finds_its_way(site, settings, store):  # noqa: F811
    """Only the address is given; discovery, registration, sign-in and refresh are the SDK client's own."""
    login(site)
    seen = {}

    class Storage:
        tokens = info = None
        async def get_tokens(self): return self.tokens
        async def set_tokens(self, tokens): self.tokens = tokens
        async def get_client_info(self): return self.info
        async def set_client_info(self, info): self.info = info

    async def redirect(url):
        r = site.get(url)
        id = query(r.headers["location"])["request"]
        assert site.post("/api/connect/info", json={"request": id}).json() == {"client": "ChatGPT", "host": "chatgpt.com"}
        seen.update(query(site.post("/api/connect/decide", json={"request": id, "allow": True}).json()["url"]))

    async def callback():
        return AuthorizationCodeResult(code=seen["code"], state=seen["state"])

    def handler(request):  # hands the client's requests to the app
        return site.request(request.method, str(request.url), content=request.content, headers=dict(request.headers))

    async def run():
        async def bridge(request):
            await request.aread()
            r = handler(request)
            return httpx2.Response(r.status_code, headers=r.headers, content=r.content)
        auth = OAuthClientProvider(BASE + "/mcp", OAuthClientMetadata(client_name="ChatGPT", redirect_uris=[BACK]),
                                   Storage(), redirect, callback)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(bridge), auth=auth) as c:
            return await c.post(BASE + "/mcp", json=INIT, headers={"Accept": "application/json, text/event-stream"})
    assert asyncio.run(run()).status_code == 200
    assert [g["client"] for g in store.grants()] == ["ChatGPT"]


def test_discovery(site):
    r = site.post("/mcp", json=INIT)
    assert r.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        about = site.get(path).json()
        assert about["resource"] == BASE + "/mcp" and about["authorization_servers"] == [BASE]
    server = site.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == BASE and server["code_challenge_methods_supported"] == ["S256"]
    assert server["registration_endpoint"] == BASE + "/register" and "none" in server["token_endpoint_auth_methods_supported"]


@pytest.mark.parametrize("host,proto,ok", [
    ("mail.example.com", "https", True), ("localhost:8765", "http", True), ("127.0.0.1:1", "http", True),
    ("mail.example.com", "http", False), ('a"b.com', "https", False), ("a@b.com", "https", False), ("a/b", "https", False),
    ("", "https", False), ("a:x", "https", False), ("mail.example.com", "javascript", False),
])
def test_origin(host, proto, ok):
    found = connect.origin({"scheme": "http", "headers": [(b"host", host.encode()), (b"x-forwarded-proto", proto.encode())]})
    assert found == (f"{proto}://{host}" if ok else None)


def test_not_over_plain_http(rt):  # noqa: F811
    with TestClient(web.http_app(rt), base_url="http://mail.example.com") as c:
        assert c.get("/.well-known/oauth-authorization-server").status_code == 404
        assert c.post("/mcp").headers["www-authenticate"] == "Bearer"


def test_tokens_open_only_mcp(site, connected):
    _, tokens = connected
    assert mcp(site, tokens["access_token"]) == 200
    assert mcp(site, tokens["refresh_token"]) == 401 and mcp(site, tokens["access_token"][:-2] + "xx") == 401
    assert mcp(site, "") == mcp(site, ".") == mcp(site, "a.b.c") == 401
    site.cookies.clear()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    for path in ("/api/settings", "/api/messages", "/api/accounts"):
        assert site.get(path, headers=headers).status_code == 401


def test_token_is_only_good_for_its_address_and_time(site, connected, monkeypatch):
    token = connected[1]["access_token"]
    site.base_url = "https://other.example.com"
    assert mcp(site, token) == 401
    site.base_url = BASE
    now = time.time()
    monkeypatch.setattr(connect.time, "time", lambda: now + connect.ACCESS_SECONDS + 5)
    assert mcp(site, token) == 401


def test_approval_needs_the_password(site, store):  # noqa: F811
    id = register(site).json()["client_id"]
    request = query(start(site, id).headers["location"])["request"]
    for path in ("connect/info", "connect/decide"):
        assert site.post(f"/api/{path}", json={"request": request, "allow": True}).status_code == 401
    login(site)
    assert site.post("/api/connect/info", json={"request": request}).status_code == 200
    assert site.post("/api/connect/info", json={"request": "x"}).status_code == 404
    # Only a clear yes counts, and each request is decided once.
    url = site.post("/api/connect/decide", json={"request": request, "allow": "false"}).json()["url"]
    assert query(url) == {"error": "access_denied", "state": "st"}
    assert site.post("/api/connect/decide", json={"request": request, "allow": True}).status_code == 404
    assert store.grants() == []


def test_approval_expires(site, monkeypatch):
    login(site)
    id = register(site).json()["client_id"]
    request = query(start(site, id).headers["location"])["request"]
    now = time.time()
    monkeypatch.setattr(connect.time, "time", lambda: now + connect.APPROVE_SECONDS + 5)
    assert site.post("/api/connect/decide", json={"request": request, "allow": True}).status_code == 404


def test_code_is_bound_and_used_once(site):
    login(site)
    id, other = (register(site).json()["client_id"] for _ in range(2))
    code = approve(site, id)["code"]
    assert redeem(site, id, code, code_verifier="w" * 64).status_code == 400
    assert redeem(site, other, code).status_code == 400
    assert redeem(site, id, code, redirect_uri="https://evil.example/").status_code == 400
    assert redeem(site, id, code).status_code == 200
    assert redeem(site, id, code).status_code == 400


def test_never_redirects_elsewhere(site):
    id = register(site).json()["client_id"]
    for uri in ("https://evil.example/", BACK + "/x", BACK + "?a=1"):
        r = start(site, id, redirect_uri=uri)
        assert r.status_code == 400 and "location" not in r.headers
    assert start(site, "unknown").status_code == 400
    assert query(start(site, id, code_challenge_method="plain").headers["location"])["error"] == "invalid_request"
    assert query(start(site, id, resource="https://other.example/mcp").headers["location"])["error"] == "invalid_target"


@pytest.mark.parametrize("uri", ["http://evil.example/", "javascript:alert(1)", "data:text/html,x", "myapp://cb"])
def test_unsafe_redirects_are_not_registered(site, uri):
    assert register(site, redirect_uris=[uri]).status_code == 400


def test_registrations_do_not_pile_up(site, connected, store):  # noqa: F811
    for i in range(210):
        store.add_oauth_client(f"c{i}", "{}")
    assert store.oauth_client("c0") is None and store.oauth_client("c209")
    assert store.oauth_client(connected[0]), "an approved app stays"


def test_refresh_rotates(site, connected, store, monkeypatch):  # noqa: F811
    id, first = connected
    second = refresh(site, id, first["refresh_token"]).json()
    assert mcp(site, second["access_token"]) == 200 and second["refresh_token"] != first["refresh_token"]
    third = refresh(site, id, first["refresh_token"])  # the reply above got lost
    assert third.status_code == 200
    other = register(site).json()["client_id"]
    assert refresh(site, other, third.json()["refresh_token"]).status_code == 400
    now = time.time()
    monkeypatch.setattr(connect.time, "time", lambda: now + connect.GRACE + 5)
    assert refresh(site, id, first["refresh_token"]).status_code == 400
    assert store.grants() and refresh(site, id, third.json()["refresh_token"]).status_code == 200


def test_reused_old_refresh_token_ends_the_connection(site, connected, store, monkeypatch):  # noqa: F811
    id, first = connected
    second = refresh(site, id, first["refresh_token"]).json()
    now = time.time()
    monkeypatch.setattr(connect.time, "time", lambda: now + connect.GRACE + 5)
    assert refresh(site, id, first["refresh_token"]).status_code == 400
    assert store.grants() == [] and mcp(site, second["access_token"]) == 401


def test_disconnect(site, connected):
    id, tokens = connected
    [shown] = site.get("/api/settings").json()["connections"]
    assert (shown["client"], shown["host"]) == ("ChatGPT", "chatgpt.com") and "refresh_hash" not in shown
    assert site.post("/api/connections/revoke", json={"id": shown["id"]}).status_code == 200
    assert mcp(site, tokens["access_token"]) == 401
    assert refresh(site, id, tokens["refresh_token"]).status_code == 400
    assert site.get("/api/settings").json()["connections"] == []


def test_client_can_disconnect_itself(site, connected, store):  # noqa: F811
    id, tokens = connected
    assert site.post("/revoke", data={"client_id": id, "token": tokens["refresh_token"]}).status_code == 200
    assert store.grants() == []


def test_client_with_a_secret(site):
    login(site)
    app = register(site, token_endpoint_auth_method="client_secret_post").json()
    code = approve(site, app["client_id"])["code"]
    assert redeem(site, app["client_id"], code).status_code == 401
    assert redeem(site, app["client_id"], code, client_secret=app["client_secret"]).status_code == 200
