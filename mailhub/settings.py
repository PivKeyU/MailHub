"""Everything configured on the web page, kept in <data dir>/settings.json.

`current` re-reads the file when it changed, so `mailhub reset-password` and the stdio MCP
process stay in step with a running server.
"""

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import channels, totp

MIN_PASSWORD = 6
MAX_CHANNELS = 20

# What the page needs to know about well-known providers. `name` is the group their mailboxes
# appear in unless the user chose another; `brand` picks the logo (index.html) and colour
# (style.css); `hint` tells where the password comes from.
_NETEASE = "在网页版邮箱的设置里开启 IMAP，生成授权码填在这里。"
PROVIDERS = [
    {"name": "Gmail", "brand": "gmail", "domains": ["gmail.com", "googlemail.com"], "host": "imap.gmail.com",
     "hint": "填应用专用密码，不是登录密码。需要先开启两步验证。", "link": "https://myaccount.google.com/apppasswords"},
    {"name": "Outlook", "brand": "outlook", "domains": ["outlook.com", "hotmail.com", "live.com", "msn.com"], "host": "outlook.office365.com", "auth": "microsoft",
     "hint": "微软不支持密码收信，保存后用微软账户登录。", "link": ""},
    {"name": "QQ 邮箱", "brand": "qq", "domains": ["qq.com", "foxmail.com"], "host": "imap.qq.com", "hint": _NETEASE, "link": ""},
    {"name": "网易邮箱", "brand": "163", "domains": ["163.com"], "host": "imap.163.com", "hint": _NETEASE, "link": ""},
    {"name": "网易邮箱", "brand": "126", "domains": ["126.com"], "host": "imap.126.com", "hint": _NETEASE, "link": ""},
    {"name": "网易邮箱", "brand": "yeah", "domains": ["yeah.net"], "host": "imap.yeah.net", "hint": _NETEASE, "link": ""},
    {"name": "新浪邮箱", "brand": "sina", "domains": ["sina.com"], "host": "imap.sina.com", "hint": _NETEASE, "link": ""},
    {"name": "阿里云邮箱", "brand": "aliyun", "domains": ["aliyun.com"], "host": "imap.aliyun.com", "hint": "", "link": ""},
    {"name": "iCloud", "brand": "icloud", "domains": ["icloud.com", "me.com", "mac.com"], "host": "imap.mail.me.com",
     "hint": "填 App 专用密码，在 Apple 账户的登录与安全里生成。", "link": "https://account.apple.com"},
    {"name": "Yahoo", "brand": "yahoo", "domains": ["yahoo.com"], "host": "imap.mail.yahoo.com", "hint": "填应用专用密码，在账户安全设置里生成。", "link": ""},
    {"name": "LINUX DO", "brand": "linuxdo", "domains": ["linux.do"], "host": "mail.linux.do",
     "hint": "填邮箱的登录密码，开通时由 LINUX DO 站内私信发给你。", "link": ""},
]
OTHER = "其他邮箱"
MICROSOFT_HOST = "outlook.office365.com"


class SettingsError(Exception):
    """Invalid input; the message is shown on the page."""


@dataclass
class Account:
    name: str
    email: str
    host: str
    port: int = 993
    ssl: bool = True
    username: str = ""
    password: str = field(default="", repr=False)
    auth: str = "password"  # or "microsoft"
    folders: list[str] = field(default_factory=lambda: ["INBOX"])
    poll_seconds: int = 60  # Microsoft accounts use Microsoft.poll_seconds
    enabled: bool = True
    group: str = ""  # empty: by provider
    note: str = ""  # what the mailbox is for

    def _provider(self) -> dict:
        domain = self.email.rpartition("@")[2].lower()
        other = {"name": "Outlook", "brand": "outlook"} if self.auth == "microsoft" else {"name": OTHER, "brand": "other"}
        return next((p for p in PROVIDERS if domain in p["domains"]), other)

    @property
    def shown_group(self) -> str:
        return self.group or self._provider()["name"]

    @property
    def brand(self) -> str:
        return self._provider()["brand"]

    def login(self) -> tuple:
        """Where the credentials go, and as whom. A saved password is valid only for this."""
        return (self.host, self.port, self.ssl, self.username, self.auth)


@dataclass
class Microsoft:
    """The app registered with Microsoft, shared by all Outlook accounts."""
    client_id: str = ""
    tenant: str = "common"
    poll_seconds: int = 20


