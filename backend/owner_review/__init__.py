"""Owner Review Center backend (RC-2: read-only). Mounted only when SIAMSIL_OWNER_REVIEW_ENABLED is true."""

from __future__ import annotations

PRIVACY_HEADERS = {
    "Cache-Control": "no-store, private",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
OWNER_PREFIX = "/api/v1/owner/"


def is_owner_path(path: str) -> bool:
    return path.startswith(OWNER_PREFIX)
