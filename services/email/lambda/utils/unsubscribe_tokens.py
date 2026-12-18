"""Signed unsubscribe tokens.

FORMAT. `{userId}.{category}.{sig}`, where `sig` is base64url HMAC-SHA256 of `userId|category`
under a per-environment secret in SSM (`/liftthebull/<env>/email/unsubscribe-key`). Every part
is already URL-safe, so the token drops into a query string untouched.

NO EXPIRY, ON PURPOSE. An unsubscribe link in a two-year-old email must still work — that is
both the law and simple decency. The token grants exactly one power, changing that one user's
email preferences, so a leaked one costs at most an unwanted unsubscribe.

ROTATING THE KEY invalidates every link ever sent. Don't, unless it has leaked.

`category` may be `all`. The preferences page and the one-click endpoint accept any category
token for the user — the token proves who you are; the request says what to change.
"""

import base64
import hashlib
import hmac
import os
import re

import boto3

_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_CATEGORY_RE = re.compile(r"^[a-z_]{1,40}$")

_key_cache: bytes | None = None


def _key() -> bytes:
    """The signing secret, fetched once per container."""
    global _key_cache
    if _key_cache is None:
        name = os.environ.get("UNSUBSCRIBE_KEY_PARAM")
        if not name:
            raise ValueError("UNSUBSCRIBE_KEY_PARAM environment variable not set")
        value = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        if len(value) < 32:
            # A short key here is a misconfiguration, not a choice; refuse rather than sign weakly.
            raise ValueError("Unsubscribe key is shorter than 32 characters")
        _key_cache = value.encode("utf-8")
    return _key_cache


def _sig(user_id: str, category: str, key: bytes) -> str:
    mac = hmac.new(key, f"{user_id}|{category}".encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")


def sign(user_id: str, category: str, key: bytes | None = None) -> str:
    return f"{user_id}.{category}.{_sig(user_id, category, key or _key())}"


def verify(token: str | None, key: bytes | None = None) -> tuple[str, str] | None:
    """`(userId, category)` for a genuine token; None for anything else. Never raises on input."""
    if not token or len(token) > 200:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    user_id, category, sig = parts
    if not _UUID_RE.match(user_id) or not _CATEGORY_RE.match(category):
        return None
    expected = _sig(user_id, category, key or _key())
    if not hmac.compare_digest(expected, sig):
        return None
    return user_id, category
