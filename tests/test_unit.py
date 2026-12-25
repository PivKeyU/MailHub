import base64
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import anyio
import httpx
import pytest
from mcp import Client

from mailhub import channels, graph, oauth, server, telegram
from mailhub.codes import find_code
from mailhub.parse import parse, preview
from mailhub.settings import Account, Microsoft, SettingsFile, Channel
from mailhub.store import Store
from mailhub.push import Notifier, mail_note, mail_notes


def tg(**kw):
    return Channel(**{"id": "t", "type": "telegram", "options": {"bot_token": "1:T0KEN", "chat_id": "1"}, **kw})


def push_html(m, channel, code=None):
    note = mail_note(m, "acc", channel, code)
    return note and telegram.to_html(note)


def mail(subject="hi", body="body", mid="<1@x>", sender="A <a@x.com>"):
    return parse(f"From: {sender}\nTo: me@x.com\nSubject: {subject}\nMessage-ID: {mid}\n\n{body}".encode())


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "d" / "mail.db")
    yield s
    s.close()


@pytest.fixture
def settings(tmp_path):
    return SettingsFile(tmp_path / "settings")


def add(store, m, new=True, **kw):
    return store.add("acc", "INBOX", m, int(time.time()), False, new, **kw)


# --- parsing ---

def test_mislabelled_gb2312():
    subject = base64.b64encode("會議镕".encode("gb18030")).decode()
    raw = (f"From: =?gb2312?B?{base64.b64encode('张三, 李四'.encode('gb18030')).decode()}?= <z@x.com>\n"
           f"Subject: =?gb2312?B?{subject}?=\nContent-Type: text/plain; charset=gb2312\n\n").encode()
    p = parse(raw + "正文镕".encode("gb18030"))
    assert (p.subject, p.sender, p.body) == ("會議镕", "张三, 李四 <z@x.com>", "正文镕")


def test_raw_8bit_header():
    p = parse("From: 王小明 <w@x.com>\nTo: 李四 <l@x.com>, b@x.com\nSubject: 你好\n\nx".encode())
    assert (p.subject, p.sender, p.recipients) == ("你好", "王小明 <w@x.com>", "李四 <l@x.com>, b@x.com")
    assert parse("From: 王小明 <w@x.com>\n\nx".encode("gb18030")).sender == "王小明 <w@x.com>"


def test_html_only_and_attachment():
    raw = (b"Content-Type: multipart/mixed; boundary=b\n\n--b\nContent-Type: text/html\n\n"
           b"<style>p{}</style><p>Hello &amp; <a href='https://x.com/a'>click</a></p><script>bad()</script>\n"
           b"--b\nContent-Type: application/pdf; name=a.pdf\nContent-Disposition: attachment\n\nPDF\n--b--")
    p = parse(raw)
    assert p.body == "Hello & click (https://x.com/a)"
    assert p.attachments[0]["name"] == "a.pdf"


@pytest.mark.parametrize("raw", [
    b"", b"\x00\xff\xfe", b"Subject: =?bogus?B?!!!?=\n\nx",
    b"Content-Type: text/plain; charset=nope\n\n\xff\xfe", b"Content-Type: multipart/mixed\n\nno boundary",
    b"From: \"unclosed <a@b\nDate: garbage\n\n\xed\xa0\x80",
])
def test_malformed_mail_is_storable(raw, store):
    assert add(store, parse(raw))


def test_preview_hides_long_links():
    assert preview("see (https://x.com/" + "a" * 80 + ") now", 100) == "see [链接] now"


# --- store ---

def test_dedupe_keeps_distinct_mail_with_same_message_id(store):
    assert add(store, mail(), pushes=[("t", {})])
    assert not add(store, mail(), pushes=[("t", {})])
    assert add(store, mail(subject="other"))
    store.drop_push(store.next_push("t")["id"])
    assert not store.waiting()


def test_add_rolls_back_as_a_whole(store, monkeypatch):
    def boom(*a):
        raise RuntimeError
    monkeypatch.setattr(store, "save_folder", boom)
    with pytest.raises(RuntimeError):
        add(store, mail(), pushes=[("t", {})], position=(1, 1))
    assert store.search() == [] and not store.waiting()


def test_consumer_progress(store):
    add(store, mail(subject="history"), new=False)
    for i in range(3):
        add(store, mail(subject=f"m{i}"))
    rows = store.new_for("a", 2)
    assert [r["subject"] for r in rows] == ["m0", "m1"]
    assert store.new_for("a", 2) == rows, "unacknowledged mail comes back"
    store.ack("a", rows[-1]["id"])
    assert [r["subject"] for r in store.new_for("a", 9)] == ["m2"]
    assert len(store.new_for("b", 9)) == 3
    store.ack("a", 10**9)
    add(store, mail(subject="later"))
    assert [r["subject"] for r in store.new_for("a", 9)] == ["later"]


def test_search(store):
    add(store, mail(subject="发票 100%", body="附件"))
    add(store, mail(subject="hello", sender="Bob <bob@y.com>"))
    assert len(store.search("发票 附件")) == 1
    assert len(store.search("0%")) == 1 and store.search("o%") == []
    assert store.search(sender="bob")[0]["subject"] == "hello"


def call(settings, store, name, **args):
    """What an AI gets from a tool."""
    async def run():
        async with Client(server.build(settings, store)) as c:
            return await c.call_tool(name, args)
    r = anyio.run(run)
    return r.content[0].text if r.is_error else r.structured_content


