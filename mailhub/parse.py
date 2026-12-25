"""Turn raw RFC 822 bytes into plain fields. Must never raise on malformed mail."""

import base64
import email
import hashlib
import re
from dataclasses import dataclass
from email.header import decode_header
from email.utils import getaddresses
from html.parser import HTMLParser
from urllib.parse import unquote

# Mail labelled gb2312/gbk routinely contains characters only gb18030 has.
CHARSETS = {"gb2312": "gb18030", "gbk": "gb18030", "x-gbk": "gb18030"}


MAX_HTML = 2_000_000  # characters
MAX_PICTURES = 5_000_000  # bytes of pictures inside one mail that are kept for display
PICTURES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}


@dataclass
class Parsed:
    sender: str = ""
    recipients: str = ""
    subject: str = ""
    message_id: str = ""
    body: str = ""
    attachments: list[dict] | None = None
    fingerprint: str = ""
    refs: str = ""  # Message-IDs of the mails this one answers, separated by spaces
    html: str = ""  # as sent, but with its enclosed pictures in it; see html.py for showing it


def decode(data: bytes, charset: str | None) -> str:
    charset = (charset or "utf-8").lower()
    for cs in (CHARSETS.get(charset, charset), "utf-8", "gb18030"):
        try:
            return data.decode(cs)
        except (LookupError, UnicodeError, ValueError):
            pass
    return data.decode("utf-8", "replace")


def _header(value) -> str:
    if value is None:
        return ""
    try:
        parts = decode_header(value)
    except Exception:
        parts = [(str(value), None)]
    text = "".join(
        p if isinstance(p, str) else decode(p, cs or "utf-8") for p, cs in parts
    )
    return _clean(" ".join(text.split()))


def _clean(text: str) -> str:
    """Drop NULs and lone surrogates, which SQLite and JSON reject."""
    return text.replace("\0", "").encode("utf-8", "replace").decode("utf-8")


