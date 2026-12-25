"""Signing in with a passkey (WebAuthn): the device checks a fingerprint, a face or its PIN, so no password is needed.

A passkey belongs to the host name it was made on and does not work on another one.
"""

import hmac
import ipaddress
import json
import secrets
import time
from urllib.parse import urlsplit

import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, ResidentKeyRequirement, UserVerificationRequirement,
)

CHALLENGE_SECONDS = 300
MAX_KEYS = 20


class PasskeyError(Exception):
    """The message is shown on the page."""


def host_of(origin: str | None) -> str | None:
    """The host name passkeys are bound to; None where browsers do not offer them (plain HTTP, an IP address)."""
    host = urlsplit(origin).hostname if origin else None
    try:
        ipaddress.ip_address(host or "")
    except ValueError:
        return host or None
    return None


class Challenges:
    """Challenges are signed instead of stored, so that asking for many of them, which anyone can, costs nothing."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._used: dict[bytes, float] = {}

    def _sign(self, purpose: str, body: bytes) -> bytes:
        return hmac.digest(self._key, purpose.encode() + b"\0" + body, "sha256")

    def new(self, purpose: str) -> bytes:
        body = secrets.token_bytes(16) + int(time.time() + CHALLENGE_SECONDS).to_bytes(8, "big")
        return body + self._sign(purpose, body)

    def valid(self, purpose: str, challenge: bytes) -> bool:
        body, now = challenge[:24], time.time()
        return (len(challenge) == 56 and hmac.compare_digest(challenge[24:], self._sign(purpose, body))
                and int.from_bytes(body[16:], "big") > now and challenge not in self._used)

    def use(self, challenge: bytes) -> bool:
        """Only called for a challenge that a known passkey has signed. False if it was used already."""
        now = time.time()
        self._used = {c: t for c, t in self._used.items() if t > now}
        return self._used.setdefault(challenge, mark := now + CHALLENGE_SECONDS + 1) is mark


def _challenge(credential) -> bytes:
    """The challenge the browser says it answered. It is checked by Challenges, and its signature by webauthn."""
    data = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
    return base64url_to_bytes(data["challenge"])


def creation_options(challenge: bytes, host: str, existing: list[dict]) -> dict:
    options = webauthn.generate_registration_options(
        rp_id=host, rp_name="mailhub", user_name="mailhub", user_display_name="mailhub", challenge=challenge,
        # One user, but a new handle each time: with the same one a device would replace its older passkey.
        user_id=secrets.token_bytes(16),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"])) for k in existing if k["host"] == host],
        timeout=CHALLENGE_SECONDS * 1000)
    return json.loads(webauthn.options_to_json(options))


def request_options(challenge: bytes, host: str) -> dict:
    return json.loads(webauthn.options_to_json(webauthn.generate_authentication_options(
        rp_id=host, challenge=challenge, user_verification=UserVerificationRequirement.REQUIRED, timeout=CHALLENGE_SECONDS * 1000)))


def created(challenges: Challenges, credential, origin: str, name: str) -> dict:
    """Checks a new passkey and returns what to keep of it."""
    try:
        challenge = _challenge(credential)
        if not challenges.valid("create", challenge):
            raise PasskeyError("等待时间太长，请重新添加")
        done = webauthn.verify_registration_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=host_of(origin), expected_origin=origin,
            require_user_verification=True)
    except PasskeyError:
        raise
    except Exception:  # anything may be wrong with input made up by someone
        raise PasskeyError("通行密钥没有通过检查，请重试") from None
    if not challenges.use(challenge):
        raise PasskeyError("等待时间太长，请重新添加")
    return {"id": bytes_to_base64url(done.credential_id), "public_key": bytes_to_base64url(done.credential_public_key),
            "count": done.sign_count, "host": host_of(origin), "name": name, "created_at": int(time.time()), "used_at": 0}


def signed_in(challenges: Challenges, credential, origin: str, keys: list[dict]) -> dict | None:
    """The passkey that signed this, with its counter moved on; None if it is not good."""
    host = host_of(origin)
    try:
        key = next(k for k in keys if k["id"] == credential["id"] and k["host"] == host)
        challenge = _challenge(credential)
        if not challenges.valid("login", challenge):
            return None
        done = webauthn.verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=host, expected_origin=origin,
            credential_public_key=base64url_to_bytes(key["public_key"]), credential_current_sign_count=key["count"],
            require_user_verification=True)
    except Exception:
        return None
    return key | {"count": done.new_sign_count, "used_at": int(time.time())} if challenges.use(challenge) else None
