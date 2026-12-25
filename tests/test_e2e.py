"""The real `mailhub serve` process against a real IMAP server and a stand-in Telegram API."""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anyio
import httpx
import httpx2
import pytest
from imapclient import IMAPClient
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

IMAGE = "dovecot/dovecot:2.3.21"
pytestmark = pytest.mark.skipif(
    not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="needs Docker",
)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(check, timeout=20, what=""):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if result := check():
                return result
        except (OSError, httpx.HTTPError, IMAPClient.Error):
            pass
        time.sleep(0.1)
    raise AssertionError(f"timed out: {what}")


@pytest.fixture
def imap(tmp_path):
    ports = {"plain": free_port(), "tls": free_port()}
    conf = tmp_path / "dovecot"
    conf.mkdir()
    # The memory limit breaks this amd64 image under emulation on Apple silicon.
    (conf / "test.conf").write_text("disable_plaintext_auth = no\ndefault_vsz_limit = 0\n")
    cid = subprocess.check_output([
        "docker", "run", "-d", "--rm", "-v", f"{conf}:/etc/dovecot/conf.d:ro",
        "-p", f"127.0.0.1:{ports['plain']}:143", "-p", f"127.0.0.1:{ports['tls']}:993", IMAGE,
    ], text=True, stderr=subprocess.DEVNULL).strip()

    @contextmanager
    def session(user):
        c = IMAPClient("127.0.0.1", ports["plain"], ssl=False, timeout=5)
        c.login(user, "pass")
        try:
            yield c
        finally:
            c.logout()

    def deliver(user, subject, body="hello"):
        with session(user) as c:
            c.append("INBOX", f"From: S <s@x.com>\nTo: {user}@x.com\nSubject: {subject}\n"
                              f"Message-ID: <{subject}@x>\n\n{body}".replace("\n", "\r\n").encode())

    def ready():
        with session("alice"):
            return True

    imap = type("Imap", (), {"ports": ports, "cid": cid, "session": staticmethod(session),
                             "deliver": staticmethod(deliver), "ready": staticmethod(ready)})
    try:
        until(ready, 40, "dovecot start")
        yield imap
    finally:
        subprocess.run(["docker", "kill", cid], capture_output=True)


