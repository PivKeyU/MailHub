"""The services that new mail can be pushed to: what each needs, and how to send to it.

A note is what is pushed, before it is put into the form of a service:
  {"kind": "mail", "subject", "sender", "account", "files": [names], "text", "code"}
  {"kind": "alert", "title", "text"}      from mailhub itself
  {"kind": "ai", "text"}                  from the AI
"""

import base64
import hashlib
import hmac
import re
import time
from urllib.parse import quote, urlsplit

import httpx

from . import telegram


def _field(key, label, hint="", placeholder="", secret=False, optional=False):
    return {"key": key, "label": label, "hint": hint, "placeholder": placeholder, "secret": secret, "optional": optional}


# The page builds its form from this. `about` says where to get what is asked for. Changing a field in `target`
# sends pushes elsewhere, so saved secrets are not carried over then.
KINDS = {
    "telegram": {"name": "Telegram", "about": "在 Telegram 找 @BotFather，发送 /newbot 得到 Bot Token。然后给你的 bot 发一条消息，再点“自动获取”。", "target": (), "fields": [
        _field("bot_token", "Bot Token", placeholder="123456:ABC-DEF", secret=True),
        _field("chat_id", "Chat ID", placeholder="123456789")]},
    "bark": {"name": "Bark", "about": "iPhone 推送 App。打开 Bark，复制首页的推送地址，整段粘贴到下面即可。", "target": ("server",), "fields": [
        _field("key", "推送地址或 Key", placeholder="https://api.day.app/你的Key/", secret=True),
        _field("server", "服务器", "自己搭建了 Bark 服务器时才需要改", "https://api.day.app", optional=True)]},
    "wecom": {"name": "企业微信", "about": "在群聊的“消息推送”（群机器人）里添加一个，复制它的 Webhook 地址。", "target": ("url",), "fields": [
        _field("url", "Webhook 地址", placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…", secret=True)]},
    "dingtalk": {"name": "钉钉", "about": "在群设置里添加“自定义机器人”，安全设置选“加签”，复制 Webhook 地址和加签密钥。", "target": ("url",), "fields": [
        _field("url", "Webhook 地址", placeholder="https://oapi.dingtalk.com/robot/send?access_token=…", secret=True),
        _field("sign", "加签密钥", "安全设置选了“加签”时填写", "SEC…", secret=True, optional=True)]},
    "feishu": {"name": "飞书", "about": "在群设置里添加“自定义机器人”，复制 Webhook 地址。开启了“签名校验”就把密钥也填上。", "target": ("url",), "fields": [
        _field("url", "Webhook 地址", placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/…", secret=True),
        _field("sign", "签名密钥", "开启了“签名校验”时填写", secret=True, optional=True)]},
    "serverchan": {"name": "Server酱", "about": "推送到微信或 Server酱 App。登录 sct.ftqq.com 或 sc3.ft07.com，复制 SendKey。", "target": (), "fields": [
        _field("key", "SendKey", placeholder="SCT… 或 sctp…", secret=True)]},
    "ntfy": {"name": "ntfy", "about": "开源推送 App，不用注册。在 App 里订阅一个主题，把主题名填到下面。公共服务器上知道主题名的人都能看到推送，请起一个别人猜不到的名字。", "target": ("server",), "fields": [
        _field("topic", "主题", placeholder="mailhub-一串随机字符"),
        _field("server", "服务器", "", "https://ntfy.sh", optional=True),
        _field("token", "访问令牌", "服务器要求登录时填写", "tk_…", secret=True, optional=True)]},
    "discord": {"name": "Discord", "about": "在频道设置的“整合”里新建 Webhook，复制它的地址。", "target": ("url",), "fields": [
        _field("url", "Webhook 地址", placeholder="https://discord.com/api/webhooks/…", secret=True)]},
    "webhook": {"name": "自定义 Webhook", "about": "把每条推送以 JSON 格式 POST 到你自己的地址，可以接到其他程序或自动化工具。", "target": ("url",), "fields": [
        _field("url", "地址", placeholder="https://example.com/hook", secret=True),
        _field("token", "令牌", "填写后放在 Authorization: Bearer 请求头里", secret=True, optional=True)]},
}

# Addresses that contain a key may only go to the service they belong to.
_ADDRESS = {
    "wecom": r"https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[\w-]+",
    "dingtalk": r"https://oapi\.dingtalk\.com/robot/send\?access_token=\w+",
    "feishu": r"https://open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[\w-]+",
    "discord": r"https://(?:\w+\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+",
}
PROXIED = ("telegram", "discord")  # blocked in mainland China; the others are reached directly
GAP = {"wecom": 3.1, "dingtalk": 3.1}  # seconds between messages: at most 20 a minute, or the robot is shut out for a while
LIMIT = {"wecom": 2000, "ntfy": 3500, "bark": 2000}  # bytes of text; the others count characters


class PushError(Exception):
    """final: this message is refused for good. wait: seconds the service asks to wait."""

    def __init__(self, why: str, final=False, wait: float | None = None):
        super().__init__(why)
        self.final, self.wait = final, wait


def _web_address(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return bool(parts.scheme in ("http", "https") and parts.hostname and parts.port != 0 and not re.search(r"\s", url))
    except ValueError:
        return False


def check_options(kind: str, given: dict[str, str], old: dict[str, str] | None) -> dict[str, str]:
    """The options to save. An empty secret means the saved one. Raises ValueError with a message for the page."""
    fields, given = KINDS[kind]["fields"], dict(given)
    if kind == "bark" and (m := re.fullmatch(r"(https?://[^/\s]+)/([^/\s?]+).*", given["key"])):
        given["server"], given["key"] = m[1], m[2]
    for f in fields:
        if f["key"] == "server":
            given["server"] = (given["server"] or f["placeholder"]).rstrip("/")
            if not _web_address(given["server"]):
                raise ValueError("服务器地址格式不对，应以 https:// 或 http:// 开头")
    old = old or {}
    moved = any(given[k] and given[k] != old.get(k) for k in KINDS[kind]["target"])
    for f in fields:
        key = f["key"]
        if f["secret"] and not given[key] and old.get(key):
            if not moved:
                given[key] = old[key]
            elif not f["optional"]:  # otherwise a hijacked session could send the saved key to its own server
                raise ValueError(f"修改了服务器，请重新填写{f['label']}")
        if not given[key] and not f["optional"]:
            raise ValueError(f"请填写{f['label']}")
    if kind == "telegram":
        if not re.fullmatch(r"\d+:[\w-]+", given["bot_token"]):
            raise ValueError("Bot Token 格式不对，应类似 123456:ABC-DEF")
        if not re.fullmatch(r"-?\d+|@\w+", given["chat_id"]):
            raise ValueError("Chat ID 应是数字，或以 @ 开头的频道名")
    elif kind in _ADDRESS and not re.fullmatch(_ADDRESS[kind], given["url"], re.A):
        raise ValueError(f"这不是{KINDS[kind]['name']}的 Webhook 地址，请重新复制完整的地址")
    elif kind == "webhook" and not _web_address(given["url"]):
        raise ValueError("地址格式不对，应以 https:// 或 http:// 开头")
    elif kind == "serverchan" and not re.fullmatch(r"SCT\w+|sctp\d+t\w+|scx-[1-9]\d{0,19}-[\w-]+", given["key"], re.A):
        raise ValueError("SendKey 格式不对，应以 SCT、sctp 或 scx- 开头")
    elif kind == "bark" and not re.fullmatch(r"[\w-]+", given["key"], re.A):
        raise ValueError("Key 格式不对，请从 Bark 首页重新复制")
    elif kind == "ntfy" and not re.fullmatch(r"[\w-]{1,64}", given["topic"], re.A):
        raise ValueError("主题只能用字母、数字、- 和 _，最多 64 位")
    if not all(v.isascii() for k, v in given.items() if k in ("sign", "token")):
        raise ValueError("密钥或令牌里有不支持的字符，请重新复制")
    return given


# --- wording ---

def _cut(text: str, size: int) -> str:
    raw = text.encode(errors="replace")
    return text if len(raw) <= size else raw[:size - 3].decode(errors="ignore") + "…"


def wording(note: dict) -> tuple[str, str]:
    """Title and text in plain characters. The code comes first, so that the notification already shows it."""
    if note["kind"] == "alert":
        return note["title"], note["text"]
    if note["kind"] == "ai":
        return "AI 消息", note["text"]
    lines = [note["subject"]] if note["code"] else []
    lines += [f"发件人: {note['sender']}", f"邮箱: {note['account']}"]
    if note["files"]:
        lines.append("附件: " + ", ".join(note["files"])[:200])
    if note["text"]:
        lines += ["", note["text"]]
    return (f"验证码 {note['code']}" if note["code"] else note["subject"]), "\n".join(lines)


def split(kind: str, text: str) -> list[str]:
    """A long message in parts that the service accepts."""
    size = LIMIT[kind] - 100 if kind in LIMIT else 1700 if kind == "discord" else 3500
    parts, used = [""], 0
    for c in text:
        n = len(c.encode(errors="replace")) if kind in LIMIT else 1
        if used + n > size:
            parts.append("")
            used = 0
        parts[-1] += c
        used += n
    return parts


def _plain(text: str) -> str:
    """For services that read Markdown. Mail must not bring its own links or pictures: loading one would tell
    the sender that it was read. Bare addresses stay as they are, or they would not work."""
    return "".join(part if i % 2 else re.sub(r"([\\`*_{}\[\]()#+!|<>~&-])", r"\\\1", part)
                   for i, part in enumerate(re.split(r"(https?://[\w./?=&%#:,;@+-]+)", text)))


# --- sending ---

def _post(url: str, proxy="", **kw) -> tuple[int, dict]:
    """Never raise_for_status(): its message would contain the address with the key."""
    r = httpx.post(url, timeout=20, proxy=proxy or None, **kw)
    try:
        reply = r.json()
    except ValueError:
        reply = {}
    return r.status_code, reply if isinstance(reply, dict) else {}


def _refused(status: int, why="", reply: dict | None = None):
    if status == 429:
        try:
            wait = float((reply or {}).get("retry_after", 60))
        except (TypeError, ValueError):
            wait = 60
        raise PushError("发送太频繁，稍后自动重试", wait=min(max(wait, 1), 3600) + 1)
    raise PushError(f"对方返回 {status}" + (f"：{str(why)[:200]}" if why else ""), final=status in (400, 413, 422))


def _bark(o, note, proxy):
    title, text = wording(note)
    status, reply = _post(o["server"] + "/push", json={
        "device_key": o["key"], "title": title[:200], "body": _cut(text, LIMIT["bark"]), "group": "mailhub"}
        | ({"copy": note["code"], "autoCopy": "1", "level": "timeSensitive"} if note.get("code") else {}))
    if status == 400:  # an unknown key, which is no fault of the message
        raise PushError(f"Bark 返回 400：{str(reply.get('message', ''))[:200]}")
    if status != 200:
        _refused(status, reply.get("message"))


def _robot(name: str, url: str, body: dict, limits: tuple):
    """The robots of the Chinese chat services answer 200 and give the outcome in the body."""
    status, reply = _post(url, json=body)
    code = next((reply[k] for k in ("errcode", "code", "StatusCode") if k in reply), None)
    if status == 200 and code == 0:
        return
    why = reply.get("errmsg") or reply.get("msg") or reply.get("StatusMessage") or ""
    if code in limits:
        _refused(429)
    raise PushError(f"{name}返回 {code if code is not None else status}：{str(why)[:200]}")


def _wecom(o, note, proxy):
    _robot("企业微信", o["url"], {"msgtype": "text", "text": {"content": _cut("\n".join(wording(note)), LIMIT["wecom"])}}, (45009,))


def _dingtalk(o, note, proxy):
    url = o["url"]
    if o["sign"]:
        now = str(round(time.time() * 1000))
        sign = hmac.digest(o["sign"].encode(), f"{now}\n{o['sign']}".encode(), "sha256")
        url += f"&timestamp={now}&sign={quote(base64.b64encode(sign), safe='')}"
    _robot("钉钉", url, {"msgtype": "text", "text": {"content": _cut("\n".join(wording(note)), 15000)}}, (130101, 660026))


def _feishu(o, note, proxy):
    # Feishu reads tags in the text; <at user_id="all"> in a mail would call everybody in the group.
    body = {"msg_type": "text", "content": {"text": _cut(re.sub(r"<(?=/?at\b)", "＜", "\n".join(wording(note)), flags=re.I), 15000)}}
    if o["sign"]:
        now = str(int(time.time()))
        body |= {"timestamp": now, "sign": base64.b64encode(hmac.digest(f"{now}\n{o['sign']}".encode(), b"", hashlib.sha256)).decode()}
    _robot("飞书", o["url"], body, (9499, 11232))


def _serverchan(o, note, proxy):
    key, (title, text) = o["key"], wording(note)
    if key.startswith("scx-"):
        url = f"https://{key.split('-')[1]}.max.ft07.com/{key}.send"
    elif m := re.match(r"sctp(\d+)t", key):
        url = f"https://{m[1]}.push.ft07.com/send/{key}.send"
    else:
        url = f"https://sctapi.ftqq.com/{key}.send"
    _robot("Server酱", url, {"title": " ".join(title.split())[:32], "desp": _plain(_cut(text, 15000)).replace("\n", "\n\n")}, ())


def _ntfy(o, note, proxy):
    title, text = wording(note)
    code = note.get("code")
    status, reply = _post(o["server"], headers={"Authorization": "Bearer " + o["token"]} if o["token"] else {}, json={
        "topic": o["topic"], "title": title[:200], "message": _cut(text, LIMIT["ntfy"])}
        | ({"priority": 4, "tags": ["key"], "actions": [{"action": "copy", "label": "复制验证码", "value": code}]} if code else {}))
    if status != 200:
        _refused(status, reply.get("error"), reply=reply)


def _discord(o, note, proxy):
    title, text = wording(note)
    lines = (f"`{note['code']}`\n" if note.get("code") else "") + f"**{_plain(title[:300])}**\n" + _plain(text)
    status, reply = _post(o["url"], proxy, json={"content": lines[:1990], "allowed_mentions": {"parse": []}, "flags": 4})
    if status not in (200, 204):
        _refused(status, reply.get("message"), reply=reply)


def _webhook(o, note, proxy):
    title, text = wording(note)
    status, _ = _post(o["url"], headers={"Authorization": "Bearer " + o["token"]} if o["token"] else {},
                      json={"event": note["kind"], "title": title, "text": text, "code": note.get("code"),
                            "mail": {k: note[k] for k in ("subject", "sender", "account", "files")} if note["kind"] == "mail" else None})
    if not 200 <= status < 300:
        _refused(status)


def _telegram(o, note, proxy):
    try:
        telegram.send(o["bot_token"], o["chat_id"], note, proxy)
    except telegram.Refused as e:
        raise PushError(str(e), e.final, e.wait) from None


_SEND = {"telegram": _telegram, "bark": _bark, "wecom": _wecom, "dingtalk": _dingtalk, "feishu": _feishu,
         "serverchan": _serverchan, "ntfy": _ntfy, "discord": _discord, "webhook": _webhook}


def send(kind: str, options: dict[str, str], note: dict, proxy: str = ""):
    """Raises PushError, or httpx.HTTPError when the service cannot be reached."""
    _SEND[kind]({f["key"]: options.get(f["key"], "") for f in KINDS[kind]["fields"]}, note, proxy if kind in PROXIED else "")
