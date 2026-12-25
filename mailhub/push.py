"""Decides what is pushed to which channel, and delivers it."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import channels
from .parse import Parsed, preview
from .settings import Channel, SettingsFile

log = logging.getLogger("mailhub.push")

GIVE_UP = 3 * 86400  # some services do not tell a bad message from bad settings; it must not block the rest for ever


def alert(title: str, text: str = "") -> dict:
    return {"kind": "alert", "title": title, "text": text}


def mail_note(mail: Parsed, account: str, channel: Channel, code: str | None = None) -> dict | None:
    """The push for a mail, or None when this channel should not get it. code: the one-time code in it."""
    if not channel.enabled or channel.mode == "ai" or (channel.mode == "codes" and not code):
        return None
    haystack = f"{mail.sender}\n{mail.subject}".lower()
    if any(m.lower() in haystack for m in channel.mute if m):
        return None
    return {"kind": "mail", "subject": mail.subject[:300], "sender": mail.sender[:200], "account": account,
            "files": [a["name"] for a in mail.attachments or []][:20], "code": code,
            "text": preview(mail.body, min(channel.preview_chars, 3000)) if channel.mode == "all" and channel.preview_chars > 0 else ""}


def mail_notes(mail: Parsed, account: str, settings: SettingsFile, code: str | None) -> list[tuple[str, dict]]:
    return [(c.id, note) for c in settings.current.channels if (note := mail_note(mail, account, c, code))]


class Notifier(threading.Thread):
    """Empties the queue of every channel in order. A message leaves it only once delivered or refused for good.
    Channels do not wait for each other: one that is out of reach must not hold up the rest."""

    def __init__(self, settings: SettingsFile, store):
        super().__init__(name="push", daemon=True)
        self.settings, self.store = settings, store
        self.stop, self.wake = threading.Event(), threading.Event()
        self.failures: dict[str, int] = {}
        self.errors: dict[str, str] = {}  # channel -> why the last try failed, for the page
        self.due: dict[str, float] = {}  # channel -> when to try again
        self.busy: set[str] = set()

    def run(self):
        with ThreadPoolExecutor(8, "push") as pool:
            while not self.stop.is_set():
                try:
                    waiting = self.store.waiting()
                    for c in self.settings.current.channels:
                        if c.enabled and c.id in waiting and c.id not in self.busy and self.due.get(c.id, 0) <= time.monotonic():
                            self.busy.add(c.id)
                            pool.submit(self._work, c)
                except Exception:
                    log.exception("推送出错")
                if self.wake.wait(1):  # settings changed: try again at once
                    self.wake.clear()
                    self.due.clear()
                    self.failures.clear()

    def _work(self, channel: Channel):
        try:
            self.due[channel.id] = time.monotonic() + self.deliver(channel)
        except Exception:
            log.exception("推送出错")
            self.due[channel.id] = time.monotonic() + 60
        finally:
            self.busy.discard(channel.id)

    def forget(self, channel: str):
        for state in (self.failures, self.errors, self.due):
            state.pop(channel, None)

    def deliver(self, channel: Channel) -> float:
        """Try the oldest message; returns how long to wait before the next one."""
        item = self.store.next_push(channel.id)
        if item is None:
            return 0
        gap, wait = channels.GAP.get(channel.type, 1), None
        try:
            channels.send(channel.type, channel.options, item["note"], self.settings.current.general.proxy)
        except channels.PushError as e:
            why, wait = str(e), e.wait
            if e.final:
                log.error("%s 拒绝了一条消息，已丢弃: %s", channel.shown_name, why)
                self.store.drop_push(item["id"])
                self.errors[channel.id] = "有一条消息被拒绝：" + why
                return gap
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:  # its text may contain the address with the key
            why = "连接失败，请检查网络或地址"
            log.debug("%s", type(e).__name__)
        else:
            self.store.drop_push(item["id"])
            self.failures.pop(channel.id, None)
            self.errors.pop(channel.id, None)
            return gap
        # Wrong settings or an outage: keep the message and retry.
        n = self.failures[channel.id] = self.failures.get(channel.id, 0) + 1
        if item["created_at"] < time.time() - GIVE_UP:
            log.error("%s 有一条消息三天都没有送达，已丢弃", channel.shown_name)
            self.store.drop_push(item["id"])
        delay = wait or min(300, 5 * 2 ** min(n, 6))
        self.errors[channel.id] = why
        log.warning("%s 推送失败: %s，%ds 后重试", channel.shown_name, why, delay)
        return delay
