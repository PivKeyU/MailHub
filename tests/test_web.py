import base64
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from mailhub import imap, oauth, telegram, totp, web
from mailhub.__main__ import reset_password
from mailhub.parse import parse
from mailhub.runtime import Runtime
from mailhub.settings import PROVIDERS, Account, SettingsFile
from mailhub.store import Store

PASSWORD = "correct horse battery"
FORM = {"name": "", "email": "me@corp.com", "auth": "password", "password": "pw", "host": "imap.corp.com", "port": 993,
        "ssl": True, "username": "", "group": "", "note": "", "folders": ["INBOX"], "poll_seconds": 60, "enabled": True}
TG = {"type": "telegram", "name": "", "enabled": True, "mode": "all", "preview_chars": 100, "mute": ["ad", "", "ad"],
      "options": {"bot_token": "1:SECRET", "chat_id": "42"}}
MS = {"client_id": "cid", "tenant": "", "poll_seconds": 20}
GENERAL = {"initial_sync": 5, "retention_days": 30, "max_message_mb": 5, "proxy": ""}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "mail.db")
    yield s
    s.close()


@pytest.fixture
def settings(tmp_path):
    f = SettingsFile(tmp_path)
    with f.update() as s:
        s.set_password(PASSWORD)
        s.accounts = [Account(n, f"{n}@x.com", "h", username=f"{n}@x.com", password=f"pw-{n}") for n in ("a", "b")]
    return f


@pytest.fixture
def rt(settings, store, monkeypatch):
    runtime = Runtime(settings, store)
    runtime.applied = []

    def apply(restart=None, between=None):
        runtime.applied.append(restart)
        if between:
            between()
    monkeypatch.setattr(runtime, "apply", apply)
    monkeypatch.setattr(imap, "folders", lambda account, settings: ["INBOX", "Work"])
    return runtime


@pytest.fixture
def client(rt):
    with TestClient(web.http_app(rt)) as c:
        yield c


def add(store, subject, account="a", received=None, body="body"):
    m = parse(f"From: S <s@x.com>\nSubject: {subject}\n\n{body}".encode())
    store.add(account, "INBOX", m, received or int(time.time()), False, True)


def login(client):
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200


def test_everything_private_needs_login(client, store):
    add(store, "secret")
    paths = ["/api/accounts", "/api/messages", "/api/messages/1", "/api/settings", "/api/changes"]
    assert [client.get(p).status_code for p in paths] == [401] * 5
    assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
    assert "set-cookie" not in client.post("/api/login", json={"password": "密"}).headers
    login(client)
    assert [client.get(p).status_code for p in paths] == [200] * 5
    client.post("/api/logout", json={})
    assert client.get("/api/messages").status_code == 401


@pytest.mark.parametrize("path", [
    "accounts/test", "accounts/save", "accounts/delete", "accounts/login", "accounts/login-status",
    "channels/save", "channels/delete", "channels/test", "channels/telegram-chats", "general", "images", "mcp-token", "password",
    "microsoft", "messages/read", "messages/read-all", "connections/revoke", "connect/info", "connect/decide",
    "totp/begin", "totp/enable", "totp/disable", "passkeys/begin", "passkeys/add", "passkeys/delete",
])
def test_every_action_needs_login_and_json(client, path):
    assert client.post(f"/api/{path}", json={}).status_code == 401
    login(client)
    for kind in ("text/plain", "application/x-www-form-urlencoded"):
        r = client.post(f"/api/{path}", content=b"{}", headers={"Content-Type": kind})
        assert r.status_code == 415, "another site could send this without asking"


@pytest.mark.parametrize("body,status", [(b"", 400), (b"[]", 400), (b"{}", 401), (b'{"password":1}', 401), (b"x" * 70000, 413)])
def test_bad_login_bodies(client, body, status):
    assert client.post("/api/login", content=body, headers={"Content-Type": "application/json"}).status_code == status


def test_no_password_yet(client, settings):
    with settings.update() as s:
        s.password_hash = ""
    r = client.post("/api/login", json={"password": ""})
    assert r.status_code == 403 and "reset-password" in r.json()["error"]