def test_ai_search_conditions(store, settings):
    with settings.update() as s:
        s.accounts = [Account(n, f"{n}@x.com", "h", group=g) for n, g in (("a", "工作"), ("b", "工作"), ("c", ""))]
    attached = ("From: Shop <s@shop.com>\nTo: A <a@x.com>\nCc: boss@x.com\nSubject: 发票\nMIME-Version: 1.0\n"
                "Content-Type: multipart/mixed; boundary=b\n\n--b\n\ntext\n--b\nContent-Type: application/pdf\n"
                "Content-Disposition: attachment; filename=f.pdf\n\nx\n--b--")
    noon = [int(datetime(2026, 12, d, 12).timestamp()) for d in (20, 21, 22, 23)]
    store.add("a", "INBOX", parse(attached.encode()), noon[0], False, True)
    store.add("b", "INBOX", mail(subject="plain"), noon[1], False, True)
    store.add("c", "INBOX", mail(subject="plain too"), noon[2], False, True)
    store.add("gone", "INBOX", mail(subject="kept"), noon[3], False, True)
    store.mark(2, True)

    def ids(**args):
        return [m["id"] for m in call(settings, store, "search_messages", **args)["messages"]]
    assert ids() == [4, 3, 2, 1]
    assert ids(unread=True) == [4, 3, 1]
    assert ids(has_attachments=True) == [1] and ids(has_attachments=False) == [4, 3, 2]
    assert ids(group="工作") == [2, 1] and ids(group="工作", account="b") == [2] and ids(group="工作", account="c") == []
    assert ids(account="gone") == [4], "mail kept from a deleted mailbox"
    assert ids(subject="plain") == [3, 2] and ids(recipient="boss@") == [1]
    assert ids(since="2026-12-21", until="2026-12-22") == [3, 2]
    assert ids(unread=True, group="工作", has_attachments=True) == [1]
    assert "2026-12-24" in call(settings, store, "search_messages", since="yesterday")
    assert "list_accounts" in call(settings, store, "search_messages", group="x")
    assert call(settings, store, "search_messages", limit=1)["messages"][0]["unread"] is True


def test_conversation(store, settings):
    with settings.update() as s:
        s.accounts = [Account("acc", "me@x.com", "h")]
    clock = iter(range(100, 200))

    def put(subject, mid, refs="", sender="Bob <bob@y.com>", body="text"):
        raw = f"From: {sender}\nTo: me@x.com\nSubject: {subject}\nMessage-ID: <{mid}@y>\n"
        for name, value in (("References", refs), ("In-Reply-To", refs.split(" ")[-1])):
            raw += f"{name}: {value}\n" if refs else ""
        store.add("acc", "INBOX", parse(f"{raw}\n{body}".encode()), next(clock), False, True)
        return store.newest()

    first = put("Plan", "1")
    second = put("Re: Plan", "2", "<1@y>")
    renamed = put("New title", "3", "<1@y> <2@y>", "Eve <eve@z.com>", "x" * 50)
    # Both answer a mail that mailhub does not have.
    lost = [put("Re: Other", "5", "<4@y>"), put("Re: Other", "6", "<4@y>")]
    same_subject = put("Plan", "7", sender="Zoe <zoe@q.com>")
    old = [put("Lunch", "8"), put("回复：Lunch", "9"), put("Re: Lunch", "10", sender="Zoe <zoe@q.com>")]

    def ids(id, **args):
        return [m["id"] for m in call(settings, store, "get_conversation", id=id, **args)["messages"]]
    for id in (first, second, renamed):
        assert ids(id) == [first, second, renamed]
    assert ids(lost[1]) == lost
    assert ids(same_subject) == [same_subject]
    assert ids(old[0]) == ids(old[1]) == old[:2], "without references: a reply between the same people"
    got = call(settings, store, "get_conversation", id=first, limit=2, max_chars=10)
    assert got["earlier_left_out"] == 1 and [m["body"] for m in got["messages"]] == ["text", "x" * 10]
    assert [m["body_cut"] for m in got["messages"]] == [False, True]
    assert "999" in call(settings, store, "get_conversation", id=999)


def test_db_is_private(tmp_path):
    Store(tmp_path / "m.db").close()
    assert (tmp_path / "m.db").stat().st_mode & 0o077 == 0


# --- push ---

NOTE = {"kind": "mail", "subject": "登录 <x>", "sender": "A <a@x.com>", "account": "acc", "files": ["a.pdf"], "text": "正文 ![p](https://e.com/t.png)", "code": "482913"}


def test_mail_as_telegram_message():
    m = mail(subject="<b>x</b>", body="a & b")
    assert "&lt;b&gt;x" in push_html(m, tg()) and "a &amp; b" in push_html(m, tg())
    assert push_html(m, tg()).endswith("<blockquote expandable>a &amp; b</blockquote>")
    assert push_html(m, tg(mute=["A@X.com"])) is None
    assert push_html(m, tg(mode="ai")) is None
    assert push_html(m, tg(enabled=False)) is None
    assert len(push_html(mail(body="x" * 9999), tg(preview_chars=9999))) < 4096


