"""Showing mail as its sender designed it, without letting it do anything."""

import time
from datetime import datetime, timezone
from email.message import EmailMessage

import pytest

from mailhub import html, imap
from mailhub.parse import parse, sender_address, without_css
from mailhub.settings import Account
from test_web import client, login, rt, settings, store  # noqa: F401 (fixtures)

CSS = """body { margin: 0; background-color: #ebedf0 } @font-face { font-family: 'Raleway'; src: local('Raleway'),
url(https://fonts.gstatic.com/s/a.woff2) format('woff2'); unicode-range: U+0100-024F, U+0259; } /* latin */@font-face { src: x; }
table{ border-collapse: collapse; font-family:'Alright Sans LP', "PingFang SC"; } .td-top{ border-radius:6px 6px 0px 0px !important; }
@media only screen and (max-width: 600px) { .a { width: 100% } .b{color:red} }
"""


def mail(plain=None, page=None, picture=None, mid="<1@x>", **picture_args):
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = "S <s@x.com>", "hi", mid
    m.set_content(plain or "")
    if page is not None:
        m.add_alternative(page, subtype="html")
        if picture:
            m.get_payload()[1].add_related(picture, "image", "png", cid="<pic@x>", **picture_args)
    return m.as_bytes()


def shown(page, images=False):
    return html.clean(page, images)[0].split("</head>", 1)[1]


# --- text ---

def test_style_sheet_is_not_text():
    assert without_css(CSS + "尊敬的客户 {x}") == "尊敬的客户 {x}"
    assert parse(mail(CSS + "Refund", "<style>a{}</style><p>费用已退回</p>")).body == "费用已退回"
    assert parse(mail(CSS + "Refund")).body == "Refund", "also when there is nothing else"


@pytest.mark.parametrize("text", ["Hello, use body { margin: 0 } please", "a { b: c }", "{}", "if (x) { return 1 } else { go() }", "", "/* x", "<!-", "-", "}"])
def test_other_text_stays(text):
    assert without_css(text) == text


@pytest.mark.parametrize("text", ["a{", "a ", "/*", "a{b:c}", "a{b:", "/**/", "<!--", "}", "@import x", " "])
def test_hostile_text_takes_no_time(text):
    began = time.monotonic()
    without_css(text * 50000)
    assert time.monotonic() - began < 2


# --- html ---

def test_nothing_active_is_left():
    out = shown("""<html><head><title>t</title><meta http-equiv=refresh content="0;url=https://e/"><base href=//e><link rel=preconnect href=//e></head>
        <body onload=a() bgcolor="#eee"><script>a()</script><SCRIPT/x>b()</script><iframe src=//e>i</iframe><svg><script>c()</script></svg>
        <form action=//e><input name=p><button>B</button></form><a href="java&#10;script:a()" onclick=a()>L</a><a href=" https://ok/?a=1&amp;b=2" target=_top>M</a>
        <img src=x onerror=a()><p style="color:red" id=1>ok &lt;b&gt; &#60;i&#62;</p><!--[if mso]>mso<![endif]--><a href="data:text/html,x">D</a>""").lower()
    for bad in ("script", "iframe", "svg", "<form", "<input", "<meta", "<base", "<link", "onload", "onclick", "onerror", "_top", "mso", "data:", "a()", "<b>"):
        assert bad not in out, bad
    assert 'bgcolor="#eee"' in out and 'style="color:red"' in out and "&lt;b&gt; &#60;i&#62;" in out
    assert 'href="https://ok/?a=1&amp;b=2"' in out and out.count('target="_blank"') == 3


def test_height_does_not_depend_on_the_frame():
    out = shown('<style>.a{min-height:100vh}.v1vh{}</style><p style="height: 50.5dvh;width:9vw">')
    assert "min-height:800px" in out and "height: 404px;width:9vw" in out and ".v1vh{" in out


