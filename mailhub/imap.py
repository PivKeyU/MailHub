"""One thread per watched folder, and the read-only IMAP connection it uses."""

import logging
import re
import socket
import ssl
import threading
import time

import httpx
from imapclient import IMAPClient
from imapclient.exceptions import LoginError

from . import __version__, oauth
from .codes import find_code
from .parse import parse
from .push import alert, mail_notes
from .settings import Account, SettingsFile
from .store import Store

log = logging.getLogger("mailhub.imap")

IDLE_REFRESH = 120  # re-check even while idling: some servers advertise IDLE but never push



class Stopped(Exception):
    pass


def describe(e: Exception) -> str:
    """An error as shown on the page and in alerts."""
    # imaplib wraps server replies as the text of a bytes literal: b'...'
    text = re.sub(r"^b'(.*)'$", r"\1", str(e))
    if isinstance(e, LoginError):
        return f"邮箱拒绝登录，请检查用户名和密码（授权码）。服务器说: {text}"[:300]
    if isinstance(e, oauth.OAuthError):
        return text[:300]
    if isinstance(e, socket.gaierror):
        return "找不到这个服务器，请检查服务器地址"
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"服务器证书无效: {e.verify_message}"
    if isinstance(e, TimeoutError):
        return "连接超时"
    if isinstance(e, httpx.HTTPError):
        return f"网络连接失败 ({type(e).__name__})"
    return f"{type(e).__name__}: {text}"[:300]


def connect(account: Account, settings: SettingsFile, timeout: float = 60) -> IMAPClient:
    client = IMAPClient(
        account.host, port=account.port, ssl=account.ssl, timeout=timeout,
        ssl_context=ssl.create_default_context() if account.ssl else None,
    )
    try:
        client.normalise_times = False  # keep timezone-aware INTERNALDATE
        client.login(account.username, account.password)
        if client.has_capability("ID"):
            # NetEase (163/126) refuses SELECT as "Unsafe Login" without this.
            client.id_({"name": "mailhub", "version": __version__, "vendor": "mailhub"})
        return client
    except BaseException:
        client.shutdown()
        raise


def folders(account: Account, settings: SettingsFile) -> list[str]:
    """Log in and list the selectable folders; also serves as the test of an account."""
    client = connect(account, settings, timeout=20)
    try:
        return [name for flags, _, name in client.list_folders() if b"\\Noselect" not in flags]
    finally:
        client.shutdown()


class Worker(threading.Thread):
    """Keeps one folder in sync until stopped; subclasses do the talking in _session()."""

    def __init__(self, account: Account, folder: str, settings: SettingsFile, store: Store):
        super().__init__(name=f"{account.name}/{folder}", daemon=True)
        self.account, self.folder, self.settings, self.store = account, folder, settings, store
        self.stop = threading.Event()
        self.failures = 0
        self.alerted = False
        self.refilled = False

    def run(self):
        while not self.stop.is_set():
            try:
                self._session()
            except Exception as e:
                if self.stop.is_set():
                    return
                self.failures += 1
                error = describe(e)
                log.warning("%s 第 %d 次失败: %s", self.name, self.failures, error)
                self.store.set_health(self.account.name, self.folder, error)
                if self.failures == 3:
                    self.alerted = True
                    self._alert(f"⚠️ {self.name} 连续收信失败，仍在重试", error)
                # Repeated bad logins can lock an account, so wait much longer for those.
                base, cap = (120, 3600) if isinstance(e, (LoginError, oauth.OAuthError)) else (5, 600)
                self.stop.wait(min(cap, base * 2 ** min(self.failures - 1, 10)))

    def _healthy(self):
        self.store.set_health(self.account.name, self.folder, None)
        if self.alerted:
            self._alert(f"✅ {self.name} 已恢复收信")
        self.failures, self.alerted = 0, False

    def _alert(self, title: str, text: str = ""):
        self.store.enqueue([(c.id, alert(title, text)) for c in self.settings.current.channels if c.enabled])

    def _add(self, raw: bytes, received: int, truncated: bool, new: bool, position=None):
        mail = parse(raw)
        code = find_code(mail.subject, mail.body) if new else None
        pushes = mail_notes(mail, self.account.name, self.settings, code) if new else []
        if self.store.add(self.account.name, self.folder, mail, received, truncated, new, pushes, position) and new:
            log.info("%s 新邮件", self.name)

    def refill(self, source):
        """Mail stored by a version that kept only the text: fetch it once more for its HTML.
        Tried once per start, so that a failure does not keep new mail from coming in."""
        if self.refilled:
            return
        self.refilled = True
        times = self.store.without_html(self.account.name, self.folder)
        if not times:
            return
        for raw in self._originals(source, times):
            if self.stop.is_set():
                raise Stopped
            if raw:
                self.store.refill(self.account.name, parse(raw))
        self.store.end_refill(self.account.name, self.folder)
        log.info("%s 已补全旧邮件的原格式", self.name)

    def _originals(self, source, times: set[int]):
        """The raw mails received at one of these times."""
        raise NotImplementedError

    def _session(self):
        raise NotImplementedError


