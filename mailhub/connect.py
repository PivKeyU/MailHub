"""OAuth sign-in for MCP clients that cannot be given a token by hand, such as ChatGPT.

The protocol comes from the MCP SDK; here is what it leaves open: the user approves each app on
/connect with the web password, and every approval ("grant") can be revoked on the settings page.
"""

import base64
import hashlib
import hmac
import secrets
import time
from functools import lru_cache
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, RegistrationError, construct_redirect_uri,
)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.routing import Route

from .settings import SettingsFile
from .store import Store

SCOPE = "mailhub"
ACCESS_SECONDS = 3600
APPROVE_SECONDS = 600  # to sign in and decide
CODE_SECONDS = 120
GRACE = 300  # a replaced refresh token still works this long, in case the reply with the new one got lost
MAX_PENDING = 200
PATHS = ("/authorize", "/token", "/register", "/revoke")
WELL_KNOWN = "/.well-known/oauth-"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def origin(scope) -> str | None:
    """The address this request came in on. Only HTTPS or this machine: tokens must not travel in clear text."""
    headers = dict(scope["headers"])
    host = headers.get(b"host", b"").decode("latin-1").lower()
    proto = headers.get(b"x-forwarded-proto", scope["scheme"].encode()).decode("latin-1")
    try:
        url = urlsplit(f"{proto}://{host}")
        valid = url.netloc == host and url.hostname and url.port != 0 and "@" not in host and not set(host) & set('/\\ "<>')
    except ValueError:
        return None
    if not valid or not (proto == "https" or (proto == "http" and url.hostname in ("localhost", "127.0.0.1"))):
        return None
    return f"{proto}://{host}"


def _safe_redirect(uri: str) -> bool:
    url = urlsplit(uri)
    # The browser is sent there, so no javascript: and the like.
    return bool(url.hostname) and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")))


class Connections:
    """State shared by all addresses the server is reached at."""

    def __init__(self, settings: SettingsFile, store: Store):
        self.settings, self.store = settings, store
        self.pending: dict[str, tuple[float, OAuthClientInformationFull, AuthorizationParams]] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.app = lru_cache(maxsize=8)(self._app)

    def _app(self, base: str) -> Starlette:
        provider = Provider(self, base)
        # AnyHttpUrl(base) would add a slash, and clients compare the issuer character by character.
        issuer = AuthSettings(issuer_url=base, resource_server_url=None).issuer_url
        resource = create_protected_resource_routes(AnyHttpUrl(base + "/mcp"), [issuer], [SCOPE], "mailhub")
        return Starlette(routes=[
            *create_auth_routes(provider, issuer, None, ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]), RevocationOptions(enabled=True)),
            *resource,
            # Some clients only look at the root.
            *(Route("/.well-known/oauth-protected-resource", r.endpoint, methods=["GET", "OPTIONS"]) for r in resource),
        ])

    # --- approval page ---

    def request(self, id: str) -> dict | None:
        """What the user is asked to approve."""
        expires, client, params = self.pending.get(id, (0, None, None))
        if expires < time.time():
            return None
        return {"client": (client.client_name or "未命名的应用")[:60], "host": urlsplit(str(params.redirect_uri)).netloc}

    def decide(self, id: str, allow: bool) -> str | None:
        """Where to send the browser next."""
        if self.request(id) is None:
            return None
        _, client, params = self.pending.pop(id)
        target = str(params.redirect_uri)
        if not allow:
            return construct_redirect_uri(target, error="access_denied", state=params.state)
        now = time.time()
        self.codes = {k: c for k, c in self.codes.items() if c.expires_at > now}
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=[SCOPE], expires_at=now + CODE_SECONDS, client_id=client.client_id,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=params.resource)
        return construct_redirect_uri(target, code=code, state=params.state)

    # --- access tokens: grant id, expiry and signature ---

    def _sign(self, payload: str) -> str:
        key = f"mcp-oauth:{self.settings.current.session_secret}".encode()
        return base64.urlsafe_b64encode(hmac.new(key, payload.encode(), hashlib.sha256).digest()).decode().rstrip("=")

    def issue(self, grant: str) -> str:
        payload = f"{grant}.{int(time.time()) + ACCESS_SECONDS}"
        return f"{payload}.{self._sign(payload)}"

    def grant_of(self, token: str) -> tuple[dict, int] | None:
        payload, _, signature = token.rpartition(".")
        if not hmac.compare_digest(self._sign(payload).encode(), signature.encode("utf-8", "replace")):
            return None
        id, _, expires = payload.partition(".")
        grant = self.store.grant(id) if int(expires) > time.time() else None
        return grant and (grant, int(expires))

    def allowed(self, token: str, base: str | None) -> bool:
        found = self.grant_of(token)
        if not found or base is None or found[0]["resource"] != base + "/mcp":
            return False
        self.store.touch_grant(found[0]["id"])
        return True


