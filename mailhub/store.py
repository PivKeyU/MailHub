"""SQLite storage, shared by the IMAP threads, the notifier and the MCP tools."""

import json
import os
import re
import sqlite3
import threading
import time
import zlib
from html import unescape
from pathlib import Path

from .parse import REPLY, Parsed, addresses, base_subject, message_ids, without_css

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL, folder TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    sender TEXT, recipients TEXT, subject TEXT, message_id TEXT, body TEXT,
    attachments TEXT NOT NULL,
    truncated INTEGER NOT NULL,
    received_at INTEGER NOT NULL,   -- server receive time
    stored_at INTEGER NOT NULL,
    is_new INTEGER NOT NULL,        -- 0: history imported by the first sync
    seen INTEGER NOT NULL DEFAULT 1,  -- opened on the page; says nothing about the mailbox itself
    refs TEXT NOT NULL DEFAULT '',  -- Message-IDs this mail answers; empty for mail stored by older versions
    UNIQUE (account, fingerprint)
);
CREATE INDEX IF NOT EXISTS messages_received ON messages (received_at);
-- The mail as HTML, compressed; empty if it has none. Mail stored by older versions has no row until Worker.refill().
CREATE TABLE IF NOT EXISTS message_html (id INTEGER PRIMARY KEY, html BLOB NOT NULL);
CREATE TRIGGER IF NOT EXISTS message_html_gone AFTER DELETE ON messages BEGIN DELETE FROM message_html WHERE id = old.id; END;
CREATE TABLE IF NOT EXISTS folders (
    account TEXT, folder TEXT, uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL, last_received INTEGER NOT NULL,
    PRIMARY KEY (account, folder)
);
CREATE TABLE IF NOT EXISTS health (
    account TEXT, folder TEXT, ok INTEGER NOT NULL, error TEXT, checked_at INTEGER NOT NULL,
    PRIMARY KEY (account, folder)
);
CREATE TABLE IF NOT EXISTS consumers (name TEXT PRIMARY KEY, last_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_clients (
    id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0  -- was approved at least once
);
CREATE TABLE IF NOT EXISTS oauth_grants (  -- apps the user let in; see connect.py
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, client TEXT NOT NULL, host TEXT NOT NULL, resource TEXT NOT NULL,
    refresh_hash TEXT NOT NULL, previous_hash TEXT, rotated_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL, used_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pushes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
    note TEXT NOT NULL,             -- JSON; see channels.py
    created_at INTEGER NOT NULL
);
"""
# Columns that databases of older versions lack.
ADDED = [("messages", "seen INTEGER NOT NULL DEFAULT 1"), ("messages", "refs TEXT NOT NULL DEFAULT ''")]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Mail is stored in clear text, so keep the file private to this user.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        for table, column in ADDED:
            if column.split()[0] not in {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        self._adopt_outbox()
        self._db.execute("CREATE INDEX IF NOT EXISTS messages_unread ON messages (account) WHERE NOT seen")
        self._lock = threading.RLock()

    def _adopt_outbox(self):
        """Older versions queued finished Telegram messages. "telegram" is the channel that _upgrade() in settings.py makes."""
        with self._db:
            if self._db.execute("SELECT 1 FROM sqlite_master WHERE name='outbox'").fetchone():
                for r in self._db.execute("SELECT html, created_at FROM outbox ORDER BY id").fetchall():
                    title, _, text = unescape(re.sub(r"<[^>]*>", "", r["html"])).partition("\n")
                    self._db.execute("INSERT INTO pushes (channel, note, created_at) VALUES ('telegram',?,?)",
                                     (json.dumps({"kind": "alert", "title": title, "text": text}, ensure_ascii=False), r["created_at"]))
                self._db.execute("DROP TABLE outbox")

    def close(self):
        with self._lock:
            self._db.close()

    def _all(self, sql, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args)]

    def _one(self, sql, args=()) -> dict | None:
        rows = self._all(sql, args)
        return rows[0] if rows else None

    def _write(self, sql, args=()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, args).rowcount

    # --- ingestion -------------------------------------------------------

    def folder_state(self, account: str, folder: str) -> dict | None:
        return self._one("SELECT * FROM folders WHERE account=? AND folder=?", (account, folder))

    def save_folder(self, account, folder, uidvalidity, last_uid, last_received):
        self._write(
            "INSERT INTO folders VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET "
            "uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid, "
            "last_received=max(last_received, excluded.last_received)",
            (account, folder, uidvalidity, last_uid, last_received),
        )

    def add(self, account, folder, mail: Parsed, received_at: int, truncated: bool, is_new: bool,
            pushes: list[tuple[str, dict]] = [], position: tuple[int, int] | None = None) -> bool:
        """Store one mail, queue its pushes and advance the folder, all or nothing.

        Returns False for a copy already stored (e.g. from another folder).
        """
        with self._lock, self._db:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO messages (account, folder, fingerprint, sender, recipients, subject,"
                " message_id, body, attachments, truncated, received_at, stored_at, is_new, seen, refs)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (account, folder, mail.fingerprint, mail.sender, mail.recipients, mail.subject,
                 mail.message_id, mail.body, json.dumps(mail.attachments or [], ensure_ascii=False),
                 truncated, received_at, int(time.time()), is_new, not is_new, mail.refs),
            )
            added = cursor.rowcount == 1
            if added:
                self._save_html(cursor.lastrowid, mail.html)
            if added:
                self.enqueue(pushes)
            if position:
                self.save_folder(account, folder, *position, received_at)
            return added

    def _save_html(self, id: int, html: str):
        self._db.execute("INSERT OR REPLACE INTO message_html VALUES (?,?)", (id, zlib.compress(html.encode()) if html else b""))

    def without_html(self, account: str, folder: str) -> set[int]:
        """Receive times of the mails that an older version stored as text only."""
        return {r["received_at"] for r in self._all(
            "SELECT received_at FROM messages WHERE account=? AND folder=? AND id NOT IN (SELECT id FROM message_html)", (account, folder))}

    def refill(self, account: str, mail: Parsed):
        with self._lock, self._db:
            row = self._one("SELECT id FROM messages WHERE account=? AND fingerprint=?", (account, mail.fingerprint))
            if row:
                self._save_html(row["id"], mail.html)
                self._db.execute("UPDATE messages SET body=?, attachments=? WHERE id=?",
                                 (mail.body, json.dumps(mail.attachments or [], ensure_ascii=False), row["id"]))

    def end_refill(self, account: str, folder: str):
        """What is still without HTML is gone from the mailbox."""
        with self._lock, self._db:
            for r in self._all("SELECT id, body FROM messages WHERE account=? AND folder=? AND id NOT IN (SELECT id FROM message_html)",
                               (account, folder)):
                self._save_html(r["id"], "")
                self._db.execute("UPDATE messages SET body=? WHERE id=?", (without_css(r["body"]), r["id"]))

    def set_health(self, account, folder, error: str | None):
        self._write(
            "INSERT OR REPLACE INTO health VALUES (?,?,?,?,?)",
            (account, folder, error is None, error, int(time.time())),
        )

    def clear_health(self, account: str):
        self._write("DELETE FROM health WHERE account=?", (account,))

    def health(self) -> list[dict]:
        return self._all("SELECT * FROM health")

    def forget_position(self, account: str):
        """The account now points at another mailbox (or is gone): start with a fresh import."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM folders WHERE account=?", (account,))
            self._db.execute("DELETE FROM health WHERE account=?", (account,))

    def delete_mail(self, account: str):
        self._write("DELETE FROM messages WHERE account=?", (account,))

    def purge(self, days: int) -> int:
        if days <= 0:
            return 0
        return self._write("DELETE FROM messages WHERE stored_at < ?", (int(time.time()) - days * 86400,))

    # --- pushes waiting to be sent ---------------------------------------

    def enqueue(self, pushes: list[tuple[str, dict]]):
        """pushes: (channel id, note) pairs."""
        # Inside add()'s transaction the lock is re-entrant and the commit happens there.
        with self._lock:
            nested = self._db.in_transaction
            self._db.executemany("INSERT INTO pushes (channel, note, created_at) VALUES (?,?,?)",
                                 [(channel, json.dumps(note, ensure_ascii=False), int(time.time())) for channel, note in pushes])
            if not nested:
                self._db.commit()

    def waiting(self) -> dict[str, int]:
        """How many messages wait for each channel."""
        return {r["channel"]: r["n"] for r in self._all("SELECT channel, count(*) AS n FROM pushes GROUP BY channel")}

    def next_push(self, channel: str) -> dict | None:
        row = self._one("SELECT * FROM pushes WHERE channel=? ORDER BY id LIMIT 1", (channel,))
        return row and row | {"note": json.loads(row["note"])}

    def drop_push(self, id: int):
        self._write("DELETE FROM pushes WHERE id=?", (id,))

    def clear_pushes(self, channel: str):
        self._write("DELETE FROM pushes WHERE channel=?", (channel,))

    # --- apps connected over OAuth ---------------------------------------

    def oauth_client(self, id: str) -> str | None:
        row = self._one("SELECT info FROM oauth_clients WHERE id=?", (id,))
        return row and row["info"]

    def add_oauth_client(self, id: str, info: str):
        """Anyone may register, so records that nobody approved do not stay."""
        with self._lock, self._db:
            self._db.execute("INSERT INTO oauth_clients (id, info, created_at) VALUES (?,?,?)", (id, info, int(time.time())))
            self._db.execute("DELETE FROM oauth_clients WHERE NOT used AND (created_at < ? OR rowid NOT IN "
                             "(SELECT rowid FROM oauth_clients WHERE NOT used ORDER BY rowid DESC LIMIT 200))",
                             (int(time.time()) - 7 * 86400,))

    def add_grant(self, id, client_id, client, host, resource, refresh_hash):
        now = int(time.time())
        with self._lock, self._db:
            self._db.execute("INSERT INTO oauth_grants VALUES (?,?,?,?,?,?,NULL,?,?,?)",
                             (id, client_id, client, host, resource, refresh_hash, now, now, now))
            self._db.execute("UPDATE oauth_clients SET used=1 WHERE id=?", (client_id,))

    def grants(self) -> list[dict]:
        return self._all("SELECT id, client, host, created_at, used_at FROM oauth_grants ORDER BY created_at DESC, rowid DESC")

    def grant(self, id: str) -> dict | None:
        return self._one("SELECT * FROM oauth_grants WHERE id=?", (id,))

    def grant_by_refresh(self, hashed: str) -> dict | None:
        return self._one("SELECT * FROM oauth_grants WHERE ? IN (refresh_hash, previous_hash)", (hashed,))

    def rotate_grant(self, id: str, refresh_hash: str):
        now = int(time.time())
        self._write("UPDATE oauth_grants SET previous_hash=refresh_hash, refresh_hash=?, rotated_at=?, used_at=? WHERE id=?",
                    (refresh_hash, now, now, id))

    def touch_grant(self, id: str):
        now = int(time.time())
        self._write("UPDATE oauth_grants SET used_at=? WHERE id=? AND used_at < ?", (now, id, now - 60))

    def drop_grant(self, id: str):
        self._write("DELETE FROM oauth_grants WHERE id=?", (id,))

    # --- reading ---------------------------------------------------------

    def search(self, query="", account=None, sender=None, since=None, before_id=None, limit=20,
               unread=False, keep: int | None = None, subject=None, recipient=None, attachments: bool | None = None,
               until=None) -> list[dict]:
        """Newest first. account: one name or a list of them. before_id continues after that message.
        unread: only mail not opened yet, plus the one with the id `keep`.
        attachments: only mail with (True) or without (False) any. since is included, until is not."""
        where, args = ["1"], []

        def like(columns, text):
            pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in columns) + ")")
            args.extend([pattern] * len(columns))

        for word in query.split():
            like(["subject", "sender", "body"], word)
        if sender:
            like(["sender"], sender)
        if subject:
            like(["subject"], subject)
        if recipient:
            like(["recipients"], recipient)
        if attachments is not None:
            where.append("attachments != '[]'" if attachments else "attachments = '[]'")
        if account == "":
            account = None
        if account is not None:
            names = [account] if isinstance(account, str) else account
            where.append(f"account IN ({','.join('?' * len(names))})")
            args.extend(names)
        if unread:
            where.append("(NOT seen OR id = ?)")
            args.append(keep)
        if since is not None:
            where.append("received_at >= ?")
            args.append(since)
        if until is not None:
            where.append("received_at < ?")
            args.append(until)
        if before_id is not None:
            where.append("(received_at, id) < (SELECT received_at, id FROM messages WHERE id = ?)")
            args.append(before_id)
        return self._all(
            f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY received_at DESC, id DESC LIMIT ?", (*args, limit)
        )

    def conversation(self, id: int, own: set[str]) -> list[dict] | None:
        """The mails of the same exchange, oldest first, without their text; None if there is no such mail.

        Replies name the mails they answer. Mail stored by older versions lacks that, so such a mail also
        belongs if it is a reply with the same subject between the same people. own: the user's addresses."""
        rows = {r["id"]: r for r in self._all("SELECT id, account, message_id, refs, subject, sender, recipients, received_at FROM messages")}
        if id not in rows:
            return None
        naming: dict[str, list[int]] = {}  # Message-ID -> the mails that have or answer it
        for r in rows.values():
            r["ids"] = message_ids(r["message_id"] or "")[:1] + r["refs"].split()
            for i in r["ids"]:
                naming.setdefault(i, []).append(r["id"])
        found, queue = {id}, [id]
        while queue:
            for i in rows[queue.pop()]["ids"]:
                for other in naming.pop(i, ()):
                    if other not in found:
                        found.add(other)
                        queue.append(other)

        subject = base_subject(rows[id]["subject"])
        people = set().union(*(self._people(rows[i]) for i in found)) - own
        for r in rows.values():
            if (r["id"] not in found and subject and base_subject(r["subject"]) == subject
                    and any(REPLY.match(x["subject"][:1000]) and not x["refs"] for x in (r, rows[id]))
                    and people & self._people(r)):
                found.add(r["id"])
        return sorted((rows[i] for i in found), key=lambda r: (r["received_at"], r["id"]))

    @staticmethod
    def _people(row: dict) -> set[str]:
        return addresses(row["sender"]) | addresses(row["recipients"])

    def unread(self) -> dict[str, int]:
        return {r["account"]: r["n"] for r in self._all("SELECT account, count(*) AS n FROM messages WHERE NOT seen GROUP BY account")}

    def mark(self, id: int, seen: bool):
        self._write("UPDATE messages SET seen=? WHERE id=?", (seen, id))

    def mark_all_seen(self, accounts: list[str] | None, up_to: int):
        """accounts: None for all of them. up_to: newest id the user has been shown."""
        where, args = "", []
        if accounts is not None:
            where, args = f" AND account IN ({','.join('?' * len(accounts))})", accounts
        self._write("UPDATE messages SET seen=1 WHERE NOT seen AND id <= ?" + where, (up_to, *args))

    def newest(self) -> int:
        return self._one("SELECT coalesce(max(id), 0) AS id FROM messages")["id"]

    def get(self, id: int) -> dict | None:
        return self._one("SELECT * FROM messages WHERE id=?", (id,))

    def html(self, id: int) -> str:
        row = self._one("SELECT html FROM message_html WHERE id=?", (id,))
        return zlib.decompress(row["html"]).decode() if row and row["html"] else ""

    def new_for(self, consumer: str, limit: int) -> list[dict]:
        """New mail the consumer has not acknowledged, oldest first."""
        with self._lock:
            row = self._one("SELECT last_id FROM consumers WHERE name=?", (consumer,))
            if row is None:
                # A first-time consumer starts with the last 24 hours, not the whole archive.
                start = self._one(
                    "SELECT coalesce(max(id), 0) AS last_id FROM messages WHERE stored_at < ?",
                    (int(time.time()) - 86400,),
                )
                self._write("INSERT INTO consumers VALUES (?,?)", (consumer, start["last_id"]))
                row = start
            return self._all(
                "SELECT * FROM messages WHERE is_new AND id > ? ORDER BY id LIMIT ?", (row["last_id"], limit)
            )

    def ack(self, consumer: str, up_to_id: int):
        with self._lock:
            # Clamp: an id from the future would silently swallow mail that has not arrived yet.
            top = self._one("SELECT coalesce(max(id), 0) AS m FROM messages")["m"]
            up_to_id = min(up_to_id, top)
            self._write(
                "INSERT INTO consumers VALUES (?,?) ON CONFLICT DO UPDATE SET last_id=max(last_id, excluded.last_id)",
                (consumer, up_to_id),
            )