def test_only_codes_are_pushed():
    m = mail(subject="登录", body="您的验证码是 482913")
    assert push_html(m, tg(mode="codes")) is None
    text = push_html(m, tg(mode="codes"), "482913")
    assert text.startswith("🔑 验证码 <code>482913</code>") and "您的" not in text
    assert "您的" in push_html(m, tg(), "482913")
    assert push_html(m, tg(mode="codes", mute=["a@x.com"]), "482913") is None


@pytest.mark.parametrize("status,reply,kept", [
    (200, {}, False),
    (429, {"parameters": {"retry_after": 7}}, True),
    (400, {"description": "Bad Request: can't parse entities"}, False),
    (400, {"description": "Bad Request: chat not found"}, True),
    (401, {"description": "Unauthorized"}, True),
    (502, {}, True),
])
def test_notifier_only_drops_when_final(store, settings, monkeypatch, status, reply, kept):
    store.enqueue([("t", {"kind": "ai", "text": "x"})])
    monkeypatch.setattr(telegram.httpx, "post", lambda url, **kw: httpx.Response(status, json=reply))
    notifier = Notifier(settings, store)
    delay = notifier.deliver(tg())
    assert (store.next_push("t") is not None) == kept and ("t" in notifier.errors) == (status != 200)
    if status == 429:
        assert delay == 8


def test_copy_button(store, settings, monkeypatch):
    """A Telegram server that does not know the button must not cost the user the message."""
    sent = []

    def post(url, json, **kw):
        sent.append(json)
        return httpx.Response(400 if "reply_markup" in json else 200, json={"description": "Bad Request: unknown button"})
    monkeypatch.setattr(telegram.httpx, "post", post)
    store.enqueue([("t", NOTE)])
    Notifier(settings, store).deliver(tg())
    assert sent[0]["reply_markup"]["inline_keyboard"] == [[{"text": "复制 482913", "copy_text": {"text": "482913"}}]]
    assert "reply_markup" not in sent[1] and not store.waiting()


def test_message_that_never_arrives_is_given_up(store, settings, monkeypatch):
    def down(*a, **kw):
        raise httpx.ConnectError("https://api.telegram.org/bot1:T0KEN/")
    monkeypatch.setattr(telegram.httpx, "post", down)
    store.enqueue([("t", NOTE)])
    notifier = Notifier(settings, store)
    assert notifier.deliver(tg()) == 10 and notifier.deliver(tg()) == 20
    assert store.waiting() == {"t": 1} and "T0KEN" not in notifier.errors["t"]
    store._write("UPDATE pushes SET created_at = created_at - 300000")
    notifier.deliver(tg())
    assert not store.waiting()


def test_channels_do_not_wait_for_each_other(store, settings, monkeypatch):
    release, sent = threading.Event(), []

    def send(kind, options, note, proxy=""):
        if kind == "telegram":
            release.wait(10)
        sent.append(kind)
    monkeypatch.setattr(channels, "send", send)
    with settings.update() as s:
        s.channels = [tg(), Channel(id="b", type="bark"), Channel(id="c", type="bark", mode="codes")]
    store.enqueue(mail_notes(mail(), "acc", settings, None))
    assert store.waiting() == {"t": 1, "b": 1}
    notifier = Notifier(settings, store)
    notifier.start()
    try:
        until = time.time() + 5
        while "b" in store.waiting() and time.time() < until:
            time.sleep(.02)
        assert sent == ["bark"] and store.waiting() == {"t": 1}
    finally:
        release.set()
        notifier.stop.set()
        notifier.wake.set()
        notifier.join(5)


