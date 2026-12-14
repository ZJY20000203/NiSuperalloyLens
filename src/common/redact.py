"""Mask credentials that HTTP libraries may echo back in error messages.

requests includes the full URL in HTTPError text, and some clients (for example
the Springer client) pass the API key as a query parameter, so an error message
can contain the key. Anything written to logs or printed goes through redact().
"""

import re

_PATTERN = re.compile(r"(?<![A-Za-z0-9_])(api_key|apikey|key)=([^&\s'\"]+)", re.IGNORECASE)


def redact(text) -> str:
    """Replace the value of api_key / apikey / key query parameters with ***."""
    return _PATTERN.sub(lambda m: f"{m.group(1)}=***", str(text or ""))
