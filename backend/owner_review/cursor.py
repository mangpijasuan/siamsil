"""Signed, opaque, short-lived list cursors for the Owner Review Center.

A cursor carries the last sense id of a page and binds the filters, the text query (as a hash, never the text), the
owner it was issued to and an expiry. It is signed with SIAMSIL_OWNER_CURSOR_SECRET, so it cannot be forged or reused
with other filters or by another account."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Mapping

TTL_SECONDS = 15 * 60


class InvalidCursor(ValueError):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def fingerprint(value: Mapping[str, Any] | str | None) -> str:
    """A short digest of the filters or the query text; the text itself is never put in a cursor."""
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def issue(secret: bytes, *, last_id: str, user_id: str, filters: str, query: str, now: float | None = None) -> str:
    payload = {"l": last_id, "u": user_id, "f": filters, "q": query, "e": int((now or time.time()) + TTL_SECONDS)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return f"{body}.{_b64(hmac.new(secret, body.encode('ascii'), hashlib.sha256).digest())}"


def read(secret: bytes, token: str, *, user_id: str, filters: str, query: str, now: float | None = None) -> str:
    """The last sense id, or InvalidCursor. One error for every failure, so nothing is learned from the reason."""
    try:
        body, signature = token.split(".", 1)
        expected = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise InvalidCursor
        payload = json.loads(_unb64(body))
        if payload["e"] < (now or time.time()) or payload["u"] != user_id or payload["f"] != filters or payload["q"] != query:
            raise InvalidCursor
        last = payload["l"]
        if not isinstance(last, str):
            raise InvalidCursor
        return last
    except InvalidCursor:
        raise
    except Exception as exc:  # malformed base64, JSON or fields
        raise InvalidCursor from exc
