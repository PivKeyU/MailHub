"""Outlook.com mailboxes, read through Microsoft Graph.

IMAP is not an option there: for many personal accounts Microsoft accepts the sign-in and then refuses
every IMAP connection ("User is authenticated but not connected").
"""

import logging
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from . import oauth
from .imap import Stopped, Worker
from .settings import Account, SettingsFile

log = logging.getLogger("mailhub.graph")

API = "https://graph.microsoft.com/v1.0"
GRAPH = -1
OVERLAP = 120  # seconds looked at again, as mail does not always appear in the order of its receive times


class GraphError(Exception):
    pass


class Graph:
    def __init__(self, account: Account, settings: SettingsFile):
        self.account, self.settings = account, settings
        self.http = httpx.Client(timeout=30, proxy=settings.current.general.proxy or None,
                                 headers={"Prefer": 'IdType="ImmutableId"'})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def _request(self, url: str, params=None):
        if not url.startswith(API + "/"):  # also for links in replies: the token must not go anywhere else
            raise GraphError("微软返回了无效的地址")
        now = self.settings.current
        token = oauth.access_token(self.account, now.microsoft, self.settings.data_dir, now.general.proxy)
        return self.http.stream("GET", url, params=params, headers={"Authorization": f"Bearer {token}"})

    @staticmethod
    def _check(reply: httpx.Response):
        if reply.status_code != 200:
            reply.read()
            try:
                error = reply.json()["error"]
                why = f"{error['code']}: {error['message']}"
            except (ValueError, KeyError, TypeError):
                why = ""
            raise GraphError(f"微软拒绝读取邮箱 ({reply.status_code}) {why}".strip()[:300])

    def items(self, path: str, **params):
        """All items of a list, following its pages."""
        url, params = f"{API}/{path}", {f"${k}": v for k, v in params.items()}
        while url:
            with self._request(url, params) as reply:
                self._check(reply)
                reply.read()
                page = reply.json()
            yield from page["value"]
            url, params = page.get("@odata.nextLink"), None  # the link has the parameters in it

    def mime(self, id: str, limit: int) -> tuple[bytes, bool] | None:
        """The raw mail and whether it was cut at the limit; None if it is gone."""
        with self._request(f"{API}/me/messages/{quote(id, safe='')}/$value") as reply:
            if reply.status_code == 404:
                return None
            self._check(reply)
            raw = bytearray()
            for chunk in reply.iter_bytes():
                raw += chunk
                if len(raw) > limit:
                    return bytes(raw[:limit]), True
            return bytes(raw), False

    def folders(self) -> dict[str, str]:
        """Folder names, subfolders as "parent/child", and their ids. The inbox is INBOX, as in IMAP."""
        found = {"INBOX": "inbox"}
        fields = "id,displayName,childFolderCount"
        with self._request(f"{API}/me/mailFolders/inbox", {"$select": "id"}) as reply:
            self._check(reply)
            reply.read()
            inbox = reply.json()["id"]

        def walk(path, prefix, depth):
            for f in list(self.items(path, select=fields, top=100)):
                name = "INBOX" if f["id"] == inbox else prefix + f["displayName"]
                found.setdefault(name, f["id"])
                if f["childFolderCount"] and depth < 5:
                    walk(f"me/mailFolders/{quote(f['id'], safe='')}/childFolders", name + "/", depth + 1)
        walk("me/mailFolders", "", 0)
        return found


def folders(account: Account, settings: SettingsFile) -> list[str]:
    """Also serves as the test of an account."""
    with Graph(account, settings) as graph:
        return list(graph.folders())


def _seconds(item: dict) -> int:
    return int(datetime.fromisoformat(item["receivedDateTime"]).timestamp())


class GraphWorker(Worker):
    """The store keeps a position made for IMAP. Here its `last_uid` is always GRAPH, and `uidvalidity`
    holds the receive time up to which mail belongs to the first import and is not new."""
    def _session(self):
        with Graph(self.account, self.settings) as graph:
            id = "inbox" if self.folder.upper() == "INBOX" else graph.folders().get(self.folder)
            if id is None:
                raise GraphError(f"邮箱里没有文件夹 {self.folder}")
            self.path = f"me/mailFolders/{quote(id, safe='')}/messages"
            self.done: set[str] = set()  # ids handled within the overlap
            self.sync(graph)
            log.info("%s 已连接 (Graph，每 %ds 检查)", self.name, self.settings.current.microsoft.poll_seconds)
            self._healthy()
            self.refill(graph)
            while not self.stop.is_set():
                self._healthy()
                if not self.stop.wait(self.settings.current.microsoft.poll_seconds):
                    self.sync(graph)

    def sync(self, graph: Graph):
        state = self.store.folder_state(self.account.name, self.folder)
        if state is None:
            return self._import(graph)
        # A position left by IMAP: what it has seen is not new.
        self.start = state["uidvalidity"] if state["last_uid"] == GRAPH else state["last_received"]
        since = datetime.fromtimestamp(max(state["last_received"] - OVERLAP, self.start), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        items = list(graph.items(self.path, filter=f"receivedDateTime ge {since}", orderby="receivedDateTime asc",
                                 select="id,receivedDateTime", top=100))
        for item in items:
            if item["id"] not in self.done:
                self._ingest(graph, item, new=True)
        self.done = {i["id"] for i in items}

    def _import(self, graph: Graph):
        """First sync: recent mail that is not new. The position is saved last, so an interrupted import starts over."""
        began, count, recent = int(time.time()), self.settings.current.general.initial_sync, []
        if count:
            for item in graph.items(self.path, orderby="receivedDateTime desc", select="id,receivedDateTime", top=min(count, 100)):
                recent.append(item)
                if len(recent) == count:
                    break
        for item in reversed(recent):
            self._ingest(graph, item, new=False)
        # Mail that arrives during the import is newer than this and found by the next sync.
        newest = max([_seconds(i) for i in recent], default=began)
        self.store.save_folder(self.account.name, self.folder, newest, GRAPH, newest)
        self.done = {i["id"] for i in recent}

    def _originals(self, graph: Graph, times: set[int]):
        since = datetime.fromtimestamp(min(times), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        items = [i for i in graph.items(self.path, filter=f"receivedDateTime ge {since}", orderby="receivedDateTime asc",
                                        select="id,receivedDateTime", top=100) if _seconds(i) in times]
        for item in items:
            fetched = graph.mime(item["id"], self.settings.current.general.max_message_mb * 1024 * 1024)
            yield fetched and fetched[0]

    def _ingest(self, graph: Graph, item: dict, new: bool):
        fetched = graph.mime(item["id"], self.settings.current.general.max_message_mb * 1024 * 1024)
        if self.stop.is_set():
            raise Stopped  # the account may have been changed or deleted meanwhile
        if fetched:
            raw, truncated = fetched
            self._add(raw, _seconds(item), truncated, new, position=(self.start, GRAPH) if new else None)