@dataclass
class Channel:
    """A place that new mail is pushed to; see channels.py."""
    id: str
    type: str
    name: str = ""
    enabled: bool = True
    mode: str = "all"  # "all": push every new mail; "codes": only mail with a one-time code; "ai": only what the AI sends
    preview_chars: int = 600
    mute: list[str] = field(default_factory=list)
    options: dict[str, str] = field(default_factory=dict, repr=False)  # the fields of its type in channels.KINDS

    @property
    def shown_name(self) -> str:
        return self.name or channels.KINDS[self.type]["name"]


@dataclass
class General:
    initial_sync: int = 50
    retention_days: int = 90
    max_message_mb: int = 10
    proxy: str = ""


@dataclass
class Settings:
    accounts: list[Account] = field(default_factory=list)
    channels: list[Channel] = field(default_factory=list)
    general: General = field(default_factory=General)
    microsoft: Microsoft = field(default_factory=Microsoft)
    password_hash: str = field(default="", repr=False)
    session_secret: str = field(default_factory=lambda: secrets.token_hex(32), repr=False)
    mcp_token: str = field(default_factory=lambda: secrets.token_hex(32), repr=False)
    totp_secret: str = field(default="", repr=False)  # empty: two-step login is off
    totp_used: int = 0  # time step of the last code that was accepted
    recovery: list[str] = field(default_factory=list, repr=False)  # hashes of the unused recovery codes
    passkeys: list[dict] = field(default_factory=list)  # see passkeys.py; the private keys never leave the devices

    images_always: bool = False  # load the pictures of every mail; otherwise only of these senders (addresses)
    image_senders: list[str] = field(default_factory=list)

    def images_for(self, sender: str) -> str:
        """Why the pictures of a mail from this address load at once: "all", "sender" or "" (they do not)."""
        return "all" if self.images_always else "sender" if sender in self.image_senders else ""

    def account(self, name: str) -> Account | None:
        return next((a for a in self.accounts if a.name == name), None)

    def channel(self, id: str) -> Channel | None:
        return next((c for c in self.channels if c.id == id), None)

    # --- web password ---

    def set_password(self, password: str):
        if len(password) < MIN_PASSWORD:
            raise SettingsError(f"密码至少 {MIN_PASSWORD} 位")
        salt = secrets.token_bytes(16)
        self.password_hash = f"{salt.hex()}:{_scrypt(password, salt).hex()}"
        self.session_secret = secrets.token_hex(32)  # signs out every browser

    def check_password(self, password: str) -> bool:
        if not self.password_hash:
            return False
        salt, expected = (bytes.fromhex(p) for p in self.password_hash.split(":"))
        return hmac.compare_digest(_scrypt(password, salt), expected)

    # --- two-step login ---

    def start_totp(self, secret: str, step: int) -> list[str]:
        """Returns the recovery codes, which are not kept in readable form."""
        codes = totp.new_recovery_codes()
        self.totp_secret, self.totp_used, self.recovery = secret, step, [totp.hashed(c) for c in codes]
        self.session_secret = secrets.token_hex(32)  # signs out every browser
        return codes

    def stop_totp(self):
        self.totp_secret, self.totp_used, self.recovery = "", 0, []

    def use_second_factor(self, given: str) -> bool:
        """Each code works once, so this must run inside update()."""
        if step := totp.matching_step(self.totp_secret, given, self.totp_used):
            self.totp_used = step
            return True
        if (hashed := totp.hashed(given)) in self.recovery:
            self.recovery.remove(hashed)
            return True
        return False


def _upgrade(raw: dict):
    if "microsoft" not in raw:
        _shared_microsoft(raw)
    if "channels" not in raw:  # older versions knew only Telegram
        old = raw.pop("telegram")
        options = {k: old.pop(k, "") for k in ("bot_token", "chat_id")}
        raw["channels"] = [{"id": "telegram", "type": "telegram", "options": options} | old] if any(options.values()) else []


def _shared_microsoft(raw: dict):
    """Older versions kept the Microsoft app with every account."""
    old = [{k: a.pop(k) for k in ("client_id", "tenant") if k in a} | {"poll_seconds": a["poll_seconds"]}
           for a in raw["accounts"] if a["auth"] == "microsoft"]
    app = next((o for o in old if o.get("client_id")), {})
    # 60 was the default, not a choice.
    polls = [o["poll_seconds"] for o in old if o["poll_seconds"] != 60]
    raw["microsoft"] = app | {"poll_seconds": min(polls, default=Microsoft.poll_seconds)}
    for a in raw["accounts"]:
        a.pop("client_id", None)
        a.pop("tenant", None)


