"""The one place that decides whether a string is a usable http(s) URL."""

from __future__ import annotations

from urllib.parse import SplitResult, urlsplit


def split_http_url(value) -> SplitResult | None:
    """Parse an absolute http(s) URL; reject control characters, backslashes, userinfo and port 0."""
    if not isinstance(value, str) or not value or any(ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None or port == 0):
        return None
    return parts


def host_matches(host: str | None, *domains: str) -> bool:
    """True when host is one of domains or a subdomain of one (a trailing dot is ignored)."""
    host = (host or "").rstrip(".").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)