def test_quotes_cannot_break_out():
    assert shown("""<p title='"><script>x</script>'>a""") == '<p title="&quot;&gt;&lt;script&gt;x&lt;/script&gt;">a'


@pytest.mark.parametrize("page,remote", [
    ('<img src="https://x/a.png" alt="A">', True), ("<table background=//x/a.png>", True), ('<p style="background:url( \'http://x/a.png\')">', True),
    ('<img src="https://x/t.gif" width="1" height="1">', False), ('<img src="data:image/png;base64,AA">', False), ("<p>x", False)])
def test_pictures_are_the_readers_choice(page, remote):
    text, found = html.clean(page, False)
    assert found == remote and ("src=\"https" not in text)
    assert "x/t.gif" not in html.clean(page, True)[0], "a picture nobody can see only reports back"
    assert "http" not in html.policy(False) and "https:" in html.policy(True)
    if page.startswith('<img src="https://x/a'):
        assert 'src="https://x/a.png"' in html.clean(page, True)[0]


def test_enclosed_picture():
    p = parse(mail("x", '<img src="cid:pic@x"><img src="cid:pic@x"><img src="cid:gone">', b"PNG"))
    assert p.html.count("data:image/png;base64,UE5H") == 2 and "cid:gone" in p.html and p.attachments == []
    kept = parse(mail("x", '<img src="cid:pic@x">', b"PNG", disposition="attachment", filename="a.png"))
    assert "UE5H" in kept.html and [a["name"] for a in kept.attachments] == ["a.png"]
    assert [a["size"] for a in parse(mail("x", "no use", b"PNG")).attachments] == [3]


def test_page(client, store):  # noqa: F811
    store.add("a", "INBOX", parse(mail("x", '<b>Hi</b><img src="https://x/a.png">')), 1, False, True)
    store.add("a", "INBOX", parse(mail("only text", mid="<2@x>")), 1, False, True)
    assert client.get("/api/messages/1/html").status_code == 401
    login(client)
    assert "frame-src 'self'" in client.get("/").headers["content-security-policy"]
    m = client.get("/api/messages/1").json()
    assert m["html"] and m["remote_images"] and "<b>" not in str(m)
    r = client.get("/api/messages/1/html")
    policy = r.headers["content-security-policy"]
    assert "<b>Hi</b>" in r.text and "a.png" not in r.text and r.headers["content-type"].startswith("text/html")
    assert "sandbox" in policy and "allow-scripts" not in policy and "default-src 'none'" in policy and "https:" not in policy
    assert "a.png" in client.get("/api/messages/1/html?images=1").text
    assert client.get("/api/messages/2").json()["html"] is False
    assert client.get("/api/messages/9/html").status_code == 404
    store.delete_mail("a")
    assert store.html(1) == ""


@pytest.mark.parametrize("sender,address", [
    ("Shop <News@Shop.example>", "news@shop.example"), ("news@shop.example", "news@shop.example"),
    ('"bank@good.example" <x@evil.example>', "x@evil.example"), ("bank@good.example <x@evil.example> ", "x@evil.example"),
    ("Shop", ""), ("", ""), ("Shop <>", ""), ("a b@c", ""),
])
def test_sender_address(sender, address):
    assert sender_address(sender) == address


