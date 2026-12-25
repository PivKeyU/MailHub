"""Two-step login: the six digits of an authenticator app (RFC 6238), and recovery codes for when it is lost."""

import base64
import hashlib
import hmac
import secrets
import time

import segno

STEP = 30  # seconds
RECOVERY_CODES = 8


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def code_at(secret: str, step: int) -> str:
    digest = hmac.digest(base64.b32decode(secret), step.to_bytes(8, "big"), "sha1")
    at = digest[-1] & 15
    return f"{(int.from_bytes(digest[at:at + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06}"


def matching_step(secret: str, given: str, after: int = 0) -> int | None:
    """The time step this code belongs to. One step either way allows for clocks that differ;
    `after` is the step last used, because a code that was seen once must not work again."""
    now = int(time.time()) // STEP
    for step in (now, now - 1, now + 1):
        if step > after and hmac.compare_digest(code_at(secret, step).encode(), given.encode("utf-8", "replace")):
            return step
    return None


def uri(secret: str) -> str:
    return f"otpauth://totp/mailhub?secret={secret}&issuer=mailhub"


def picture(text: str) -> str:
    """A QR code as a data: URI, so that the secret goes to no other service."""
    return segno.make(text, error="m", micro=False).svg_data_uri(scale=5, border=4, light="#fff")


def new_recovery_codes() -> list[str]:
    raw = [base64.b32encode(secrets.token_bytes(10)).decode().lower()[:10] for _ in range(RECOVERY_CODES)]
    return [f"{r[:5]}-{r[5:]}" for r in raw]


def hashed(recovery_code: str) -> str:
    """They are random enough (50 bits) for a plain hash."""
    return hashlib.sha256(recovery_code.replace("-", "").lower().encode("utf-8", "replace")).hexdigest()
