"""Output filter: every string Shipyard writes to GitHub passes through here, in the executor.

Agent output is already masked before it is stored, but the filter runs again on the way out:
- known secret values from the live PR (`secret_values_in`) and every secret pattern are masked;
- the result is checked once more, and a body that still contains a secret is refused (the
  writer re-checks too);
- text is capped at GitHub's comment size.
"""

from __future__ import annotations

from typing import Any

from shipyard.redact import find_secrets, mask_secrets, mask_strings

MAX_BODY = 60_000  # GitHub rejects comment bodies over 65,536 characters


class UnsafeOutput(ValueError):
    """A body still contains something that looks like a secret after masking."""


def filter_text(text: str, secrets: set[str] | frozenset[str] = frozenset()) -> str:
    text = mask_secrets(text or "", secrets)
    if find_secrets(text) or any(s in text for s in secrets):
        raise UnsafeOutput("text still contains a secret after masking")
    return text if len(text) <= MAX_BODY else text[: MAX_BODY - 40] + "\n\n…(truncated by Shipyard)"


def filter_payload(data: Any, secrets: set[str] | frozenset[str] = frozenset()) -> Any:
    """`filter_text` on every string of a JSON-like payload (review body and inline comments)."""
    masked = mask_strings(data, secrets)

    def check(value: Any) -> Any:
        if isinstance(value, str):
            return filter_text(value, secrets)
        if isinstance(value, dict):
            return {k: check(v) for k, v in value.items()}
        if isinstance(value, list):
            return [check(v) for v in value]
        return value

    return check(masked)