class FolderWorker(Worker):
    def _session(self):
        client = connect(self.account, self.settings)
        try:
            # readonly: never marks mail as read or changes the mailbox.
            uidvalidity = client.select_folder(self.folder, readonly=True)[b"UIDVALIDITY"]
            self.sync(client, uidvalidity)
            idle = client.has_capability("IDLE")
            log.info("%s 已连接 (%s)", self.name, "IDLE 实时" if idle else f"每 {self.account.poll_seconds}s 轮询")
            self._healthy()
            self.refill(client)
            while not self.stop.is_set():
                self._healthy()
                if idle:
                    self._idle(client)
                else:
                    self.stop.wait(self.account.poll_seconds)
                if self.stop.is_set():
                    break
                client.noop()
                self.sync(client, uidvalidity)
        finally:
            client.shutdown()

    def _idle(self, client: IMAPClient):
        client.idle()
        deadline = time.monotonic() + IDLE_REFRESH
        while not self.stop.is_set() and time.monotonic() < deadline:
            began = time.monotonic()
            replies = client.idle_check(timeout=1)
            if not replies and time.monotonic() - began < 0.5:
                # IMAPClient hides EOF here: a closed connection looks like an instant empty reply.
                raise ConnectionError("服务器关闭了连接")
            if any(len(r) > 1 and r[1] == b"EXISTS" for r in replies):
                break
        client.idle_done()

    def sync(self, client: IMAPClient, uidvalidity: int):
        state = self.store.folder_state(self.account.name, self.folder)
        if state and state["uidvalidity"] == uidvalidity:
            last = state["last_uid"]
            # "n:*" always matches the newest mail, even when its UID is below n.
            for uid in sorted(u for u in client.search(["UID", f"{last + 1}:*"]) if u > last):
                self._ingest(client, uid, lambda _: True, position=(uidvalidity, uid))
            return

        # First sync, or the server renumbered the folder. Import recent mail; only what is
        # newer than anything seen before counts as new. The position is saved last, so an
        # interrupted import starts over instead of treating old mail as new.
        cutoff = state["last_received"] if state else None
        uids = sorted(client.search("ALL"))
        seen = [
            self._ingest(client, uid, lambda t: cutoff is not None and t > cutoff)
            for uid in uids[max(0, len(uids) - self.settings.current.general.initial_sync):]
        ]
        if self.stop.is_set():
            raise Stopped
        # An empty import still needs a cutoff, or a later renumbering would push old mail.
        received = max((t for t in seen if t), default=cutoff or int(time.time()))
        self.store.save_folder(self.account.name, self.folder, uidvalidity, uids[-1] if uids else 0, received)

    def _ingest(self, client: IMAPClient, uid: int, is_new, position=None) -> int | None:
        """Fetch and store one mail; returns its receive time."""
        fetched = self._fetch(client, uid)
        if fetched is None:
            return None
        raw, received, truncated = fetched
        if self.stop.is_set():
            raise Stopped  # the account may have been changed or deleted meanwhile
        self._add(raw, received, truncated, is_new(received), position)
        return received

    def _originals(self, client: IMAPClient, times: set[int]):
        uids = sorted(client.search("ALL"))[-5000:]
        for i in range(0, len(uids), 500):
            for uid, meta in client.fetch(uids[i:i + 500], ["INTERNALDATE"]).items():
                if int(meta[b"INTERNALDATE"].timestamp()) in times and (fetched := self._fetch(client, uid)):
                    yield fetched[0]

    def _fetch(self, client: IMAPClient, uid: int) -> tuple[bytes, int, bool] | None:
        """The raw mail, its receive time and whether it was cut at the limit; None if it is gone."""
        limit = self.settings.current.general.max_message_mb * 1024 * 1024
        meta = client.fetch([uid], ["RFC822.SIZE", "INTERNALDATE"]).get(uid)
        if not meta:
            return None  # deleted since the search
        truncated = meta[b"RFC822.SIZE"] > limit
        data = client.fetch([uid], [f"BODY.PEEK[]<0.{limit}>" if truncated else "BODY.PEEK[]"]).get(uid, {})
        raw = next((v for k, v in data.items() if k.startswith(b"BODY[")), None)
        if raw is None:
            return None
        return raw, int(meta[b"INTERNALDATE"].timestamp()), truncated
