"""Regex secret masking for text Shipyard logs, sends to an LLM or shows to people.

Masking keeps a short recognizable head and tail (`pvh_live_7Q…3s`) so a reader can tell which
secret it was without being able to use it. The PR review secret scanner and the output filter for
comments reuse `find_secrets` and `mask_secrets`.
"""

from __future__ import annotations

import re
from typing import Any

# (kind, pattern) for secrets with a recognizable format. Shared with the PR review secret scanner.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github_token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("api_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("api_key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    # Provider-style live/test keys with a short prefix, e.g. pvh_live_..., rzp_test_... The random part
    # must contain a digit, so identifiers such as get_prod_configuration are not keys.
    ("api_key", re.compile(r"\b[a-z]{2,8}_(?:live|test|prod|secret)_(?=[A-Za-z]*\d)[A-Za-z0-9]{12,}\b")),
]
_PATTERNS: list[re.Pattern[str]] = [p for _, p in SECRET_PATTERNS]
# key = "value" assignments whose name says it is a secret; only the value is masked.
_ASSIGNMENT = re.compile(
    r"""(?ix)
    \b([a-z0-9_.-]*(?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|access[_-]?key)[a-z0-9_]*)
    (\s*[:=]\s*["']?)
    ([^\s"',;\\]{8,})
    """
)
BEARER = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/-]{16,}=*)")


def mask(secret: str) -> str:
    """`pvh_live_7Qf3...aD3s` -> `pvh_live_7Q…3s`; anything without a prefix keeps 4 characters."""
    if secret.startswith("-----BEGIN"):
        return "-----BEGIN PRIVATE KEY-----…(masked)"
    cut = secret.rfind("_", 0, 16)
    head = secret[: cut + 3] if cut > 0 else secret[:4]
    return f"{head}…{secret[-2:]}" if len(secret) > len(head) + 6 else "***"


def find_secrets(text: str) -> list[str]:
    found = [m.group(0) for p in _PATTERNS for m in p.finditer(text)]
    found += [m.group(3) for m in _ASSIGNMENT.finditer(text) if looks_secret(m.group(3))]
    found += [m.group(2) for m in BEARER.finditer(text)]
    return list(dict.fromkeys(found))


def mask_secrets(text: str, extra: set[str] | frozenset[str] = frozenset()) -> str:
    """Mask pattern matches and any `extra` known secret values (tokens, keys) in `text`."""
    if not text:
        return text
    for secret in sorted(set(find_secrets(text)) | {s for s in extra if s in text}, key=len, reverse=True):
        text = text.replace(secret, mask(secret))
    return text


def mask_strings(data: Any, extra: set[str] | frozenset[str] = frozenset()) -> Any:
    """`mask_secrets` applied to every string inside nested dicts/lists, so structure (e.g. JSON) stays valid."""
    if isinstance(data, str):
        return mask_secrets(data, extra)
    if isinstance(data, dict):
        return {k: mask_strings(v, extra) for k, v in data.items()}
    if isinstance(data, list):
        return [mask_strings(v, extra) for v in data]
    return data


def looks_secret(value: str) -> bool:
    """Mixed letters and digits, not already masked: skips names like `get_secret_name`."""
    if "…" in value or set(value) <= {"*"}:
        return False
    return any(c.isdigit() for c in value) and any(c.isalpha() for c in value)