def test_pictures_per_sender(client, store, settings):  # noqa: F811
    def add(n, sender):
        m = EmailMessage()
        m["From"], m["Subject"], m["Message-ID"] = sender, "x", f"<{n}@p>"
        m.set_content("x")
        m.add_alternative('<img src="https://x/a.png">', subtype="html")
        store.add("a", "INBOX", parse(m.as_bytes()), n, False, True)

    def shown():
        return [client.get(f"/api/messages/{n}").json()["images"] for n in (1, 2, 3)]

    add(1, "Shop <News@Shop.example>")
    add(2, "Other name <news@shop.example>")
    add(3, '"news@shop.example" <x@evil.example>')
    login(client)
    assert shown() == ["", "", ""] and client.get("/api/messages/1").json()["sender"] == "news@shop.example"

    def choose(**change):
        return client.post("/api/images", json=change)

    assert choose(sender="News@shop.example", show=True).json() == {"always": False, "senders": ["news@shop.example"]}
    assert choose(sender="news@shop.example", show=True).json()["senders"] == ["news@shop.example"], "listed once"
    assert shown() == ["sender", "sender", ""], "only this sender, whatever name others give themselves"
    assert client.get("/api/settings").json()["image_senders"] == ["news@shop.example"]
    assert choose(always=True).json()["senders"] == ["news@shop.example"] and shown() == ["all"] * 3
    assert choose(always=False).status_code == 200 and choose(sender="news@shop.example", show=False).json()["senders"] == []
    assert shown() == ["", "", ""]
    for bad in ({}, {"always": 1}, {"sender": "", "show": True}, {"sender": "x", "show": True}, {"sender": ["a@b"], "show": True}, {"sender": "a@b <c@d>", "show": True}):
        assert choose(**bad).status_code == 400
    with settings.update() as s:
        s.image_senders = [f"{n}@x" for n in range(1000)]
    assert choose(sender="new@x", show=True).status_code == 400 and choose(sender="5@x", show=True).status_code == 200


# --- mail stored by an older version ---

class FakeImap:
    def __init__(self, mails):
        self.mails, self.bodies = mails, []

    def search(self, what):
        return list(self.mails)

    def fetch(self, uids, what):
        out = {}
        for uid in uids:
            received, raw = self.mails[uid]
            out[uid] = {b"INTERNALDATE": datetime.fromtimestamp(received, timezone.utc), b"RFC822.SIZE": len(raw)}
            if what[0].startswith("BODY"):
                out[uid] = {b"BODY[]": raw}
                self.bodies.append(uid)
        return out


def test_old_mail_gets_its_format(settings, store):  # noqa: F811
    raw, gone, other = mail(CSS + "x", "<p>费用已退回</p>"), mail(CSS + "bye", mid="<2@x>"), mail("z", "<p>z", mid="<3@x>")
    for i, r in enumerate((raw, gone)):
        store.add("a", "INBOX", parse(r), 100 + i, False, False)
    store.add("b", "INBOX", parse(other), 100, False, False)
    store._db.execute("DELETE FROM message_html")
    store._db.execute("UPDATE messages SET body=? WHERE id=1", (CSS + "x",))
    store._db.execute("UPDATE messages SET body=? WHERE id=2", (CSS + "bye",))
    store._db.commit()
    worker = imap.FolderWorker(Account("a", "a@x.com", "h"), "INBOX", settings, store)
    source = FakeImap({1: (50, other), 2: (100, raw), 3: (200, other)})
    worker.refill(source)
    assert source.bodies == [2], "only what is missing is fetched"
    assert store.get(1)["body"] == "费用已退回" and "费用" in store.html(1)
    assert store.get(2)["body"] == "bye" and store.html(2) == "", "gone from the mailbox, but at least readable"
    assert store.without_html("a", "INBOX") == set() and store.without_html("b", "INBOX") == {100}
    assert not store.add("a", "INBOX", parse(raw), 100, False, True), "still known as the same mail"
    worker.refilled = False
    worker.refill(None)


def test_failed_refill_is_not_repeated_at_once(settings, store):  # noqa: F811
    store.add("a", "INBOX", parse(mail("x")), 100, False, False)
    store._db.execute("DELETE FROM message_html")
    store._db.commit()
    worker = imap.FolderWorker(Account("a", "a@x.com", "h"), "INBOX", settings, store)
    with pytest.raises(AttributeError):
        worker.refill(None)
    worker.refill(None)  # receiving goes on
    assert store.without_html("a", "INBOX") == {100}, "the next start tries again"