OK = {"errcode": 0, "code": 0}
SENT = [
    ("bark", {"key": "KEY", "server": "https://api.day.app"}, "https://api.day.app/push", {}),
    ("wecom", {"url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=K"}, "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=K", {"errcode": 93000, "errmsg": "invalid webhook url"}),
    ("dingtalk", {"url": "https://oapi.dingtalk.com/robot/send?access_token=T", "sign": "SECx"}, "https://oapi.dingtalk.com/robot/send?access_token=T&timestamp=", {"errcode": 310000, "errmsg": "sign not match"}),
    ("feishu", {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/x", "sign": "s"}, "https://open.feishu.cn/open-apis/bot/v2/hook/x", {"code": 19021, "msg": "sign match fail"}),
    ("serverchan", {"key": "SCTabc"}, "https://sctapi.ftqq.com/SCTabc.send", {"code": 40001}),
    ("serverchan", {"key": "sctp123tabc"}, "https://123.push.ft07.com/send/sctp123tabc.send", {"code": 40001}),
    ("serverchan", {"key": "scx-12-abc"}, "https://12.max.ft07.com/scx-12-abc.send", {"code": 40001}),
    ("ntfy", {"topic": "t", "server": "https://ntfy.sh", "token": "tk_1"}, "https://ntfy.sh", {}),
    ("discord", {"url": "https://discord.com/api/webhooks/1/a"}, "https://discord.com/api/webhooks/1/a", {}),
    ("webhook", {"url": "https://example.com/h", "token": "tok"}, "https://example.com/h", {}),
]


@pytest.mark.parametrize("kind,options,url,refusal", SENT)
def test_every_channel(monkeypatch, kind, options, url, refusal):
    calls, answer = [], [httpx.Response(200, json=OK)]

    def post(to, json, timeout, proxy, headers={}):
        calls.append((to, json, proxy, headers))
        return answer[0]
    monkeypatch.setattr(channels.httpx, "post", post)
    assert channels.check_options(kind, {f["key"]: options.get(f["key"], "") for f in channels.KINDS[kind]["fields"]}, None)
    channels.send(kind, options, NOTE, "http://proxy")
    to, body, proxy, headers = calls[0]
    assert to.startswith(url) and proxy == ("http://proxy" if kind == "discord" else None)
    text = json.dumps(body, ensure_ascii=False)
    assert "482913" in text and "登录" in text and "a@x.com" in text
    assert headers == ({"Authorization": "Bearer " + options["token"]} if "token" in options else {})
    if kind in ("serverchan", "discord"):
        assert "![p]" not in text, "a picture would tell the sender that the mail was read"
    for note in ({"kind": "ai", "text": "你好"}, {"kind": "alert", "title": "你好", "text": ""}):
        channels.send(kind, options, note)
        assert "你好" in json.dumps(calls[-1][1], ensure_ascii=False)
    answer[0] = httpx.Response(200 if refusal else 403, json=refusal)
    with pytest.raises(channels.PushError) as e:
        channels.send(kind, options, NOTE)
    assert not e.value.final, "wrong settings must not cost the user the message"


def test_robot_signatures(monkeypatch):
    calls = []
    monkeypatch.setattr(channels.httpx, "post", lambda url, json, **kw: calls.append((url, json)) or httpx.Response(200, json=OK))
    monkeypatch.setattr(channels.time, "time", lambda: 1700000000)
    channels.send("dingtalk", {"url": "https://x/?access_token=T", "sign": "SEC1"}, NOTE)
    channels.send("feishu", {"url": "https://x", "sign": "demo"}, NOTE | {"subject": '<at user_id="all">a < b'})
    import base64, hashlib, hmac
    from urllib.parse import parse_qs, urlsplit
    query = parse_qs(urlsplit(calls[0][0]).query)
    assert query["timestamp"] == ["1700000000000"]
    assert query["sign"] == [base64.b64encode(hmac.new(b"SEC1", b"1700000000000\nSEC1", hashlib.sha256).digest()).decode()]
    assert calls[1][1]["sign"] == base64.b64encode(hmac.new(b"1700000000\ndemo", b"", hashlib.sha256).digest()).decode()
    assert "<at" not in calls[1][1]["content"]["text"] and "a < b" in calls[1][1]["content"]["text"]


def test_long_messages(monkeypatch):
    for kind in channels.KINDS:
        for text in ("x" * 9999, "字" * 9999):
            parts = channels.split(kind, text)
            assert "".join(parts) == text
            assert all(len(p.encode()) <= channels.LIMIT[kind] if kind in channels.LIMIT else len(p) <= 3500 for p in parts)
    assert channels.split("bark", "") == [""]
    seen = []
    monkeypatch.setattr(channels.httpx, "post", lambda url, json, **kw: seen.append(json) or httpx.Response(200, json=OK))
    long = NOTE | {"text": "字" * 3000}
    channels.send("wecom", {"url": "https://x"}, long)
    channels.send("discord", {"url": "https://x"}, long | {"text": "*" * 3000})
    assert len(seen[0]["text"]["content"].encode()) <= 2048 and len(seen[1]["content"]) <= 2000


@pytest.mark.parametrize("kind,options", [
    ("wecom", {"url": "https://evil.example/cgi-bin/webhook/send?key=K"}), ("dingtalk", {"url": "http://oapi.dingtalk.com/robot/send?access_token=T"}),
    ("feishu", {"url": "https://open.feishu.cn.evil.example/open-apis/bot/v2/hook/x"}), ("discord", {"url": "https://discord.com@evil.example/api/webhooks/1/a"}),
    ("serverchan", {"key": "sctp1.evil.example/t1"}), ("bark", {"key": "a/b", "server": "x"}), ("webhook", {"url": "file:///etc/passwd"}),
    ("ntfy", {"topic": "a/b"}), ("telegram", {"bot_token": "1:a/../x", "chat_id": "1"}), ("telegram", {"bot_token": "1:a"}),
])
def test_wrong_channel_settings(kind, options):
    with pytest.raises(ValueError):
        channels.check_options(kind, {f["key"]: options.get(f["key"], "") for f in channels.KINDS[kind]["fields"]}, None)


def test_saved_keys_stay_with_their_server():
    pasted = channels.check_options("bark", {"key": "https://bark.example.com/abc/推送内容", "server": ""}, None)
    assert pasted == {"key": "abc", "server": "https://bark.example.com"}
    assert channels.check_options("bark", {"key": "", "server": "https://bark.example.com"}, pasted) == pasted
    with pytest.raises(ValueError):
        channels.check_options("bark", {"key": "", "server": "https://evil.example"}, pasted)
    old = {"topic": "t", "server": "https://ntfy.sh", "token": "tk"}
    assert channels.check_options("ntfy", {"topic": "u", "server": "", "token": ""}, old)["token"] == "tk"
    assert channels.check_options("ntfy", {"topic": "t", "server": "https://evil.example", "token": ""}, old)["token"] == ""


def test_settings_of_an_older_version(tmp_path):
    f = SettingsFile(tmp_path / "s")
    raw = json.loads(f.path.read_text())
    del raw["channels"]
    raw["telegram"] = {"enabled": True, "bot_token": "1:OLD", "chat_id": "42", "mode": "codes", "preview_chars": 7, "mute": ["ad"]}
    f.path.write_text(json.dumps(raw))
    c = SettingsFile(tmp_path / "s").current.channels
    assert c == [Channel(id="telegram", type="telegram", enabled=True, mode="codes", preview_chars=7, mute=["ad"], options={"bot_token": "1:OLD", "chat_id": "42"})]
    raw["telegram"] |= {"enabled": False, "bot_token": "", "chat_id": ""}
    f.path.write_text(json.dumps(raw))
    assert SettingsFile(tmp_path / "s").current.channels == []


def test_queue_of_an_older_version(tmp_path):
    path = tmp_path / "mail.db"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE outbox (id INTEGER PRIMARY KEY, html TEXT, created_at INTEGER, code TEXT)")
    db.execute("INSERT INTO outbox VALUES (1, '📬 <b>a &lt;b&gt;</b>\nx', 5, NULL)")
    db.commit()
    db.close()
    s = Store(path)
    assert s.next_push("telegram")["note"] == {"kind": "alert", "title": "📬 a <b>", "text": "x"}
    s.close()
    s = Store(path)
    assert s.waiting() == {"telegram": 1}
    s.close()


def test_database_of_an_older_version(tmp_path):
    path = tmp_path / "old.db"
    s = Store(path)
    s.add("a", "INBOX", mail(), 1, False, True)
    s._db.executescript("DROP INDEX messages_unread; ALTER TABLE messages DROP COLUMN seen; ALTER TABLE messages DROP COLUMN refs;"
                        "DROP TABLE oauth_clients; DROP TABLE oauth_grants;")
    s.close()
    for _ in range(2):
        s = Store(path)
        assert s.unread() == {} and s.get(1)["subject"] == "hi", "old mail counts as read"
        s.close()
    s = Store(path)
    s.add("a", "INBOX", mail(mid="<2@x>"), 2, False, True)
    assert s.unread() == {"a": 1} and s.grants() == []
    s.close()


# --- settings file ---

def test_settings_file(tmp_path, settings):
    first = settings.current
    assert len(first.mcp_token) == 64 and first.mcp_token != first.session_secret
    other = SettingsFile(settings.data_dir)  # as another process would see it
    assert other.current.mcp_token == first.mcp_token
    with other.update() as s:
        s.accounts.append(Account("a", "a@x.com", "h", password="secret-pw"))
        s.set_password("correct horse battery")
    assert settings.current.account("a").password == "secret-pw", "changes by others are picked up"
    assert settings.current.check_password("correct horse battery") and not settings.current.check_password("x")
    assert settings.current.session_secret != first.session_secret
    with pytest.raises(RuntimeError):
        with settings.update() as s:
            s.accounts.clear()
            raise RuntimeError
    assert settings.current.account("a"), "a failed change is not saved"
    assert "secret-pw" not in repr(settings.current)
    for f in settings.data_dir.iterdir():
        assert f.stat().st_mode & 0o077 == 0, f


# --- microsoft sign-in, against a stand-in for the token endpoint ---

def id_token(user):
    return "h." + base64.urlsafe_b64encode(json.dumps({"preferred_username": user}).encode()).decode().rstrip("=") + ".s"


@pytest.mark.parametrize("reply", [{}, {"id_token": None}, {"id_token": "x"}, {"id_token": "a.!!.c"}, {"id_token": "a.W10.c"}])
def test_unknown_microsoft_user(reply):
    assert oauth._user(reply) == ""


@pytest.fixture
def outlook(tmp_path, monkeypatch):
    """A stand-in for Microsoft Graph. Mails are (id, receive time, raw bytes), folders by id."""
    box = {"inbox": [], "work": []}
    log = []
    fake = type("Outlook", (), {"box": box, "log": log, "fail": None, "next": None})()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            q, path = dict(parse_qsl(url.query)), unquote(url.path).removeprefix("/v1.0/me/")
            log.append(path)
            assert self.headers["Authorization"] == "Bearer T"
            status, body = 200, b""
            if fake.fail:
                status, body = 403, b'{"error":{"code":"ErrorAccessDenied","message":"no"}}'
            elif path.endswith("/$value"):
                raw = [m[2] for mails in box.values() for m in mails if f"messages/{m[0]}/$value" == path]
                status, body = (200, raw[0]) if raw else (404, b"")
            elif path == "mailFolders/inbox":
                body = b'{"id":"IN/BOX="}'
            elif path == "mailFolders":
                body = json.dumps({"value": [{"id": "IN/BOX=", "displayName": "收件箱", "childFolderCount": 0},
                                             {"id": "work", "displayName": "工作", "childFolderCount": 1}]}).encode()
            elif path == "mailFolders/work/childFolders":
                body = json.dumps({"value": [{"id": "sub", "displayName": "a", "childFolderCount": 0}]}).encode()
            else:
                mails = sorted(box[path.split("/")[1]], key=lambda m: m[1], reverse=q["$orderby"].endswith("desc"))
                stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if since := q.get("$filter", "").removeprefix("receivedDateTime ge "):
                    mails = [m for m in mails if stamp(m[1]) >= since]
                skip = int(q.get("$skip", 0))
                page = {"value": [{"id": m[0], "receivedDateTime": stamp(m[1])} for m in mails[skip:skip + 2]]}  # small pages
                if len(mails) > skip + 2:
                    page["@odata.nextLink"] = fake.next or f"{graph.API}{url.path.removeprefix('/v1.0')}?{urlencode(q | {'$skip': skip + 2})}"
                body = json.dumps(page).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(graph, "API", f"http://127.0.0.1:{server.server_port}/v1.0")
    monkeypatch.setattr(oauth, "access_token", lambda *a: "T")
    fake.settings = SettingsFile(tmp_path)
    fake.account = Account("o", "me@outlook.com", "h", username="me@outlook.com", auth="microsoft")
    yield fake
    server.shutdown()
    server.server_close()


def raw(subject):
    return f"From: A <a@x.com>\nSubject: {subject}\nMessage-ID: <{subject}@x>\n\nbody {subject}".encode()


def test_outlook_mail(outlook, store):
    now = int(time.time())
    with outlook.settings.update() as s:
        s.general.initial_sync, s.general.max_message_mb, s.channels = 3, 1, [tg()]
    outlook.box["inbox"] = [(f"old{i}", now - 5000 + i, raw(f"old{i}")) for i in range(5)]

    def sync(worker=None):
        worker = worker or graph.GraphWorker(outlook.account, "INBOX", outlook.settings, store)
        worker.path, worker.done = "me/mailFolders/inbox/messages", getattr(worker, "done", set())
        with graph.Graph(outlook.account, outlook.settings) as g:
            worker.sync(g)
        return worker
    mails = lambda: {(m["subject"], m["is_new"]) for m in store.search(limit=50)}
    worker = sync()
    assert mails() == {("old2", 0), ("old3", 0), ("old4", 0)} and not store.waiting()
    outlook.log.clear()
    sync(worker)
    assert not [p for p in outlook.log if p.endswith("$value")], "nothing is downloaded twice"

    outlook.box["inbox"] += [(f"new{i}", now - 10 + i, raw(f"new{i}")) for i in range(5)]
    sync(worker)
    assert {s for s, new in mails() if new} == {f"new{i}" for i in range(5)}
    # Appears late, with an earlier receive time than mail already seen; also after a restart.
    outlook.box["inbox"].append(("late", now - 60, raw("late")))
    sync()
    assert ("late", 1) in mails() and len(mails()) == 9
    pushes = store.waiting()["t"]
    assert pushes == 6, "each new mail is pushed once"

    outlook.box["inbox"].append(("big", now, raw("big") + b"x" * 2**21))
    sync()
    big = next(m for m in store.search(limit=50) if m["subject"] == "big")
    assert big["truncated"] and len(big["body"]) < 2**20 + 1


def test_outlook_after_imap(outlook, store):
    """An account that an older version read over IMAP goes on where it was."""
    now = int(time.time())
    outlook.box["inbox"] = [("seen", now - 30, raw("seen")), ("next", now, raw("next"))]
    store.save_folder("o", "INBOX", 2**31, 77, now - 20)
    for _ in range(2):
        worker = graph.GraphWorker(outlook.account, "INBOX", outlook.settings, store)
        worker.path, worker.done = "me/mailFolders/inbox/messages", set()
        with graph.Graph(outlook.account, outlook.settings) as g:
            worker.sync(g)
        assert [m["subject"] for m in store.search()] == ["next"]


def test_outlook_folders(outlook):
    assert graph.folders(outlook.account, outlook.settings) == ["INBOX", "工作", "工作/a"]
    outlook.fail = True
    with pytest.raises(graph.GraphError, match="403.*ErrorAccessDenied"):
        graph.folders(outlook.account, outlook.settings)


def test_outlook_token_stays_with_microsoft(outlook):
    outlook.box["inbox"] = [(str(i), i, b"") for i in range(5)]
    outlook.next = "http://evil.example/v1.0/"
    with graph.Graph(outlook.account, outlook.settings) as g, pytest.raises(graph.GraphError, match="无效的地址"):
        list(g.items("me/mailFolders/inbox/messages", orderby="receivedDateTime asc"))


def test_outlook_worker_runs(outlook, store):
    outlook.box["work"] = [("w", int(time.time()), raw("w"))]
    good, missing = (graph.GraphWorker(outlook.account, f, outlook.settings, store) for f in ("工作", "没有"))
    for w in (good, missing):
        w.start()
    for _ in range(100):
        health = {h["folder"]: h for h in store.health()}
        if len(health) == 2:
            break
        time.sleep(0.05)
    for w in (good, missing):
        w.stop.set()
        w.join(5)
    assert health["工作"]["ok"] and "没有文件夹 没有" in health["没有"]["error"]
    assert [m["subject"] for m in store.search()] == ["w"]


def test_oauth(tmp_path, monkeypatch):
    acc = Account("ms/1", "a@outlook.com", "h", username="a@outlook.com", auth="microsoft")
    app = Microsoft("cid")
    replies = iter([
        {"device_code": "d", "user_code": "ABC", "verification_uri": "https://x", "interval": 0, "expires_in": 60},
        {"access_token": "X", "refresh_token": "X", "expires_in": 10, "id_token": id_token("other@x.com")},
        {"error": "authorization_pending"},
        {"access_token": "A1", "refresh_token": "R1", "expires_in": 10, "id_token": id_token("A@Outlook.com")},
        {"access_token": "A2", "expires_in": 3600},
        {"error": "invalid_client", "error_description": "AADSTS700016: no such app\nTrace ID: 1"},
    ])
    sent = []

    def post(url, data, timeout, proxy):
        sent.append(data)
        return httpx.Response(200, json=next(replies))
    monkeypatch.setattr(oauth.httpx, "post", post)
    stop = threading.Event()

    with pytest.raises(oauth.OAuthError, match="登录"):
        oauth.access_token(acc, app, tmp_path)
    start = oauth.begin(app)
    assert not oauth.finish(acc, app, start, tmp_path, "", lambda: False, stop), "cancelled"
    with pytest.raises(oauth.OAuthError, match="登录的是 other@x.com"):
        oauth.finish(acc, app, start, tmp_path, "", lambda: True, stop)
    assert not oauth.signed_in(acc, app, tmp_path), "the wrong account is not kept"
    assert oauth.finish(acc, app, start, tmp_path, "", lambda: True, stop)
    assert oauth.signed_in(acc, app, tmp_path)
    assert oauth.access_token(acc, app, tmp_path) == "A2", "nearly expired token is refreshed"
    assert sent[-1]["refresh_token"] == "R1"
    assert "openid" in sent[0]["scope"] and "openid" not in sent[-1]["scope"], "older sign-ins never agreed to more"
    assert oauth.access_token(acc, app, tmp_path) == "A2", "cached; no further request"
    assert all(f.stat().st_mode & 0o077 == 0 for f in tmp_path.glob("token-*"))
    with pytest.raises(oauth.OAuthError, match="no such app$"):
        oauth.begin(app)
    with monkeypatch.context() as m:
        m.setattr(oauth, "SCOPE", "something else")
        assert not oauth.signed_in(acc, app, tmp_path), "a sign-in by an older version asks for a new one"
    oauth.forget(acc, tmp_path)
    assert not oauth.signed_in(acc, app, tmp_path)


def test_settings_of_older_versions(tmp_path):
    """The Microsoft app used to be stored with every account; its sign-ins stay valid."""
    f = SettingsFile(tmp_path)
    with f.update() as s:
        s.accounts = [Account("g", "g@gmail.com", "h", password="p"),
                      Account("o", "o@outlook.com", "h", username="o@outlook.com", auth="microsoft"),
                      Account("p", "p@outlook.com", "h", auth="microsoft")]
    raw = json.loads(f.path.read_text())
    del raw["microsoft"]
    for a, id in zip(raw["accounts"], ("", "cid", "cid")):
        del a["group"], a["note"]
        a |= {"client_id": id, "tenant": "common"}
    f.path.write_text(json.dumps(raw))
    token = oauth._file(f.current.accounts[1], tmp_path)
    token.write_text(json.dumps({"access_token": "A", "refresh_token": "R", "expires_at": time.time() + 3000, "scope": oauth.SCOPE}))

    assert f.current.microsoft == Microsoft("cid", "common", 20)
    assert oauth.access_token(f.current.accounts[1], f.current.microsoft, tmp_path) == "A"
    with f.update():
        pass
    saved = json.loads(f.path.read_text())
    assert saved["microsoft"]["client_id"] == "cid" and not any("client_id" in a for a in saved["accounts"])
    assert saved["accounts"][0]["password"] == "p" and saved["mcp_token"] == raw["mcp_token"]

    raw["accounts"][1]["poll_seconds"], raw["accounts"][0]["poll_seconds"] = 300, 15
    f.path.write_text(json.dumps(raw))
    assert f.current.microsoft.poll_seconds == 300, "a chosen interval is kept"


@pytest.mark.parametrize("subject,body,code", [
    ("登录验证", "您的验证码为：123456，5分钟内有效，请勿泄露。", "123456"),
    ("验证码", "尊敬的用户：\n\n8841\n\n如非本人操作请忽略。客服电话 4008123123", "8841"),
    ("【某某】动态密码", "用户 20261224 你好，动态密码：907 114", "907114"),
    ("482913 是你的验证码", "请勿转发", "482913"),
    ("G-528194 is your Google verification code", "", "528194"),
    ("Your GitHub launch code", "Continue signing up by entering the code below:\n\n73920184\n", "73920184"),
    ("[GitHub] Please verify your device", "Verification code: 031337\n\n© 2026 GitHub", "031337"),
    ("Slack confirmation code: XRT-9KP", "", "XRT-9KP"),
    ("Steam", "Login Code\nK7M2Q\n", "K7M2Q"),
    ("Sign in", "Your one-time password is\n\n4 8 1 5 1 6\n\nIt expires in 10 minutes. Order 99887766", "481516"),
    ("Apple", "Your passcode is 2026.", "2026"),
    ("Microsoft 帐户安全代码", "请对帐户 me**@x.com 使用以下安全代码。\n\n安全代码: 4417\n", "4417"),
    ("Verify", "Use https://x.com/verify/998877?code=112233 or enter the code 664422", "664422"),
    # Not codes to copy
    ("双十二大促", "优惠码 SAVE2026 立减 1000 元", None),
    ("Sale", "Use promo code SAVE20 at checkout, zip code 94107", None),
    ("Your receipt", "Order 12345678, total $1234.00 on 2026-12-24", None),
    ("安全提醒", "验证码请勿告诉他人。2026年12月24日，消费 5000元", None),
    ("Re: code review", "see #48213 and commit 1234567", None),
    ("Build failed", "exit code 1234", None),
    ("备用", "验证码见网页 https://x.com/123456", None),
    # Codes with letters
    ("登录", "您的验证码为 aB3xK9，请勿泄露。", "aB3xK9"),
    ("登录", "验证码：QWKZPD，5 分钟内有效", "QWKZPD"),
    ("登录", "验证码：kqzvtr\n请勿转发", "kqzvtr"),
    ("登录", "验证码：x7k2p9，请勿转发", "x7k2p9"),
    ("登录", "驗證碼：Ｋ８Ｍ２Ｑ４", "K8M2Q4"),
    ("Sign in", "Your verification code is HJKLMN. DO NOT SHARE it.", "HJKLMN"),
    ("Sign in", "Your verification code is xKqWzP.", "xKqWzP"),
    ("Confirm your email", "Your verification code:\n\nBDFKQR\n\nVERIFY EMAIL", "BDFKQR"),
    ("Device login", "Enter the code below to sign in:\n\nWDJB-MJHT\n", "WDJB-MJHT"),
    ("Sign in", "Enter this login code\n\nx7k2-p9qm\n\nThanks, Bob", "x7k2-p9qm"),
    ("Login", "Here is the Steam Guard code you need to login to account bob1234:\n\nK7M2Q\n\nBye", "K7M2Q"),
    ("Slack", "Your confirmation code is below - enter it in your browser.\n\nXRT-KPQ\n", "XRT-KPQ"),
    # Words are not codes
    ("News", "Our security code of conduct changed. Read section 4821 for details", None),
    ("Security", "Your verification code is required to sign in", None),
    ("Security", "Your verification code is EXPIRED", None),
    ("Security", "Verification code: PLEASE DO NOT SHARE", None),
    ("Confirm", "Enter your verification code:\n\nVERIFY\n", None),
    ("Welcome", "Get your verification code from the GitHub app on your iPhone15", None),
    ("验证码", "验证码已发送至 login 页面，请用 Chrome 打开", None),
    ("Big sale", "Use code SAVE20 today, 20% off", None),
    ("Sale", "Use code: SUMMER at checkout", None),
    # Old codes
    ("验证", "旧验证码 111222 已失效\n新的验证码：482913", "482913"),
    ("验证", "验证码：482913\n旧验证码 111222 已失效", "482913"),
    ("验证", "旧验证码 111222 已失效，新验证码 482913", "482913"),
    ("验证", "您的新验证码是 482913，之前的验证码已失效。", "482913"),
    ("验证", "旧验证码\n111222\n新验证码\n482913", "482913"),
    ("验证", "验证码 111222 已过期，请重新获取。", None),
    ("验证", "您之前收到的验证码 111222 不再有效。", None),
    ("验证", "验证码 111222（已失效）\n验证码 482913", "482913"),
    ("验证", "原验证码：aB3xK9 已作废，当前验证码：Zk81Qp", "Zk81Qp"),
    ("Verify", "Your previous code 111222 is no longer valid. Your new code is 482913.", "482913"),
    ("Verify", "Your verification code 111222 has expired.", None),
    ("Verify", "Your old code 111222 was replaced by 482913, the new verification code.", "482913"),
    # ... but these are still good
    ("验证", "验证码 482913，5分钟后失效，请勿泄露", "482913"),
    ("验证", "验证码：482913，如已过期请重新获取", "482913"),
    ("验证", "验证码：482913\n已失效？点击重新获取", "482913"),
    ("验证", "请回到之前的页面输入验证码 482913", "482913"),
    ("Verify", "Your code is 482913. If it has expired, request a new code.", "482913"),
    ("Verify", "Your code is 482913 and will expire in 10 minutes. Earlier codes are no longer valid.", "482913"),
    # Quoted mail
    ("Re: Your verification code", "Thanks!\n\nOn Mon, Dec 21, 2026 at 9:00, X <x@x.com> wrote:\n> Your verification code is 111222", None),
    ("回复: 验证码", "收到，谢谢\n\n------------------ 原始邮件 ------------------\n发件人: X\n您的验证码是 111222", None),
    ("Re: 111222 is your verification code", "ok", None),
    ("Question", "see\n> Your verification code is 111222", None),
    ("Fwd: Sign in", "---------- Forwarded message ---------\nFrom: X\n\nYour verification code is 482913", "482913"),
    # Numbers with another name
    ("Order", "verification code: order number 123456", None),
    ("付款验证", "订单号：88667755，验证码：482913", "482913"),
    ("付款验证", "验证码：482913，订单号 88667755", "482913"),
    ("付款验证", "请勿泄露验证码。订单号：88667755", None),
    ("验证", "您尾号 6411 的卡正在付款，验证码 482913", "482913"),
    ("验证", "验证码已发送到手机 138****1234", None),
    ("验证", "验证码 1440 分钟内有效", None),
    ("Policy", "Your verification code expires in 2026", None),
    ("验证", "请使用验证码登录。发送日期 20261224", None),
    # Which one?
    ("Verify", "Your verification code is 123456 or 654321", None),
    ("验证", "登录验证码：123456\n提现验证码：654321", None),
    ("Verify", "Your verification code: 482913\n\nAgain, your verification code: 482913", "482913"),
    ("", "", None),
])
def test_find_code(subject, body, code):
    assert find_code(subject, body) == code


def test_find_code_is_fast_on_hostile_mail():
    for piece in ("验证码 111222 旧", "code ", "A1b2 ", "旧的的的", "is is ", "On x wrote ", "-----", "> 1", "1 2 3 ", "**\n", "previous your the ", "((((", "如下您的"):
        began = time.monotonic()
        find_code(piece * 500, piece * 10000)
        assert time.monotonic() - began < 1, piece
