"""Signed, expiring link tokens for email links (ARCHITECTURE.md, "Links and tokens").

A token is `<payload>.<signature>`, both base64url without padding. The payload is compact
JSON: recipient id, action, target and expiry (Unix seconds, or none). The signature is
HMAC-SHA256 over the payload with `LINK_SECRET`. Tokens are bearer credentials for one
action on one recipient; they carry no personal data beyond the recipient id and target.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class Action(StrEnum):
    CONFIRM = "c"
    UNSUBSCRIBE = "u"
    FEEDBACK = "f"
    MUTE = "m"


CONFIRM_TTL = timedelta(days=7)
FEEDBACK_TTL = timedelta(days=30)
MUTE_TTL = timedelta(days=30)


class InvalidToken(Exception):
    """Malformed, tampered with, or for another action."""


class ExpiredToken(InvalidToken):
    """Signed correctly but past its expiry."""


@dataclass(frozen=True)
class Token:
    recipient_id: int
    action: Action
    target: str = ""
    expires_at: int | None = None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret: str, payload: str) -> str:
    return _b64(hmac.new(secret.encode(), payload.encode("ascii"), hashlib.sha256).digest())


def make(
    secret: str,
    *,
    recipient_id: int,
    action: Action,
    now: datetime,
    target: str = "",
    ttl: timedelta | None = None,
) -> str:
    expires = int((now + ttl).timestamp()) if ttl is not None else None
    data = {"r": recipient_id, "a": action.value, "t": target, "e": expires}
    payload = _b64(json.dumps(data, separators=(",", ":"), sort_keys=True).encode())
    return f"{payload}.{_sign(secret, payload)}"


def read(secret: str, token: str, *, action: Action, now: datetime) -> Token:
    """The token's contents, if it is genuine, unexpired and for `action`."""
    payload, dot, signature = token.partition(".")
    if not dot or not hmac.compare_digest(signature, _sign(secret, payload)):
        raise InvalidToken("bad signature")
    try:
        data = json.loads(_unb64(payload))
        parsed = Token(
            recipient_id=int(data["r"]),
            action=Action(data["a"]),
            target=str(data.get("t") or ""),
            expires_at=None if data.get("e") is None else int(data["e"]),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise InvalidToken("bad payload") from exc
    if parsed.action is not action:
        raise InvalidToken("token is for another action")
    if parsed.expires_at is not None and now.timestamp() > parsed.expires_at:
        raise ExpiredToken("token expired")
    return parsed


def csrf(secret: str, token: str) -> str:
    """The form token for a link's confirmation page, bound to the link token."""
    return _sign(secret, f"csrf:{token}")


def csrf_ok(secret: str, token: str, value: str) -> bool:
    return hmac.compare_digest(value, csrf(secret, token))
