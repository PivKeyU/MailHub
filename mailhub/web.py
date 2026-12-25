"""The HTTP side: MCP behind a bearer token, and the web page behind a password."""

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path

import anyio
import httpx
from imapclient.exceptions import IMAPClientError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from . import channels, connect, graph, html, imap, oauth, passkeys, telegram, totp
from .codes import find_code
from .parse import sender_address
from .runtime import Runtime
from .server import account_status, build, summary
from .settings import (
    SettingsError, MAX_CHANNELS, Channel, parse_account, parse_channel, parse_general, parse_images, parse_microsoft, redacted,
)

log = logging.getLogger("mailhub.web")

STATIC = Path(__file__).parent / "static"
COOKIE = "mailhub_session"
SESSION_DAYS = 30
PAGE = 50
WAIT = 25  # seconds a page waits for news before it asks again
MAX_BODY = 65536
WRONG_CODES, WRONG_CODES_SECONDS = 5, 600  # so many wrong two-step codes are allowed in that time
TOTP_SETUP_SECONDS = 900
HEADERS = {
    # No inline code and no outside requests, whatever a mail contains.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src data:; "
                               "connect-src 'self'; frame-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Problem(Exception):
    """An error reply; the page shows the message. `extra` is merged into the JSON."""

    def __init__(self, message: str, status: int = 400, **extra):
        self.body, self.status = {"error": message, **extra}, status


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def _sign(secret: str, expires: str) -> str:
    return hmac.new(secret.encode(), f"web-session:{expires}".encode(), hashlib.sha256).hexdigest()


def new_session(secret: str, now: float | None = None) -> str:
    expires = str(int((now or time.time()) + SESSION_DAYS * 86400))
    return f"{expires}.{_sign(secret, expires)}"


def valid_session(secret: str, cookie: str) -> bool:
    expires, _, signature = cookie.partition(".")
    # Check the signature first, so int() only ever sees a value this server issued.
    return _same(signature, _sign(secret, expires)) and int(expires) > time.time()


def _reply(data, status=200) -> Response:
    return JSONResponse(data, status, headers=HEADERS | {"Cache-Control": "no-store"})


def _set_session(request: Request, response: Response, secret: str):
    https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto"))
    response.set_cookie(COOKIE, new_session(secret), max_age=SESSION_DAYS * 86400,
                        httponly=True, samesite="strict", secure=https)


async def _json(request: Request) -> dict:
    # Requiring JSON makes browsers ask first, so other sites, sibling subdomains included,
    # cannot send these requests with the user's cookie.
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise Problem("需要 application/json", 415)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise Problem("内容太大", 413)
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Problem("请求格式不对")
    return data


class Api:
    """Handlers of the settings page. Each takes the JSON body and returns the JSON reply."""

    def __init__(self, runtime: Runtime, connections: connect.Connections):
        self.rt, self.settings, self.store, self.connections = runtime, runtime.settings, runtime.store, connections
        self.totp_setup = ("", 0.0)  # secret shown on the page but not confirmed yet, and until when it is good
        self.wrong_codes: list[float] = []
        self.code_lock = threading.Lock()
        self.challenges = passkeys.Challenges()

    def overview(self) -> dict:
        s = self.settings.current
        return redacted(s, lambda a: oauth.signed_in(a, s.microsoft, self.settings.data_dir)) | {
            "status": account_status(self.settings, self.store),
            "connections": self.store.grants(),
            "waiting": self.store.waiting(), "push_errors": dict(self.rt.notifier.errors),
        }

    def _account(self, data: dict):
        account = self.settings.current.account(str(data.get("name", "")))
        if account is None:
            raise Problem("这个邮箱已不存在，请刷新页面", 404)
        return account

    def _folders(self, account) -> list[str]:
        try:
            return (graph if account.auth == "microsoft" else imap).folders(account, self.settings)
        except (OSError, IMAPClientError, graph.GraphError, oauth.OAuthError, httpx.HTTPError, ValueError) as e:
            raise Problem("连接失败：" + imap.describe(e), can_force=True) from None

    def _parse(self, data: dict):
        original = data.get("original")
        old = self.settings.current.account(original) if original is not None else None
        if original is not None and old is None:
            raise Problem("这个邮箱已不存在，请刷新页面", 404)
        form = data.get("account")
        if not isinstance(form, dict):
            raise Problem("请求格式不对")
        return parse_account(form, old), old

    def test_account(self, data: dict) -> dict:
        account, old = self._parse(data)
        return {"folders": self._folders(account)}

    def save_account(self, data: dict) -> dict:
        account, old = self._parse(data)
        if old is None and self.settings.current.account(account.name):
            raise Problem("已经有同名的邮箱，请换一个名称")
        if account.auth == "microsoft" and not self.settings.current.microsoft.client_id:
            raise Problem("请先在 设置 → Outlook 里填写应用程序 ID")
        # Microsoft accounts are signed in after saving, so there is nothing to test yet.
        if account.auth == "password" and account.enabled and not data.get("force"):
            found = self._folders(account)
            if missing := [f for f in account.folders if f not in found and f.upper() != "INBOX"]:
                raise Problem("邮箱里没有这些文件夹：" + "、".join(missing), can_force=True)
        with self.settings.update() as s:
            names = [a.name for a in s.accounts]
            if old:
                if old.name not in names:
                    raise Problem("这个邮箱已不存在，请刷新页面", 404)
                s.accounts[names.index(old.name)] = account
            elif account.name in names:
                raise Problem("已经有同名的邮箱，请换一个名称")
            else:
                s.accounts.append(account)
        if old and (old.email, old.username, old.auth) != (account.email, account.username, account.auth):
            oauth.forget(account, self.settings.data_dir)
        moved = old is None or (old.host, old.username) != (account.host, account.username)
        self.rt.apply(restart=account.name,
                      between=(lambda: self.store.forget_position(account.name)) if moved else None)
        return {"name": account.name}

    def delete_account(self, data: dict) -> dict:
        account = self._account(data)
        with self.settings.update() as s:
            s.accounts = [a for a in s.accounts if a.name != account.name]

        def clean():
            self.store.forget_position(account.name)
            if data.get("delete_mail") is True:
                self.store.delete_mail(account.name)
        self.rt.apply(between=clean)
        self.rt.logins.pop(account.name, None)
        oauth.forget(account, self.settings.data_dir)
        return {"ok": True}

    def save_microsoft(self, data: dict) -> dict:
        app = parse_microsoft(data)
        with self.settings.update() as s:
            changed = (s.microsoft.client_id, s.microsoft.tenant) != (app.client_id, app.tenant)
            s.microsoft = app
        for a in self.settings.current.accounts:
            if changed and a.auth == "microsoft":
                self.rt.apply(restart=a.name)
        return {"ok": True}

    def _names(self, account, group) -> list[str] | None:
        """The mailboxes the page is showing; None for everything."""
        if group:
            return [a.name for a in self.settings.current.accounts if a.shown_group == group]
        return [str(account)] if account else None

    def accounts(self) -> dict:
        brands = {a.name: a.brand for a in self.settings.current.accounts}
        return {"accounts": [s | {"brand": brands.get(s["account"], "other")} for s in account_status(self.settings, self.store)],
                "unread": self.store.unread(), "newest": self.store.newest()}

    def mark_read(self, data: dict) -> dict:
        self.store.mark(_id(data.get("id")), data.get("read") is not False)
        return {"ok": True}

    def mark_all_read(self, data: dict) -> dict:
        self.store.mark_all_seen(self._names(data.get("account"), data.get("group")), _id(data.get("up_to")))
        return {"ok": True}

    def login_account(self, data: dict) -> dict:
        account = self._account(data)
        if account.auth != "microsoft":
            raise Problem("这个邮箱不使用微软登录")
        return self.rt.begin_login(account)

    def login_status(self, data: dict) -> dict:
        return self.rt.logins.get(str(data.get("name", ""))) or {"state": "error", "error": "登录已取消，请重新开始"}

    def _channel(self, data: dict) -> tuple[Channel, Channel | None]:
        id, form = data.get("id"), data.get("channel")
        old = self.settings.current.channel(str(id)) if id is not None else None
        if id is not None and old is None:
            raise Problem("这个推送渠道已不存在，请刷新页面", 404)
        if not isinstance(form, dict):
            raise Problem("请求格式不对")
        return parse_channel(form | {"clear": data.get("clear", [])}, old), old

    def telegram_chats(self, data: dict) -> dict:
        old, token = self.settings.current.channel(str(data.get("id"))), data.get("bot_token")
        token = token if isinstance(token, str) and token else old.options.get("bot_token", "") if old else ""
        if not re.fullmatch(r"\d+:[\w-]+", token):
            raise Problem("Bot Token 格式不对，应类似 123456:ABC-DEF" if token else "请先填写 Bot Token")
        try:
            return {"chats": telegram.chats(token, self.settings.current.general.proxy)}
        except telegram.Refused as e:
            raise Problem(str(e)) from None

    def test_channel(self, data: dict) -> dict:
        channel, _ = self._channel(data)
        note = {"kind": "mail", "subject": "mailhub 测试消息", "sender": "mailhub", "account": channel.shown_name, "files": [],
                "text": "收到这条消息，说明推送设置正确", "code": "123456"}
        try:
            channels.send(channel.type, channel.options, note, self.settings.current.general.proxy)
        except (channels.PushError, httpx.InvalidURL) as e:
            raise Problem(str(e) if isinstance(e, channels.PushError) else "地址格式不对") from None
        return {"ok": True}

    def save_channel(self, data: dict) -> dict:
        channel, old = self._channel(data)
        with self.settings.update() as s:
            ids = [c.id for c in s.channels]
            if old:
                if old.id not in ids:
                    raise Problem("这个推送渠道已不存在，请刷新页面", 404)
                s.channels[ids.index(old.id)] = channel
            elif len(ids) >= MAX_CHANNELS:
                raise Problem(f"最多添加 {MAX_CHANNELS} 个推送渠道")
            else:
                s.channels.append(channel)
        if not channel.enabled:
            self.store.clear_pushes(channel.id)  # do not deliver stale mail when it is enabled again
        self.rt.notifier.forget(channel.id)
        self.rt.notifier.wake.set()
        return {"id": channel.id}

    def delete_channel(self, data: dict) -> dict:
        id = str(data.get("id"))
        with self.settings.update() as s:
            s.channels = [c for c in s.channels if c.id != id]
        self.store.clear_pushes(id)
        self.rt.notifier.forget(id)
        return {"ok": True}

    def save_general(self, data: dict) -> dict:
        general = parse_general(data)
        with self.settings.update() as s:
            s.general = general
        self.rt.notifier.wake.set()
        return {"ok": True}

    def save_images(self, data: dict) -> dict:
        with self.settings.update() as s:
            parse_images(data, s)
        return {"always": s.images_always, "senders": sorted(s.image_senders)}

    def mcp_token(self, data: dict) -> dict:
        if data.get("renew") is True:
            with self.settings.update() as s:
                s.mcp_token = secrets.token_hex(32)
        return {"token": self.settings.current.mcp_token}

    def connect_info(self, data: dict) -> dict:
        info = self.connections.request(str(data.get("request", "")))
        if info is None:
            raise Problem("这次连接已过期，请回到应用里重新发起", 404)
        return info

    def connect_decide(self, data: dict) -> dict:
        self.connect_info(data)
        allow = data.get("allow") is True
        return {"url": self.connections.decide(str(data["request"]), allow)}

    def revoke_connection(self, data: dict) -> dict:
        self.store.drop_grant(str(data.get("id", "")))
        return {"ok": True}

    def change_password(self, data: dict) -> dict:
        current, new = data.get("current"), data.get("new")
        if not isinstance(current, str) or not isinstance(new, str) or len(new) > 1024:
            raise Problem("请求格式不对")
        if not self.settings.current.check_password(current):
            raise Problem("当前密码不正确")
        with self.settings.update() as s:
            s.set_password(new)
        return {"ok": True}

    # --- passkeys ---

    def _passkey_host(self, origin: str | None) -> str:
        host = passkeys.host_of(origin)
        if host is None:
            raise Problem("通行密钥只能在 HTTPS 域名或 localhost 上使用，不支持 IP 地址")
        return host

    def passkey_begin(self, data: dict, origin: str | None) -> dict:
        """A passkey signs in on its own, so adding one takes everything that signing in without it takes."""
        self._check_password(data)
        host, current = self._passkey_host(origin), self.settings.current
        if len(current.passkeys) >= passkeys.MAX_KEYS:
            raise Problem(f"最多添加 {passkeys.MAX_KEYS} 个通行密钥")
        if current.totp_secret and not self.second_factor(data.get("code")):
            raise Problem("验证码不正确。每个验证码只能用一次，请等下一个")
        return {"options": passkeys.creation_options(self.challenges.new("create"), host, current.passkeys)}

    def passkey_add(self, data: dict, origin: str | None) -> dict:
        self._passkey_host(origin)
        name = " ".join(str(data.get("name") or "").split())[:40] or "通行密钥"
        key = passkeys.created(self.challenges, data.get("credential"), origin, name)
        with self.settings.update() as s:
            if any(k["id"] == key["id"] for k in s.passkeys):
                raise Problem("这个通行密钥已经添加过了")
            s.passkeys.append(key)
        return self.passkey_list()

    def passkey_delete(self, data: dict) -> dict:
        with self.settings.update() as s:
            s.passkeys = [k for k in s.passkeys if k["id"] != data.get("id")]
        return self.passkey_list()

    def passkey_list(self) -> dict:
        return {"passkeys": redacted(self.settings.current, lambda a: False)["passkeys"]}

    def passkey_options(self, origin: str | None) -> dict:
        """For the login page: null if there is no passkey for this address."""
        host = passkeys.host_of(origin)
        if not any(k["host"] == host for k in self.settings.current.passkeys):
            return {"options": None}
        return {"options": passkeys.request_options(self.challenges.new("login"), host)}

    def passkey_login(self, credential, origin: str | None) -> bool:
        if passkeys.host_of(origin) is None:
            return False
        key = passkeys.signed_in(self.challenges, credential, origin, self.settings.current.passkeys)
        if key is None:
            return False
        with self.settings.update() as s:
            known = any(k["id"] == key["id"] for k in s.passkeys)  # it may have been removed just now
            s.passkeys = [key if k["id"] == key["id"] else k for k in s.passkeys]
        return known

    # --- two-step login ---

    def _check_password(self, data: dict):
        password = data.get("current")
        if not isinstance(password, str) or not self.settings.current.check_password(password):
            raise Problem("密码不正确")

    def second_factor(self, given) -> bool:
        """Six digits can be guessed, so wrong ones are counted. Recovery codes cannot, and work even then."""
        given = "".join(given.split()) if isinstance(given, str) else ""
        with self.code_lock:
            now = time.monotonic()
            self.wrong_codes = [t for t in self.wrong_codes if t > now - WRONG_CODES_SECONDS]
            if len(self.wrong_codes) >= WRONG_CODES and len(given) < 10:
                raise Problem("验证码错误次数太多，请 10 分钟后再试，或使用恢复码", 429, need_code=True)
            try:
                with self.settings.update() as s:
                    if not s.totp_secret or not s.use_second_factor(given):
                        raise LookupError  # leaves the file alone
            except LookupError:
                self.wrong_codes.append(now)
                return False
            self.wrong_codes = []
            return True

    def totp_begin(self, data: dict) -> dict:
        self._check_password(data)
        if self.settings.current.totp_secret:
            raise Problem("两步验证已经开启，请刷新页面")
        secret = totp.new_secret()
        self.totp_setup = secret, time.time() + TOTP_SETUP_SECONDS
        return {"secret": secret, "uri": totp.uri(secret), "picture": totp.picture(totp.uri(secret))}

    def totp_enable(self, data: dict) -> dict:
        secret, until = self.totp_setup
        if not secret or until < time.time():
            raise Problem("这个二维码已过期，请重新开始")
        given = data.get("code")
        step = totp.matching_step(secret, "".join(given.split())) if isinstance(given, str) else None
        if step is None:
            raise Problem("验证码不正确。请确认手机时间准确，再输入 App 里当前显示的 6 位数字")
        with self.settings.update() as s:
            if s.totp_secret:
                raise Problem("两步验证已经开启，请刷新页面")
            codes = s.start_totp(secret, step)
        self.totp_setup = ("", 0.0)
        return {"recovery": codes}

    def totp_disable(self, data: dict) -> dict:
        self._check_password(data)
        if self.settings.current.totp_secret:
            if not self.second_factor(data.get("code")):
                raise Problem("验证码不正确")
            with self.settings.update() as s:
                s.stop_totp()
        return {"ok": True}


def _id(value) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise Problem("请求格式不对")
    return value


def _web(runtime: Runtime, connections: connect.Connections) -> Starlette:
    settings, store, api = runtime.settings, runtime.store, Api(runtime, connections)

    def static(name: str):
        return lambda request: FileResponse(STATIC / name, headers=HEADERS | {"Cache-Control": "no-cache"})

    def signed_in(request: Request) -> bool:
        return valid_session(settings.current.session_secret, request.cookies.get(COOKIE, ""))

    def get(handler):
        def endpoint(request: Request) -> Response:
            if not signed_in(request):
                return _reply({"error": "unauthorized"}, 401)
            return _reply(handler(request))
        return endpoint

    def post(handler, needs_origin=False):
        async def endpoint(request: Request) -> Response:
            if not signed_in(request):
                return _reply({"error": "unauthorized"}, 401)
            data = await _json(request)
            try:
                response = _reply(await run_in_threadpool(handler, data, *([connect.origin(request.scope)] if needs_origin else [])))
            except (SettingsError, oauth.OAuthError, passkeys.PasskeyError) as e:
                raise Problem(str(e)) from None
            except httpx.HTTPError as e:
                raise Problem(f"网络连接失败 ({type(e).__name__})，请检查服务器网络或代理设置") from None
            if handler in (api.change_password, api.totp_enable):
                _set_session(request, response, settings.current.session_secret)  # keep this browser signed in
            return response
        return endpoint

    async def login(request: Request) -> Response:
        data = await _json(request)
        password = data.get("password")
        current = settings.current
        if not current.password_hash:
            raise Problem("还没有设置登录密码。请在服务器上运行 mailhub reset-password", 403)
        if not isinstance(password, str) or not await run_in_threadpool(current.check_password, password):
            log.warning("网页登录失败")
            return _reply({"error": "密码不正确"}, 401)
        if current.totp_secret:
            if not data.get("code"):
                return _reply({"error": "请输入验证码", "need_code": True}, 401)
            if not await run_in_threadpool(api.second_factor, data["code"]):
                log.warning("网页登录的两步验证失败")
                return _reply({"error": "验证码不正确。每个验证码只能用一次，请等下一个", "need_code": True}, 401)
        response = _reply({"ok": True})
        _set_session(request, response, current.session_secret)
        return response

    async def passkey_options(request: Request) -> Response:
        await _json(request)
        return _reply(api.passkey_options(connect.origin(request.scope)))

    async def passkey_login(request: Request) -> Response:
        """The device has checked who is holding it, which makes this two steps already."""
        credential = (await _json(request)).get("credential")
        if not await run_in_threadpool(api.passkey_login, credential, connect.origin(request.scope)):
            log.warning("通行密钥登录失败")
            return _reply({"error": "这个通行密钥不能用于登录，可能已被移除。请用密码登录"}, 401)
        response = _reply({"ok": True})
        _set_session(request, response, settings.current.session_secret)
        return response

    async def logout(request: Request) -> Response:
        await _json(request)
        response = _reply({"ok": True})
        response.delete_cookie(COOKIE, httponly=True, samesite="strict")
        return response

    def state() -> str:
        """Changes whenever the mail list or a mailbox status does."""
        status = [{k: v for k, v in a.items() if k != "last_checked"} for a in account_status(settings, store)]
        return hashlib.sha256(json.dumps([store.newest(), store.unread(), status]).encode()).hexdigest()[:16]

    async def changes(request: Request) -> Response:
        """Answers as soon as the state differs from `seen`, so that the page shows new mail at once."""
        if not signed_in(request):
            return _reply({"error": "unauthorized"}, 401)
        seen, deadline = request.query_params.get("seen", ""), anyio.current_time() + WAIT
        while (now := await run_in_threadpool(state)) == seen and anyio.current_time() < deadline:
            await anyio.sleep(1)
            # Not a 401 when the password changed meanwhile: this browser may hold a new cookie by now.
            if await request.is_disconnected() or not signed_in(request):
                return _reply({"state": ""})
        return _reply({"state": now})

    known: dict[tuple[int, int], str | None] = {}  # looking through all mail for codes should be slow only once

    def with_code(row: dict) -> dict:
        key = row["id"], len(row["body"])
        if key not in known:
            known[key] = find_code(row["subject"], row["body"])
        return summary(row) | {"code": known[key]}

    def messages(request: Request) -> dict:
        q = request.query_params

        def number(key: str) -> int | None:
            value = q.get(key, "")
            if value and not (value.isascii() and value.isdigit() and len(value) < 19):
                raise Problem("请求格式不对")
            return int(value) if value else None
        def search(before, limit):
            return store.search(q.get("q", "")[:200], api._names(q.get("account"), q.get("group")), before_id=before, limit=limit,
                                unread=q.get("unread") == "1", keep=number("keep"), attachments=q.get("view") == "files" or None)
        found, before = [], number("before")
        if q.get("view") == "codes":  # codes are not stored, so look at the mails one batch after another
            while len(found) <= PAGE and (rows := search(before, 200)):
                found += [m for r in rows if (m := with_code(r))["code"]]
                before = rows[-1]["id"]
        else:
            found = [with_code(r) for r in search(before, PAGE + 1)]
        return {"messages": found[:PAGE], "has_more": len(found) > PAGE}

    def stored(request: Request) -> dict:
        id = request.path_params["id"]
        row = store.get(id) if id < 2**63 else None
        if row is None:
            raise Problem("not found", 404)
        return row

    def message_html(request: Request) -> Response:
        """The mail as its sender designed it, for a sandboxed frame. The policy holds even when opened on its own."""
        if not signed_in(request):
            return _reply({"error": "unauthorized"}, 401)
        images = request.query_params.get("images") == "1"
        return Response(html.clean(store.html(stored(request)["id"]), images)[0], media_type="text/html", headers=HEADERS | {
            "Content-Security-Policy": html.policy(images), "Cache-Control": "no-store"})

    def message(request: Request) -> dict:
        row = stored(request)
        original, address = store.html(row["id"]), sender_address(row["sender"])
        return with_code(row) | {
            "html": bool(original), "remote_images": bool(original) and html.clean(original, False)[1],
            "sender": address, "images": api.settings.current.images_for(address),
            "attachments": json.loads(row["attachments"]),
            "body": row["body"], "truncated": bool(row["truncated"]),
        }

    def problem(request: Request, e: Problem) -> Response:
        return _reply(e.body, e.status)

    actions = {
        "messages/read": api.mark_read, "messages/read-all": api.mark_all_read,
        "accounts/test": api.test_account, "accounts/save": api.save_account, "accounts/delete": api.delete_account,
        "accounts/login": api.login_account, "accounts/login-status": api.login_status,
        "microsoft": api.save_microsoft, "channels/save": api.save_channel, "channels/delete": api.delete_channel,
        "channels/test": api.test_channel, "channels/telegram-chats": api.telegram_chats,
        "general": api.save_general, "images": api.save_images, "mcp-token": api.mcp_token, "connections/revoke": api.revoke_connection,
        "connect/info": api.connect_info, "connect/decide": api.connect_decide, "password": api.change_password,
        "totp/begin": api.totp_begin, "totp/enable": api.totp_enable, "totp/disable": api.totp_disable,
        "passkeys/delete": api.passkey_delete,
    }
    from_origin = {"passkeys/begin": api.passkey_begin, "passkeys/add": api.passkey_add}
    return Starlette(exception_handlers={Problem: problem}, routes=[
        Route("/", static("index.html")),
        Route("/connect", static("connect.html")),
        *(Route(f"/{name}", static(name)) for name in ("motion.js", "signin.js", "app.js", "settings.js", "connect.js", "style.css")),
        Route("/health", lambda request: PlainTextResponse("ok")),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/login/passkey-options", passkey_options, methods=["POST"]),
        Route("/api/login/passkey", passkey_login, methods=["POST"]),
        Route("/api/accounts", get(lambda request: api.accounts())),
        Route("/api/changes", changes),
        Route("/api/messages", get(messages)),
        Route("/api/messages/{id:int}", get(message)),
        Route("/api/messages/{id:int}/html", message_html),
        Route("/api/settings", get(lambda request: api.overview())),
        *(Route(f"/api/{path}", post(handler), methods=["POST"]) for path, handler in actions.items()),
        *(Route(f"/api/{path}", post(handler, True), methods=["POST"]) for path, handler in from_origin.items()),
    ])


def http_app(runtime: Runtime):
    """/mcp accepts only the MCP token or an app the user approved (connect.py), and the page only its
    password: an AI client must not be able to change the settings."""
    mcp = build(runtime.settings, runtime.store).streamable_http_app(
        stateless_http=True,
        # The Host check guards tokenless local servers against DNS rebinding. Here every request
        # needs the token, and the check would reject reverse-proxy host names.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    connections = connect.Connections(runtime.settings, runtime.store)
    web = _web(runtime, connections)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            return await mcp(scope, receive, send)  # starts the MCP session manager
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp":
            given = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            scheme, _, token = given.partition(" ")
            base = connect.origin(scope)
            if scheme.lower() == "bearer" and (_same(token, runtime.settings.current.mcp_token) or connections.allowed(token, base)):
                return await mcp(scope, receive, send)
            # Tells clients that support it where the user can sign in.
            challenge = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp", scope="{connect.SCOPE}"' if base else "Bearer"
            if token:
                challenge += (", " if base else " ") + 'error="invalid_token"'
            return await PlainTextResponse("unauthorized", 401, {"WWW-Authenticate": challenge})(scope, receive, send)
        if scope["type"] == "http" and (scope["path"] in connect.PATHS or scope["path"].startswith(connect.WELL_KNOWN)):
            base = connect.origin(scope)
            if base is None:
                return await PlainTextResponse("OAuth needs HTTPS", 404)(scope, receive, send)
            return await connections.app(base)(scope, receive, send)
        await web(scope, receive, send)

    return app