_scrypt_lock = threading.Lock()


def _scrypt(password: str, salt: bytes) -> bytes:
    with _scrypt_lock:  # one at a time: a flood of guesses must not exhaust memory
        return hashlib.scrypt(password.encode("utf-8", "replace"), salt=salt, n=2**14, r=8, p=1)


class SettingsFile:
    def __init__(self, data_dir: Path):
        self.data_dir, self.path = data_dir, data_dir / "settings.json"
        self._lock = threading.RLock()
        self._stamp: tuple | None = None
        self._current: Settings
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            with self.update():
                pass  # creates the file with fresh secrets

    @property
    def current(self) -> Settings:
        """Treat as read-only; change settings through update()."""
        with self._lock:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_ino, st.st_size)
            if stamp != self._stamp:
                self._current, self._stamp = self._read(), stamp
            return self._current

    def _read(self) -> Settings:
        raw = json.loads(self.path.read_text("utf-8"))
        _upgrade(raw)
        return Settings(**raw | {
            "accounts": [Account(**a) for a in raw["accounts"]],
            "channels": [Channel(**c) for c in raw["channels"]], "general": General(**raw["general"]),
            "microsoft": Microsoft(**raw["microsoft"]),
        })

    @contextmanager
    def update(self):
        """Yields a private copy and saves it, unless the block raises."""
        lock_fd = os.open(self.data_dir / "settings.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            with self._lock:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                settings = self._read() if self.path.exists() else Settings()
                yield settings
                tmp = self.path.with_suffix(".tmp")
                with os.fdopen(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
                    json.dump(asdict(settings), f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                tmp.replace(self.path)
        finally:
            os.close(lock_fd)


# --- input from the page -------------------------------------------------


def _str(data: dict, key: str, label: str, limit=255, required=False) -> str:
    value = data.get(key, "")
    if not isinstance(value, str):
        raise SettingsError(f"{label}格式不对")
    value = value.strip()
    if required and not value:
        raise SettingsError(f"请填写{label}")
    if len(value) > limit or re.search(r"[\x00-\x1f\x7f]", value):
        raise SettingsError(f"{label}太长或含有无效字符")
    return value


def _int(data: dict, key: str, label: str, low: int, high: int) -> int:
    value = data.get(key)
    if type(value) is not int or not low <= value <= high:
        raise SettingsError(f"{label}应是 {low} 到 {high} 之间的整数")
    return value


def _strs(data: dict, key: str, label: str, limit=200) -> list[str]:
    value = data.get(key, [])
    if not isinstance(value, list) or len(value) > limit:
        raise SettingsError(f"{label}格式不对")
    items = [_str({"v": v}, "v", label) for v in value]
    return list(dict.fromkeys(i for i in items if i))


def parse_account(data: dict, old: Account | None) -> Account:
    email = _str(data, "email", "邮箱地址", required=True)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise SettingsError("邮箱地址格式不对")
    auth = data.get("auth")
    if auth not in ("password", "microsoft"):
        raise SettingsError("登录方式不对")
    acc = Account(
        # The name is stored with every mail, so it stays fixed once created.
        name=old.name if old else _str(data, "name", "名称", limit=64) or email,
        email=email,
        host=_str(data, "host", "IMAP 服务器", required=auth == "password"),
        port=_int(data, "port", "端口", 1, 65535),
        ssl=data.get("ssl") is not False,
        username=_str(data, "username", "用户名") or email,
        auth=auth,
        folders=_strs(data, "folders", "文件夹") or ["INBOX"],
        poll_seconds=_int(data, "poll_seconds", "检查间隔", 15, 86400),
        enabled=data.get("enabled") is not False,
        group=_str(data, "group", "分组", limit=30),
        note=_str(data, "note", "备注", limit=100),
    )
    if auth == "microsoft":
        # The access token may only ever go to Microsoft.
        acc.host, acc.port, acc.ssl = MICROSOFT_HOST, 993, True
        return acc
    # Gmail shows app passwords in groups of four; the spaces are not part of them.
    acc.password = _str(data, "password", "密码")
    if acc.host == "imap.gmail.com":
        acc.password = acc.password.replace(" ", "")
    if not acc.password:
        if not old or not old.password:
            raise SettingsError("请填写密码或授权码")
        # Otherwise a hijacked session could send the saved password to its own server.
        if acc.login() != old.login():
            raise SettingsError("修改了服务器或用户名，请重新输入密码")
        acc.password = old.password
    return acc


def parse_microsoft(data: dict) -> Microsoft:
    app = Microsoft(
        client_id=_str(data, "client_id", "应用程序 ID", required=True),
        tenant=_str(data, "tenant", "租户") or "common",
        poll_seconds=_int(data, "poll_seconds", "检查间隔", 15, 86400),
    )
    if not re.fullmatch(r"[\w.-]+", app.tenant):
        raise SettingsError("租户格式不对")
    return app


def parse_channel(data: dict, old: Channel | None) -> Channel:
    kind = old.type if old else data.get("type")
    if kind not in channels.KINDS:
        raise SettingsError("推送渠道不对")
    if data.get("mode") not in ("all", "codes", "ai"):
        raise SettingsError("推送方式不对")
    given, clear = data.get("options"), data.get("clear", [])
    if not isinstance(given, dict) or not isinstance(clear, list):
        raise SettingsError("请求格式不对")
    given = {f["key"]: _str(given, f["key"], f["label"], limit=1000) for f in channels.KINDS[kind]["fields"]}
    kept = {k: v for k, v in old.options.items() if k not in clear} if old else None
    try:
        options = channels.check_options(kind, given, kept)
    except ValueError as e:
        raise SettingsError(str(e)) from None
    return Channel(
        id=old.id if old else secrets.token_hex(4), type=kind, name=_str(data, "name", "名称", limit=40),
        enabled=data.get("enabled") is True, mode=data["mode"],
        preview_chars=_int(data, "preview_chars", "正文预览长度", 0, 3000), mute=_strs(data, "mute", "屏蔽词"), options=options,
    )


def parse_general(data: dict) -> General:
    proxy = _str(data, "proxy", "代理地址")
    try:
        url = urlsplit(proxy)
        valid = not proxy or (url.scheme in ("http", "https") and url.hostname and url.port != 0)
    except ValueError:
        valid = False
    if not valid:
        raise SettingsError("代理地址格式不对，应类似 http://127.0.0.1:7890")
    return General(
        initial_sync=_int(data, "initial_sync", "首次导入数量", 0, 1000),
        retention_days=_int(data, "retention_days", "保留天数", 0, 36500),
        max_message_mb=_int(data, "max_message_mb", "单封邮件上限", 1, 100),
        proxy=proxy,
    )


def parse_images(data: dict, settings: Settings):
    """Changes the choice for one sender ("sender" and "show") or for all mail ("always")."""
    if "sender" not in data:
        if type(data.get("always")) is not bool:
            raise SettingsError("请求格式不对")
        settings.images_always = data["always"]
        return
    sender = _str(data, "sender", "发件人", limit=320, required=True).lower()
    others = [s for s in settings.image_senders if s != sender]
    if data.get("show") is True:
        if not re.fullmatch(r"[^\s<>]+@[^\s<>]+", sender):
            raise SettingsError("发件人地址格式不对")
        if len(others) >= 1000:
            raise SettingsError("发件人太多，请先在 设置 → 显示 里移除一些")
        others.append(sender)
    settings.image_senders = others


def redacted(settings: Settings, signed_in) -> dict[str, Any]:
    """What the page may see: every secret is replaced by whether it is set."""
    accounts = []
    for a in settings.accounts:
        item = asdict(a)
        item["has_password"] = bool(item.pop("password"))
        item["shown_group"], item["brand"] = a.shown_group, a.brand
        item["signed_in"] = signed_in(a) if a.auth == "microsoft" else None
        accounts.append(item)
    shown = []
    for c in settings.channels:
        hidden = {f["key"] for f in channels.KINDS[c.type]["fields"] if f["secret"]}
        shown.append(asdict(c) | {"shown_name": c.shown_name, "options": {k: v for k, v in c.options.items() if k not in hidden},
                                  "saved": [k for k in hidden if c.options.get(k)]})
    kinds = {k: {f: v[f] for f in ("name", "about", "fields")} for k, v in channels.KINDS.items()}
    return {"accounts": accounts, "channels": shown, "kinds": kinds, "general": asdict(settings.general),
            "microsoft": asdict(settings.microsoft),
            "providers": PROVIDERS, "images_always": settings.images_always, "image_senders": sorted(settings.image_senders), "min_password": MIN_PASSWORD,
            "totp": bool(settings.totp_secret), "recovery_left": len(settings.recovery),
            "passkeys": [{k: p[k] for k in ("id", "name", "host", "created_at", "used_at")} for p in settings.passkeys]}
