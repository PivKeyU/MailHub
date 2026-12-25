"""Runs the workers that the settings call for, and applies changes without a restart."""

import logging
import threading

from . import oauth
from .graph import GraphWorker
from .imap import FolderWorker, Worker
from .push import Notifier
from .settings import Account, SettingsFile
from .store import Store

log = logging.getLogger("mailhub")


class Runtime:
    def __init__(self, settings: SettingsFile, store: Store):
        self.settings, self.store = settings, store
        self.workers: dict[tuple[str, str], Worker] = {}
        self.logins: dict[str, dict] = {}  # account name -> state of a Microsoft sign-in
        self.notifier = Notifier(settings, store)
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def start(self):
        self.notifier.start()
        threading.Thread(target=self._housekeeping, name="housekeeping", daemon=True).start()
        self.apply()

    def shutdown(self):
        self._stop.set()
        self.notifier.stop.set()
        self.notifier.wake.set()
        with self._lock:
            self._halt(list(self.workers))

    def _halt(self, keys):
        workers = [self.workers.pop(k) for k in keys]
        for w in workers:
            w.stop.set()
        for w in workers:
            w.join(timeout=5)  # a worker stuck on the network drops its result once stopped

    def apply(self, restart: str | None = None, between=None):
        """Bring the workers in line with the settings.

        restart: account whose workers restart even if unchanged (e.g. to skip a retry delay).
        between: called after old workers stopped and before new ones start.
        """
        with self._lock:
            want = {(a.name, f): a for a in self.settings.current.accounts if a.enabled for f in a.folders}
            self._halt([k for k, w in self.workers.items() if want.get(k) != w.account or k[0] == restart])
            if restart:
                self.store.clear_health(restart)  # show "connecting", not the old error
            if between:
                between()
            if not self._stop.is_set():
                for key, account in want.items():
                    if key not in self.workers:
                        kind = GraphWorker if account.auth == "microsoft" else FolderWorker
                        self.workers[key] = kind(account, key[1], self.settings, self.store)
                        self.workers[key].start()
        self.notifier.wake.set()

    def _housekeeping(self):
        while not self._stop.is_set():
            try:
                if n := self.store.purge(self.settings.current.general.retention_days):
                    log.info("清理了 %d 封过期邮件（仅本地副本）", n)
            except Exception:
                log.exception("清理失败")
            self._stop.wait(3600)

    # --- Microsoft sign-in ---

    def begin_login(self, account: Account) -> dict:
        app, proxy = self.settings.current.microsoft, self.settings.current.general.proxy
        if not app.client_id:
            raise oauth.OAuthError("请先在 设置 → Outlook 里填写应用程序 ID")
        start = oauth.begin(app, proxy)
        state = {"state": "waiting", "url": start["verification_uri"], "code": start["user_code"]}
        self.logins[account.name] = state

        def wanted() -> bool:
            # Superseded by a newer attempt, or the account or the app was changed or removed.
            now = self.settings.current
            return self.logins.get(account.name) is state and now.account(account.name) == account and now.microsoft == app

        def finish():
            try:
                if oauth.finish(account, app, start, self.settings.data_dir, proxy, wanted, self._stop):
                    self.apply(restart=account.name)
                    state["state"] = "done"
            except Exception as e:
                log.warning("%s 微软登录失败: %s", account.name, type(e).__name__)
                state.update(state="error", error=str(e) if isinstance(e, oauth.OAuthError) else "连接微软失败，请重试")

        threading.Thread(target=finish, daemon=True).start()
        return state