def _addresses(values) -> str:
    out = []
    # Split before decoding: a decoded display name may contain commas.
    # Raw 8-bit headers arrive as Header objects, whose str() loses the text.
    raw = [v if isinstance(v, str) else _header(v) for v in values]
    for name, addr in getaddresses(raw, strict=False):
        name, addr = _header(name), _header(addr)
        if name or addr:
            out.append(f"{name} <{addr}>" if name and addr else name or addr)
    return ", ".join(out)


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "tr", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "blockquote"}
    SKIP = {"script", "style", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.links: list[tuple[str, int]] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "td":
            self.out.append(" ")
        elif tag == "a":
            self.links.append((dict(attrs).get("href") or "", len(self.out)))

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "a" and self.links:
            href, start = self.links.pop()
            text = "".join(self.out[start:]).strip()
            if text and href.startswith(("http://", "https://")) and href != text:
                self.out.append(f" ({href})")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    parser = _Text()
    try:
        parser.feed(html)
        parser.close()
        return "".join(parser.out)
    except Exception:
        return re.sub(r"<[^>]*>", " ", html)


def _tidy(text: str) -> str:
    # Zero-width characters are newsletter padding.
    text = re.sub(r"[\u200b-\u200d\u2060\ufeff\u00ad\u034f]", "", text)
    lines = (re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_SELECTOR = re.compile(r"""[\w.#@*,:>+~()\[\]="'%\s-]*""", re.A)
_BRACE = re.compile(r"[{}]")
_DECLARATION = re.compile(r"\s*[\w-]+\s*:", re.A)


def without_css(text: str) -> str:
    """Some senders make the plain text by removing the tags only, which leaves the style sheet at its start.

    Scanned by hand: mail is hostile input, and a single pattern for this could take forever."""
    at = rules = 0
    while True:
        while True:  # between two rules
            if text[at:at + 1].isspace() or (rules and text[at:at + 1] == "}"):
                at += 1
            elif text.startswith(("<!--", "-->"), at):
                at += 4 if text[at] == "<" else 3
            elif text.startswith("/*", at) and (end := text.find("*/", at)) > 0:
                at = end + 2
            elif text.startswith(("@import", "@charset"), at) and (end := text.find(";", at, at + 1000)) > 0:
                at = end + 1
            else:
                break
        opening = text.find("{", at, at + 400)
        if opening < 0 or not _SELECTOR.fullmatch(text, at, opening):
            break
        depth = 0
        for brace in _BRACE.finditer(text, opening):
            depth += 1 if brace[0] == "{" else -1
            if depth == 0:
                break
        content = text[opening + 1:brace.start()].lstrip()
        if depth or (content and not content.startswith("/*") and "{" not in content and not _DECLARATION.match(content)):
            break
        at, rules = brace.end(), rules + 1
    return text[at:] if rules > 1 else text


def parse(raw: bytes) -> Parsed:
    try:
        return _parse(raw)
    except Exception as e:
        return Parsed(
            subject="(无法解析的邮件)",
            body=f"解析失败: {type(e).__name__}",
            attachments=[],
            fingerprint=hashlib.sha256(raw).hexdigest(),
        )


def _parse(raw: bytes) -> Parsed:
    msg = email.message_from_bytes(raw)
    plain, html, attachments, pictures = [], [], [], {}
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename or part.get_content_disposition() == "attachment" or not ctype.startswith("text/"):
            attachments.append({"name": _header(filename) or "(未命名)", "type": ctype, "size": len(payload)})
            cid = str(part.get("Content-ID") or "").strip().strip("<>")
            if cid and ctype in PICTURES:
                pictures[cid] = (ctype, payload, attachments[-1], part.get_content_disposition() == "attachment")
        elif ctype == "text/html":
            html.append(decode(payload, part.get_content_charset()))
        else:
            plain.append(decode(payload, part.get_content_charset()))

    body = original = _tidy("\n".join(plain)) or _tidy("\n".join(html_to_text(h) for h in html))
    if (text := without_css(body)) != body:
        body = _tidy("\n".join(html_to_text(h) for h in html)) or text
    result = Parsed(
        sender=_addresses(msg.get_all("From", [])),
        recipients=_addresses(msg.get_all("To", []) + msg.get_all("Cc", [])),
        subject=_header(msg.get("Subject")) or "(无主题)",
        message_id=_header(msg.get("Message-ID")),
        refs=" ".join(_refs(msg)),
        body=_clean(body),
        html=_clean(_with_pictures("\n".join(html), pictures, attachments)),
        attachments=attachments,
    )
    # Message-ID alone is not enough: some senders reuse one, and that must not hide mail.
    # Must stay the same between versions, or stored mail would be taken for new mail.
    key = "\0".join([result.message_id, str(msg.get("Date")), result.sender, result.subject, _clean(original)])
    result.fingerprint = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()
    return result


def _refs(msg) -> list[str]:
    ids = [i for name in ("References", "In-Reply-To") for v in msg.get_all(name, []) for i in message_ids(_header(v))]
    ids = list(dict.fromkeys(ids))
    return ids[:1] + ids[1:][-50:]  # the first one names the thread


def message_ids(text: str) -> list[str]:
    return re.findall(r"<[^<>\s]{3,300}>", text)


REPLY = re.compile(r"\s*(?:(?:re|aw|sv|fwd?|wg|回复|回覆|答复|答覆|转发|轉發|轉寄)\s*(?:\[\d+\])?\s*[:：]\s*)+", re.I)


def base_subject(subject: str) -> str:
    return " ".join(REPLY.sub("", subject[:1000], count=1).split()).lower()


def addresses(text: str) -> set[str]:
    return {a.lower() for a in re.findall(r"[^\s<>,\"]+@[^\s<>,\"]+", text or "")}


def sender_address(sender: str) -> str:
    """The address of "Name <address>". The name is up to the sender and may look like another address."""
    m = re.search(r"<([^<>]*)>\s*$", sender)
    address = (m[1] if m else sender).strip().lower()
    return address if re.fullmatch(r"[^\s<>]+@[^\s<>]+", address) else ""


def _with_pictures(html: str, pictures: dict, attachments: list[dict]) -> str:
    """Puts enclosed pictures (cid:) into the HTML. Those are part of the text and no longer listed as attachments."""
    if len(html) > MAX_HTML:
        return ""
    left = MAX_PICTURES
    ready = {}

    def picture(m):
        nonlocal left
        cid = unquote(m[1])
        if cid not in ready and cid in pictures:
            ctype, payload, entry, attached = pictures[cid]
            if len(payload) > left:
                return m[0]
            left -= len(payload)
            ready[cid] = f"data:{ctype};base64,{base64.b64encode(payload).decode()}"
            if not attached:
                attachments.remove(entry)
        return ready.get(cid, m[0])
    # Each use repeats the picture, so stop a mail that uses one very often.
    return re.sub(r"cid:([^\"'\s)>]+)", picture, html, count=100)


def preview(body: str, limit: int) -> str:
    text = re.sub(r"\(?https?://\S{60,}", "[链接]", body)
    text = re.sub(r"\n{2,}", "\n", text).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"