@pytest.fixture
def telegram():
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            sent.append(body["text"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield type("Tg", (), {"sent": sent, "url": f"http://127.0.0.1:{srv.server_port}"})
    srv.shutdown()


def test_scenario(imap, telegram, tmp_path):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ | {"MAILHUB_DATA": str(tmp_path / "data"), "MAILHUB_PORT": str(port), "MAILHUB_TELEGRAM_API": telegram.url}
    command = [sys.executable, "-m", "mailhub"]
    log = open(tmp_path / "log", "a+")
    password = subprocess.check_output([*command, "reset-password"], env=env, text=True).split("\n")[0].split()[-1]
    web = httpx.Client(base_url=base, timeout=30)

    def post(path, status=200, **data):
        r = web.post(f"/api/{path}", json=data)
        assert r.status_code == status, r.text
        return r.json()

    def add(user, status=200, **changes):
        form = {"name": user, "email": f"{user}@x.com", "username": user, "auth": "password", "password": "pass",
                "host": "127.0.0.1", "port": imap.ports["plain"], "ssl": False, "folders": ["INBOX"], "poll_seconds": 60}
        force = changes.pop("force", False)
        return post("accounts/save", status, original=None, force=force, account=form | changes)

    def start():
        p = subprocess.Popen([*command, "serve"], stdout=log, stderr=log, env=env)
        until(lambda: httpx.get(f"{base}/health").text == "ok", 20, "health")
        return p

    def pushed(subject):
        return sum(f"<b>{subject}</b>" in t for t in telegram.sent)

    @contextmanager
    def quiet_stop(p):
        try:
            yield
        finally:
            p.terminate()
            assert p.wait(10) is not None

    def http_client():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60)
        return Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http))

    async def tool(client, name, **args):
        r = await client.call_tool(name, args)
        assert not r.is_error, r
        return r.structured_content

    async def ok_accounts():
        async with http_client() as c:
            return {a["account"]: a for a in (await tool(c, "list_accounts"))["accounts"]}

    for i in range(3):
        imap.deliver("alice", f"old{i}")

    with quiet_stop(start()):
        # Everything is set up on the page while the server runs.
        post("login", password=password)
        token = post("mcp-token")["token"]
        post("general", initial_sync=2, retention_days=90, max_message_mb=10, proxy="")
        post("channels/save", id=None, channel={"type": "telegram", "enabled": True, "mode": "all", "preview_chars": 600, "mute": [],
                                                "options": {"bot_token": "1:SECRET-BOT", "chat_id": "1"}})
        assert "拒绝登录" in add("wrong", 400, password="nope")["error"]
        assert "证书" in add("selfsigned", 400, ssl=True, port=imap.ports["tls"])["error"], "unverified TLS must be refused"
        add("alice")
        add("bob")
        add("wrong", password="nope", force=True)

        def settled():
            s = {k: v["status"] for k, v in anyio.run(ok_accounts).items()}
            return s == {"alice": "ok", "bob": "ok", "wrong": "failing"}
        until(settled, 20, "accounts settle")

        # Real-time push to Telegram, from two mailboxes.
        began = time.monotonic()
        imap.deliver("alice", "live-a", "see <this> & that")
        imap.deliver("bob", "live-b")
        until(lambda: pushed("live-a") and pushed("live-b"), 15, "push")
        print(f"push latency {time.monotonic() - began:.1f}s")
        assert "see &lt;this&gt; &amp; that" in next(t for t in telegram.sent if "live-a" in t)

        # MCP over HTTP.
        for headers in ({}, {"Authorization": "Bearer nope"}):
            assert httpx.post(f"http://127.0.0.1:{port}/mcp", headers=headers, json={}).status_code == 401

        async def monitor():
            async with http_client() as c:
                first = await tool(c, "get_new_messages", consumer="m")
                assert {m["subject"] for m in first["messages"]} == {"live-a", "live-b"}
                await tool(c, "ack_messages", consumer="m", up_to_id=first["next_ack_id"])
                async with anyio.create_task_group() as tg:
                    async def later():
                        await anyio.sleep(1)
                        await anyio.to_thread.run_sync(imap.deliver, "bob", "while-waiting", "x" * 500)
                    tg.start_soon(later)
                    got = await tool(c, "get_new_messages", consumer="m", wait_seconds=30)
                assert [m["subject"] for m in got["messages"]] == ["while-waiting"]
                part = await tool(c, "get_message", id=got["messages"][0]["id"], max_chars=100)
                assert len(part["body"]) == 100 and part["next_offset"] == 100
                history = await tool(c, "search_messages", query="old")
                assert {m["subject"] for m in history["messages"]} == {"old1", "old2"}, "initial_sync = 2"
                missing = await c.call_tool("get_message", {"id": 9999})
                assert missing.is_error and "9999" in missing.content[0].text
                await tool(c, "send_push", text="digest <1>")
        anyio.run(monitor)
        until(lambda: any("🤖 digest &lt;1&gt;" in t for t in telegram.sent), 10, "AI message")

        with imap.session("alice") as c:
            c.select_folder("INBOX", readonly=True)
            assert c.search("SEEN") == [], "must not mark mail as read"

        # Changes apply without a restart: pause bob, fix the wrong password, delete that account.
        form = {"email": "bob@x.com", "username": "bob", "auth": "password", "password": "", "host": "127.0.0.1",
                "port": imap.ports["plain"], "ssl": False, "folders": ["INBOX"], "poll_seconds": 60}
        post("accounts/save", original="bob", account=form | {"enabled": False})
        assert anyio.run(ok_accounts)["bob"]["status"] == "paused"
        imap.deliver("bob", "while-paused")
        post("accounts/save", original="wrong", account=form | {"email": "wrong@x.com", "username": "wrong", "password": "pass"})
        until(lambda: anyio.run(ok_accounts)["wrong"]["status"] == "ok", 10, "fixed password applies at once")
        assert not pushed("while-paused")
        post("accounts/save", original="bob", account=form)
        until(lambda: pushed("while-paused"), 10, "resume catches up")
        post("accounts/delete", name="wrong", delete_mail=True)
        assert set(anyio.run(ok_accounts)) == {"alice", "bob"}

        # The IMAP server goes away and comes back.
        subprocess.run(["docker", "restart", "-t", "1", imap.cid], check=True, capture_output=True)
        until(imap.ready, 30, "dovecot restart")
        imap.deliver("alice", "after-reconnect")
        until(lambda: pushed("after-reconnect"), 40, "reconnect")

    # Mail that arrives while mailhub is down, plus a server that renumbered bob's mailbox.
    imap.deliver("alice", "while-down")
    with sqlite3.connect(tmp_path / "data" / "mail.db") as db:
        db.execute("UPDATE folders SET uidvalidity = 1 WHERE account = 'bob'")
    db.close()
    with quiet_stop(start()):
        until(lambda: pushed("while-down"), 20, "catch up")

        async def stdio():
            params = StdioServerParameters(command=sys.executable, args=["-m", "mailhub", "mcp"], env=env)
            async with Client(params) as c:
                found = await tool(c, "search_messages", account="alice", sender="s@x.com", days=1)
                assert found["messages"][0]["subject"] == "while-down"
        anyio.run(stdio)
        until(lambda: anyio.run(ok_accounts)["bob"]["status"] == "ok", 20, "bob resync")
        time.sleep(2)

    for subject in ("live-a", "live-b", "while-waiting", "while-paused", "after-reconnect", "while-down"):
        assert pushed(subject) == 1, subject
    assert not any("old" in t for t in telegram.sent), "history must not be pushed"
    log.seek(0)
    text = log.read()
    print(text)
    assert all(x not in text for x in ("SECRET-BOT", token, password)) and "Traceback" not in text