class Provider:
    """The SDK's view of the above for one address (see OAuthAuthorizationServerProvider)."""

    def __init__(self, shared: Connections, base: str):
        self.shared, self.store, self.base = shared, shared.store, base

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = self.store.oauth_client(client_id)
        return info and OAuthClientInformationFull.model_validate_json(info)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        info = client_info.model_dump_json(exclude_none=True)
        if len(info) > 8192:
            raise RegistrationError("invalid_client_metadata", "too long")
        if not all(_safe_redirect(str(u)) for u in client_info.redirect_uris or []):
            raise RegistrationError("invalid_redirect_uri", "redirect_uris must use https, or http on localhost")
        self.store.add_oauth_client(client_info.client_id, info)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        resource = self.base + "/mcp"
        if params.resource and params.resource.rstrip("/") not in (resource, self.base):
            raise AuthorizeError("invalid_target", f"this server only serves {resource}")
        pending, now = self.shared.pending, time.time()
        for id in [k for k, p in pending.items() if p[0] < now]:
            pending.pop(id, None)
        while len(pending) >= MAX_PENDING:
            pending.pop(next(iter(pending)), None)
        id = secrets.token_urlsafe(32)
        pending[id] = (now + APPROVE_SECONDS, client, params.model_copy(update={"resource": resource}))
        return f"{self.base}/connect?request={id}"

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        return self.shared.codes.get(authorization_code)

    def _tokens(self, grant: str, refresh: str) -> OAuthToken:
        return OAuthToken(access_token=self.shared.issue(grant), refresh_token=refresh, expires_in=ACCESS_SECONDS, scope=SCOPE)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        self.shared.codes.pop(authorization_code.code)
        grant, refresh = secrets.token_hex(8), secrets.token_urlsafe(32)
        self.store.add_grant(grant, client.client_id, (client.client_name or "未命名的应用")[:60],
                             urlsplit(str(authorization_code.redirect_uri)).netloc, authorization_code.resource, _hash(refresh))
        return self._tokens(grant, refresh)

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        hashed = _hash(refresh_token)
        grant = self.store.grant_by_refresh(hashed)
        if grant is None or grant["client_id"] != client.client_id:
            return None
        if grant["refresh_hash"] != hashed and grant["rotated_at"] < time.time() - GRACE:
            self.store.drop_grant(grant["id"])  # an old token turning up again may have been stolen
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[SCOPE], resource=grant["resource"], subject=grant["id"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        fresh = secrets.token_urlsafe(32)
        self.store.rotate_grant(refresh_token.subject, _hash(fresh))
        return self._tokens(refresh_token.subject, fresh)

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = self.shared.grant_of(token)
        return found and AccessToken(token=token, client_id=found[0]["client_id"], scopes=[SCOPE], expires_at=found[1],
                                     resource=found[0]["resource"], subject=found[0]["id"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.drop_grant(token.subject)