def test_sessions():
    good = web.new_session("s")
    assert web.valid_session("s", good) and not web.valid_session("t", good)
    assert not web.valid_session("s", web.new_session("s", now=1))
    expires, sig = good.split(".")
    for forged in ("", ".", "x.y", f"{int(expires) + 1}.{sig}", expires, f"{expires}.é"):
        assert not web.valid_session("s", forged)


def test_cookie_and_mcp_token_are_separate(client, settings):
    r = client.post("/api/login", json={"password": PASSWORD})
    flags = r.headers["set-cookie"].lower()
    assert "httponly" in flags and "samesite=strict" in flags and "secure" not in flags
    r = client.post("/api/login", json={"password": PASSWORD}, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()
    for path in ("/mcp", "/mcp/"):
        assert client.post(path, json={}).status_code == 401, "the cookie must not open MCP"
    client.cookies.clear()
    token = settings.current.mcp_token
    assert client.post("/api/login", json={"password": token}).status_code == 401
    assert client.get("/api/settings", headers={"Authorization": f"Bearer {token}"}).status_code == 401


# --- settings ---

def save(client, original=None, force=False, **changes):
    return client.post("/api/accounts/save", json={"original": original, "force": force, "account": FORM | changes})


def test_secrets_never_reach_the_page(client):
    login(client)
    save(client)
    client.post("/api/channels/save", json={"id": None, "channel": TG})
    r = client.get("/api/settings")
    assert r.json()["accounts"][0]["has_password"] and r.json()["channels"][0]["saved"] == ["bot_token"]
    for secret in ("pw-a", '"pw"', "1:SECRET", "password_hash", "session_secret", "mcp_token"):
        assert secret not in r.text


def test_add_and_edit_account(client, settings, rt, store):
    login(client)
    assert save(client).json() == {"name": "me@corp.com"}
    acc = settings.current.account("me@corp.com")
    assert acc.username == "me@corp.com" and acc.password == "pw" and rt.applied == ["me@corp.com"]
    assert "同名" in save(client).json()["error"]

    store.save_folder("me@corp.com", "INBOX", 1, 5, 5)
    assert save(client, "me@corp.com", password="", poll_seconds=90, name="ignored").status_code == 200
    acc = settings.current.account("me@corp.com")
    assert (acc.password, acc.poll_seconds) == ("pw", 90)
    assert store.folder_state("me@corp.com", "INBOX"), "same mailbox: keep the position"
    assert save(client, "me@corp.com", host="imap2.corp.com", password="new").status_code == 200
    assert store.folder_state("me@corp.com", "INBOX") is None, "another mailbox: import again"
    assert save(client, "gone").status_code == 404


@pytest.mark.parametrize("change", [{"host": "evil.com"}, {"port": 1}, {"ssl": False}, {"username": "x"}])
def test_saved_password_is_never_sent_elsewhere(client, monkeypatch, change):
    login(client)
    save(client)
    monkeypatch.setattr(imap, "folders", lambda *a: pytest.fail("must not connect"))
    for path in ("save", "test"):
        r = client.post(f"/api/accounts/{path}", json={"original": "me@corp.com", "force": True, "account": FORM | {"password": ""} | change})
        assert r.status_code == 400 and "重新输入密码" in r.json()["error"]


def test_account_is_tested_before_saving(client, settings, monkeypatch):
    login(client)
    r = save(client, folders=["Work", "Nope"])
    assert "Nope" in r.json()["error"] and r.json()["can_force"]

    def fail(*a):
        raise TimeoutError
    monkeypatch.setattr(imap, "folders", fail)
    r = save(client)
    assert "连接超时" in r.json()["error"] and r.json()["can_force"] and not settings.current.account("me@corp.com")
    assert save(client, force=True).status_code == 200
    assert save(client, "me@corp.com", password="", enabled=False).status_code == 200, "a paused account is not tested"


@pytest.mark.parametrize("change", [
    {"email": "x"}, {"email": None}, {"host": ""}, {"port": 0}, {"port": "993"}, {"port": True}, {"password": ""},
    {"auth": "x"}, {"auth": "microsoft"}, {"folders": "INBOX"}, {"folders": [1]}, {"poll_seconds": 1}, {"name": "a\nb"},
    {"group": "x" * 31}, {"group": 1}, {"note": "x" * 101}, {"note": "a\nb"},
])
def test_invalid_accounts(client, settings, change):
    login(client)
    assert save(client, force=True, **change).status_code == 400
    assert len(settings.current.accounts) == 2


def test_delete_account(client, settings, store):
    add(store, "one")
    add(store, "two", account="b")
    login(client)
    assert client.post("/api/accounts/delete", json={"name": "a", "delete_mail": True}).status_code == 200
    assert client.post("/api/accounts/delete", json={"name": "b"}).status_code == 200
    assert not settings.current.accounts and [m["subject"] for m in store.search()] == ["two"]
    assert client.post("/api/accounts/delete", json={"name": "a"}).status_code == 404


def test_microsoft_sign_in(client, settings, monkeypatch, rt):
    login(client)
    outlook = {"email": "me@outlook.com", "auth": "microsoft", "host": "evil.com", "port": 1, "ssl": False}
    assert "应用程序 ID" in save(client, **outlook).json()["error"]
    for bad in ({"client_id": ""}, {"tenant": "../x"}, {"poll_seconds": 1}):
        assert client.post("/api/microsoft", json=MS | bad).status_code == 400
    assert client.post("/api/microsoft", json=MS).status_code == 200
    r = save(client, **outlook)
    acc = settings.current.account(r.json()["name"])
    assert (acc.host, acc.port, acc.ssl) == ("outlook.office365.com", 993, True), "the token only goes to Microsoft"
    replies = iter([
        {"device_code": "d", "user_code": "ABC-123", "verification_uri": "https://ms/x", "interval": 0, "expires_in": 60},
        {"access_token": "A", "refresh_token": "R", "expires_in": 3600},
    ])
    monkeypatch.setattr(oauth.httpx, "post", lambda url, **kw: httpx.Response(200, json=next(replies)))
    assert client.post("/api/accounts/login", json={"name": acc.name}).json()["code"] == "ABC-123"
    for _ in range(100):
        state = client.post("/api/accounts/login-status", json={"name": acc.name}).json()
        if state["state"] != "waiting":
            break
        time.sleep(0.02)
    assert state["state"] == "done" and rt.applied[-1] == acc.name
    signed_in = lambda: client.get("/api/settings").json()["accounts"][-1]["signed_in"]
    assert signed_in()
    rt.applied.clear()
    client.post("/api/microsoft", json=MS | {"poll_seconds": 60})
    assert signed_in() and not rt.applied
    client.post("/api/microsoft", json=MS | {"client_id": "other"})
    assert not signed_in() and rt.applied == [acc.name], "a sign-in belongs to one app"
    client.post("/api/microsoft", json=MS)
    assert signed_in(), "changing it back needs no new sign-in"
    client.post("/api/accounts/delete", json={"name": acc.name})
    assert not oauth.signed_in(acc, settings.current.microsoft, settings.data_dir)


def test_groups(client, settings, store):
    login(client)
    with settings.update() as s:
        s.accounts = [Account(e, e, "h") for e in ("a@gmail.com", "b@GMAIL.com", "c@126.com", "d@corp.com")]
        s.accounts.append(Account("w@corp.com", "w@corp.com", "h", auth="microsoft"))
    for a in settings.current.accounts:
        add(store, f"mail {a.name}", account=a.name)
    add(store, "mail of a deleted account", account="gone")
    groups = lambda: {a["account"][0]: a["group"] for a in client.get("/api/accounts").json()["accounts"]}
    assert groups() == {"a": "Gmail", "b": "Gmail", "c": "网易邮箱", "d": "其他邮箱", "w": "Outlook"}
    assert save(client, "b@GMAIL.com", email="b@gmail.com", group=" 工作 ").status_code == 200
    assert save(client, "d@corp.com", email="d@corp.com", group="工作", note=" 报销 ").status_code == 200
    notes = {a["account"][0]: a["note"] for a in client.get("/api/accounts").json()["accounts"]}
    assert notes == {"a": "", "b": "", "c": "", "d": "报销", "w": ""}
    assert groups() | {"b": "工作", "d": "工作"} == groups()
    found = lambda **q: {m["account"][0] for m in client.get("/api/messages", params=q).json()["messages"]}
    assert found(group="工作") == {"b", "d"} and found(group="Gmail") == {"a"} and found(group="nope") == set()
    assert found() == found(group="", account="") == {"a", "b", "c", "d", "w", "g"}
    assert found(group="工作", q="corp") == {"d"}


def test_push_channels(client, settings, store, monkeypatch):
    login(client)
    save = lambda channel, **kw: client.post("/api/channels/save", json={"id": None, "channel": channel} | kw)
    with_token = lambda token, **kw: TG | kw | {"options": {"bot_token": token, "chat_id": "42"}}
    assert "Token" in save(with_token("")).json()["error"]
    assert save(with_token("abc/../x")).status_code == save(TG | {"type": "x"}).status_code == save(TG | {"mode": "x"}).status_code == 400
    assert client.post("/api/channels/save", json={"id": "gone", "channel": TG}).status_code == 404
    id = save(TG).json()["id"]
    assert settings.current.channel(id).mute == ["ad"]
    assert save(with_token("", preview_chars=0, type="bark"), id=id).status_code == 200, "an empty secret keeps the saved one, and the type stays"
    assert settings.current.channel(id).options["bot_token"] == "1:SECRET" and settings.current.channel(id).preview_chars == 0

    def post(url, json, timeout, proxy):
        if url.endswith("getUpdates"):
            return httpx.Response(200, json={"result": [{"update_id": 1, "message": {"chat": {"id": 7, "first_name": "Me"}}}]})
        return httpx.Response(400, json={"description": "Bad Request: chat not found"})
    monkeypatch.setattr(telegram.httpx, "post", post)
    assert client.post("/api/channels/telegram-chats", json={"id": id, "bot_token": ""}).json()["chats"] == [{"id": "7", "name": "Me"}]
    assert client.post("/api/channels/telegram-chats", json={"id": None, "bot_token": ""}).status_code == 400
    assert "Chat ID" in client.post("/api/channels/test", json={"id": id, "channel": with_token("")}).json()["error"]

    def broken(*a, **kw):
        raise httpx.ConnectError("https://api.telegram.org/bot1:SECRET/")
    monkeypatch.setattr(telegram.httpx, "post", broken)
    r = client.post("/api/channels/test", json={"id": id, "channel": TG})
    assert r.status_code == 400 and "SECRET" not in r.text

    store.enqueue([(id, {"kind": "ai", "text": "stale"})])
    assert client.get("/api/settings").json()["waiting"] == {id: 1}
    save(TG | {"enabled": False}, id=id)
    assert not store.waiting()

    ding = {**TG, "type": "dingtalk", "name": "工作群", "options": {"url": "https://oapi.dingtalk.com/robot/send?access_token=SECRET", "sign": "SECRET2"}}
    other = save(ding).json()["id"]
    page = client.get("/api/settings")
    assert "SECRET" not in page.text
    shown = page.json()["channels"][1]
    assert shown["shown_name"] == "工作群" and sorted(shown["saved"]) == ["sign", "url"] and shown["options"] == {}
    save(ding | {"options": {}}, id=other, clear=["sign"])
    assert settings.current.channel(other).options == {"url": ding["options"]["url"], "sign": ""}
    assert client.post("/api/channels/delete", json={"id": id}).status_code == 200
    assert [c.id for c in settings.current.channels] == [other]
    for _ in range(19):
        assert save(ding).status_code == 200
    assert "最多" in save(ding).json()["error"]


def test_views(client, store):
    """The entries under "主页": mail with a code, also when it is far down, and mail with attachments."""
    login(client)
    now = int(time.time())
    file = b"--b\nContent-Type: text/plain\n\nhi\n--b\nContent-Type: text/plain\nContent-Disposition: attachment; filename=a.txt\n\nx\n--b--"
    for i in range(260):
        raw = b"From: a@x.com\nMessage-ID: <%d@x>\nSubject: m%d\n" % (i, i)
        body = b"\nYour verification code is 48291%d" % i if i in (1, 3) else b"MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=b\n\n" + file if i == 2 else b"\nhi"
        store.add("a", "INBOX", parse(raw + body), now + i, False, True)
    listed = lambda **q: [m["subject"] for m in client.get("/api/messages", params=q).json()["messages"]]
    assert listed(view="codes") == ["m3", "m1"] and listed(view="files") == ["m2"] and len(listed()) == 50
    assert listed(view="codes", account="other") == []


def test_general_and_mcp_token(client, settings):
    login(client)
    assert client.post("/api/general", json=GENERAL | {"proxy": "http://127.0.0.1:7890"}).status_code == 200
    assert settings.current.general.proxy == "http://127.0.0.1:7890"
    for bad in ({"proxy": "socks5://x"}, {"proxy": "http://"}, {"proxy": "http://x:99999"}, {"retention_days": -1}, {"max_message_mb": None}):
        assert client.post("/api/general", json=GENERAL | bad).status_code == 400
    old = client.post("/api/mcp-token", json={}).json()["token"]
    new = client.post("/api/mcp-token", json={"renew": True}).json()["token"]
    assert old != new
    for token, status in ((old, 401), (new, 200)):
        r = client.post("/mcp", headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert r.status_code == status


def test_change_password(client):
    login(client)
    other = client.cookies["mailhub_session"]
    assert client.post("/api/password", json={"current": "x", "new": "y" * 12}).status_code == 400
    assert client.post("/api/password", json={"current": PASSWORD, "new": "short"}).status_code == 400
    assert client.post("/api/password", json={"current": PASSWORD, "new": "y" * 6}).status_code == 200
    assert client.get("/api/settings").status_code == 200, "this browser stays signed in"
    client.cookies.clear()
    assert client.get("/api/settings", headers={"Cookie": f"mailhub_session={other}"}).status_code == 401
    assert client.post("/api/login", json={"password": "y" * 6}).status_code == 200


@pytest.fixture
def clock(monkeypatch):
    """Time for the two-step codes, which only moves when told to."""
    now = [1_800_000_000]
    monkeypatch.setattr(totp.time, "time", lambda: now[0])
    return now


def enable_totp(client):
    login(client)
    begun = client.post("/api/totp/begin", json={"current": PASSWORD}).json()
    r = client.post("/api/totp/enable", json={"code": totp.code_at(begun["secret"], int(totp.time.time()) // 30)})
    assert r.status_code == 200
    return begun["secret"], r.json()["recovery"]


def sign_in(client, code=None, password=PASSWORD):
    client.cookies.clear()
    r = client.post("/api/login", json={"password": password, "code": code})
    assert ("set-cookie" in r.headers) == (r.status_code == 200)
    return r


def test_totp_matches_the_standard():
    secret = base64.b32encode(b"12345678901234567890").decode()  # RFC 6238, appendix B
    for at, code in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
        assert totp.code_at(secret, at // 30) == code


def test_two_step_login(client, settings, clock):
    login(client)
    other = client.cookies["mailhub_session"]
    assert client.post("/api/totp/begin", json={"current": "x"}).status_code == 400
    begun = client.post("/api/totp/begin", json={"current": PASSWORD}).json()
    assert begun["picture"].startswith("data:image/svg+xml") and begun["secret"] in begun["uri"]
    assert client.post("/api/totp/enable", json={"code": "000000"}).status_code == 400
    assert not settings.current.totp_secret and sign_in(client).status_code == 200, "off until it is confirmed"

    secret, recovery = enable_totp(client)
    assert client.get("/api/settings").json()["totp"] is True, "this browser stays signed in"
    client.cookies.clear()
    assert client.get("/api/settings", headers={"Cookie": f"mailhub_session={other}"}).status_code == 401
    everything = settings.path.read_text()
    assert len(recovery) == 8 and not any(c in everything or c.replace("-", "") in everything for c in recovery)

    code = totp.code_at(secret, clock[0] // 30)
    r = sign_in(client)
    assert r.status_code == 401 and r.json()["need_code"]
    assert "need_code" not in sign_in(client, code, "wrong").json(), "says nothing about the code without the password"
    assert sign_in(client, code).status_code == 401, "was used to turn it on"
    clock[0] += 30
    code = totp.code_at(secret, clock[0] // 30)
    assert sign_in(client, f"{code[:3]} {code[3:]}").status_code == 200
    assert sign_in(client, code).status_code == 401, "works once"
    clock[0] += 300
    assert sign_in(client, code).status_code == 401, "expired"
    assert sign_in(client, totp.code_at(secret, clock[0] // 30 - 1)).status_code == 200, "a clock that is a little late"
    assert sign_in(client, recovery[0].upper()).status_code == 200
    assert sign_in(client, recovery[0]).status_code == 401, "works once"

    sign_in(client, recovery[1])
    shown = client.get("/api/settings").text
    assert '"recovery_left":6' in shown and secret not in shown
    assert client.post("/api/totp/begin", json={"current": PASSWORD}).status_code == 400
    assert client.post("/api/totp/disable", json={"current": PASSWORD}).status_code == 400
    assert client.post("/api/totp/disable", json={"current": "x", "code": recovery[2]}).status_code == 400
    assert client.post("/api/totp/disable", json={"current": PASSWORD, "code": recovery[2]}).status_code == 200
    assert sign_in(client).status_code == 200


def test_two_step_codes_cannot_be_guessed(client, clock, monkeypatch):
    secret, recovery = enable_totp(client)
    clock[0] += 60
    good = totp.code_at(secret, clock[0] // 30)
    bad = next(c for c in ("111111", "222222", "333333", "444444") if c not in {totp.code_at(secret, clock[0] // 30 + d) for d in (-1, 0, 1)})
    assert [sign_in(client, bad).status_code for _ in range(6)] == [401] * 5 + [429]
    assert sign_in(client, good).status_code == 429
    assert sign_in(client, recovery[0]).status_code == 200, "the owner still gets in"
    for value in (5, ["1"], {"a": 1}, "密" * 6, "x" * 5000):
        assert sign_in(client, value).status_code in (401, 429)


def test_two_step_setup_expires(client, clock, monkeypatch):
    login(client)
    secret = client.post("/api/totp/begin", json={"current": PASSWORD}).json()["secret"]
    clock[0] += 901
    r = client.post("/api/totp/enable", json={"code": totp.code_at(secret, clock[0] // 30)})
    assert r.status_code == 400 and "过期" in r.json()["error"]


def test_reset_password_turns_two_step_off(client, settings, clock, capsys):
    enable_totp(client)
    reset_password(settings, None)
    password = capsys.readouterr().out.split("密码: ")[1].split()[0]
    assert sign_in(client, password=password).status_code == 200


def test_changes_answer_at_once(client, store, monkeypatch):
    login(client)

    def ask(seen):
        began = time.monotonic()
        return client.get("/api/changes", params={"seen": seen}).json()["state"], time.monotonic() - began
    first, took = ask("")
    assert first and took < 0.5
    for change in (lambda: add(store, "new"), lambda: store.set_health("a", "INBOX", "broken")):
        threading.Timer(0.5, change).start()
        state, took = ask(first)
        assert state != first and 0.3 < took < 3
        first = state
    store.set_health("a", "INBOX", "broken")  # checked again, same result
    monkeypatch.setattr(web, "WAIT", 1)
    assert ask(first)[0] == first


def test_changes_after_password_change(client, settings):
    """The page that changed the password has a request waiting with its old cookie; that must not sign it out."""
    login(client)
    state = client.get("/api/changes").json()["state"]

    def change():
        with settings.update() as s:
            s.set_password("another one")
    threading.Timer(0.3, change).start()
    r = client.get("/api/changes", params={"seen": state})
    assert (r.status_code, r.json()) == (200, {"state": ""})
    assert client.get("/api/changes").status_code == 401


def test_messages(client, store):
    now = int(time.time())
    for i in range(web.PAGE + 5):  # stored oldest-last, as when a second mailbox is imported later
        add(store, f"m{i}", received=now - i)
    add(store, "other", account="b", received=now - 9999)
    login(client)
    first = client.get("/api/messages").json()
    assert first["has_more"] and [m["subject"] for m in first["messages"]] == [f"m{i}" for i in range(web.PAGE)]
    rest = client.get("/api/messages", params={"before": first["messages"][-1]["id"]}).json()
    assert [m["subject"] for m in rest["messages"]] == [*(f"m{i}" for i in range(web.PAGE, web.PAGE + 5)), "other"]
    assert not rest["has_more"]
    assert len(client.get("/api/messages", params={"account": "b"}).json()["messages"]) == 1
    assert client.get("/api/messages", params={"q": "m7"}).json()["messages"][0]["subject"] == "m7"
    for bad in ("x", "-1", "9" * 30, "²"):
        assert client.get("/api/messages", params={"before": bad}).status_code == 400
    assert client.get(f"/api/messages/{'9' * 30}").status_code == 404


def test_messages_carry_the_code(client, store):
    add(store, "登录提醒", body="您的验证码是 482913，5 分钟内有效。")
    add(store, "hi", body="lunch at 12?")
    login(client)
    codes = {m["subject"]: m["code"] for m in client.get("/api/messages").json()["messages"]}
    assert codes == {"登录提醒": "482913", "hi": None}
    assert client.get("/api/messages/1").json()["code"] == "482913"


def test_page_is_served_with_strict_policy(client):
    for path in ("/", "/connect", "/app.js", "/settings.js", "/motion.js", "/connect.js", "/style.css"):
        r = client.get(path)
        assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"]
    for script in ("app", "settings", "motion", "connect"):
        assert "innerHTML =" not in client.get(f"/{script}.js").text
    assert client.get("/health").text == "ok"
    assert client.get("/settings.json").status_code == 404


def test_unread(client, store, settings):
    with settings.update() as s:
        s.account("b").group = "工作"
    for i, account in enumerate("aab"):
        m = parse(f"From: S <s@x.com>\nSubject: m{i}\n\nbody".encode())
        store.add(account, "INBOX", m, int(time.time()) + i, False, True)
    login(client)

    def unread():
        return client.get("/api/accounts").json()["unread"]

    def listed(**params):
        return [m["id"] for m in client.get("/api/messages", params={"unread": 1, **params}).json()["messages"]]
    assert unread() == {"a": 2, "b": 1} and listed() == [3, 2, 1]
    state = client.get("/api/changes").json()["state"]
    client.get("/api/messages/1")
    assert unread()["a"] == 2, "only the page decides what was read"
    assert client.post("/api/messages/read", json={"id": 1, "read": True}).status_code == 200
    assert client.get("/api/changes").json()["state"] != state, "other open pages hear of it"
    assert unread() == {"a": 1, "b": 1} and listed() == [3, 2] and listed(keep=1) == [3, 2, 1]
    client.post("/api/messages/read", json={"id": 1, "read": False})
    assert unread() == {"a": 2, "b": 1}
    client.post("/api/messages/read-all", json={"group": "工作", "up_to": 3})
    assert unread() == {"a": 2}
    client.post("/api/messages/read-all", json={"up_to": 1})
    assert listed() == [2], "mail that arrived meanwhile stays unread"
    for bad in ({}, {"id": "x"}, {"id": -1}, {"id": 2**70}, {"id": True}):
        assert client.post("/api/messages/read", json={**bad, "read": True}).status_code == 400
    assert client.post("/api/messages/read-all", json={}).status_code == 400


def test_brand_is_shown(client, settings):
    with settings.update() as s:
        s.accounts = [Account("g", "x@gmail.com", "imap.gmail.com"), Account("c", "me@corp.com", "imap.corp.com"), Account("l", "me@linux.do", "mail.linux.do")]
    login(client)
    assert [(a["brand"], a["group"]) for a in client.get("/api/accounts").json()["accounts"]] == [("gmail", "Gmail"), ("other", "其他邮箱"), ("linuxdo", "LINUX DO")]


def test_every_provider_has_a_logo_and_a_colour(client):
    page, style = client.get("/").text, client.get("/style.css").text
    for p in PROVIDERS:
        assert f'id="logo-{p["brand"]}"' in page and f".brand-{p['brand']}" in style
