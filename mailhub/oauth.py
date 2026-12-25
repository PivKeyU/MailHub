"""Microsoft sign-in (device code flow). Outlook/Hotmail do not accept passwords."""

import base64
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import httpx

from .settings import Account, Microsoft

AUTHORITY = os.environ.get("MAILHUB_MS_AUTHORITY", "https://login.microsoftonline.com")
SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"
IDENTITY = " openid profile"  # asked for at sign-in, to know which account was used
_lock = threading.Lock()


class OAuthError(Exception):
    pass


def _file(account: Account, data_dir: Path) -> Path:
    return data_dir / f"token-{hashlib.sha256(account.name.encode()).hexdigest()[:16]}.json"


def _post(app: Microsoft, endpoint: str, data: dict, proxy: str) -> dict:
    url = f"{AUTHORITY}/{app.tenant}/oauth2/v2.0/{endpoint}"
    return httpx.post(url, data={"client_id": app.client_id, **data}, timeout=30, proxy=proxy or None).json()


def _failure(reply: dict) -> OAuthError:
    # The first line is the message; the rest is trace ids.
    text = (reply.get("error_description") or reply.get("error") or "未知错误").splitlines()[0]
    return OAuthError(f"微软返回错误: {text}")


def _user(reply: dict) -> str:
    """The account that signed in. The token comes straight from Microsoft, so its signature needs no check."""
    try:
        payload = reply["id_token"].split(".")[1]
        name = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["preferred_username"]
        return name if isinstance(name, str) else ""
    except (KeyError, IndexError, AttributeError, TypeError, ValueError):
        return ""


def _save(path: Path, app: Microsoft, reply: dict, old_refresh: str = "") -> dict:
    token = {
        "access_token": reply["access_token"],
        "refresh_token": reply.get("refresh_token", old_refresh),
        "expires_at": time.time() + int(reply["expires_in"]),
        "scope": SCOPE,
        "client_id": app.client_id,
    }
    tmp = path.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
        json.dump(token, f)
    tmp.replace(path)
    return token


def _load(account: Account, app: Microsoft, data_dir: Path) -> dict | None:
    try:
        token = json.loads(_file(account, data_dir).read_text())
    except FileNotFoundError:
        return None
    # Otherwise signed in for something else by an older version, or with another app. Tokens saved
    # before the app was recorded belong to the current one.
    valid = token.get("scope") == SCOPE and token.get("client_id", app.client_id) == app.client_id
    return token if valid else None


def signed_in(account: Account, app: Microsoft, data_dir: Path) -> bool:
    return _load(account, app, data_dir) is not None


def forget(account: Account, data_dir: Path):
    with _lock:
        _file(account, data_dir).unlink(missing_ok=True)


def begin(app: Microsoft, proxy: str = "") -> dict:
    """Start a sign-in; the reply holds the page and the code the user has to enter there."""
    start = _post(app, "devicecode", {"scope": SCOPE + IDENTITY}, proxy)
    if "device_code" not in start:
        raise _failure(start)
    return start


def finish(account: Account, app: Microsoft, start: dict, data_dir: Path, proxy: str, wanted, stop: threading.Event) -> bool:
    """Wait for the user. Returns False when the sign-in is no longer wanted."""
    interval, deadline = int(start.get("interval", 5)), time.time() + int(start["expires_in"])
    while time.time() < deadline:
        if stop.wait(interval) or not wanted():
            return False
        reply = _post(app, "token", {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": start["device_code"],
        }, proxy)
        if "access_token" in reply:
            user = _user(reply)
            if user and user.lower() != account.username.lower():
                # Browsers like to pick the account they already know, and its mail would show up under this address.
                raise OAuthError(f"登录的是 {user}，不是 {account.username}。请在无痕窗口里登录正确的账户；"
                                 f"如果 {user} 就是这个邮箱的登录名，请在 编辑 → 服务器和高级选项 里把“微软登录名”改成它")
            with _lock:
                if not wanted():
                    return False
                _save(_file(account, data_dir), app, reply)
            return True
        if reply.get("error") == "slow_down":
            interval += 5
        elif reply.get("error") != "authorization_pending":
            raise _failure(reply)
    raise OAuthError("登录超时，请重新开始")


def access_token(account: Account, app: Microsoft, data_dir: Path, proxy: str = "") -> str:
    path = _file(account, data_dir)
    with _lock:
        token = _load(account, app, data_dir)
        if token is None:
            raise OAuthError("还没有登录微软账户，请在设置里登录")
        if token["expires_at"] - time.time() < 300:
            reply = _post(app, "token", {
                "grant_type": "refresh_token", "refresh_token": token["refresh_token"], "scope": SCOPE,
            }, proxy)
            if "access_token" not in reply:
                raise OAuthError(f"微软登录已失效 ({reply.get('error')})，请在设置里重新登录")
            token = _save(path, app, reply, token["refresh_token"])
        return token["access_token"]
