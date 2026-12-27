"""Webhook authentication: GitHub's `X-Hub-Signature-256` HMAC over the raw request body.

The check runs on the bytes exactly as received, before anything is parsed, logged or stored. It is
a constant-time comparison of bytes (`hmac.compare_digest` raises on non-ASCII `str`, and a header
is attacker-controlled).

`X-GitHub-Delivery` is not covered by the signature and becomes a file name, so it must be a GUID.
"""

from __future__ import annotations

import hashlib
import hmac
import re

SIGNATURE_PREFIX = b"sha256="
DELIVERY_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
MAX_BODY_BYTES = 25 * 1024 * 1024  # GitHub caps webhook payloads at 25 MB


def sign(secret: bytes, body: bytes) -> str:
    """The header value GitHub would send for `body` (used by tests and by `shipyard` tooling)."""
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


def verify_signature(secret: bytes, body: bytes, header: str | None) -> bool:
    """True only for a well-formed `sha256=<64 hex>` header that matches `body` under `secret`."""
    if not secret or not header:
        return False
    try:
        received = header.strip().encode("ascii")
    except UnicodeEncodeError:
        return False
    if not received.startswith(SIGNATURE_PREFIX) or len(received) != len(SIGNATURE_PREFIX) + 64:
        return False
    expected = SIGNATURE_PREFIX + hmac.new(secret, body, hashlib.sha256).hexdigest().encode("ascii")
    return hmac.compare_digest(expected, received.lower())


def valid_delivery_id(value: str | None) -> bool:
    return bool(value) and DELIVERY_ID.fullmatch(value) is not None
