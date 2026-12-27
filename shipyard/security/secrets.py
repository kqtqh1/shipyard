"""Regex secret scanner for PR diffs.

Runs on every added line (also in files the review skips), independently of the LLM, and returns
findings on exact new-file lines. It also returns a masked copy of the diff: the model only ever sees
masked values, and the raw values are kept so every output can be masked too.

For `name = "value"` assignments only a quoted literal counts (`API_KEY = "abc123..."`), never code
such as `token = create_token_v2(user)`, so ordinary changes don't get a false critical finding.
Private keys span lines: the BEGIN line is the finding and the key lines after it are masked. A
BEGIN marker counts only when key material follows it, and masking stops at the first line that is
not key material, so code that merely mentions the marker never hides the rest of the file.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from shipyard.agents.pr_review.diff_mapper import DiffLine, FileDiff, Hunk
from shipyard.redact import BEARER, SECRET_PATTERNS, looks_secret, mask, mask_secrets

QUOTED_ASSIGNMENT = re.compile(
    r"""(?ix)
    \b([a-z0-9_.-]*(?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|access[_-]?key|auth[_-]?key)[a-z0-9_]*)
    ["']?\s*[:=]\s*[rbuf]?(["'])([^"'\s]{8,})\2
    """
)
PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
PEM_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# A base64 key line: long, or a short last line that ends in padding or has a digit, + or / (not a word).
PEM_BODY = re.compile(r"^(?:[A-Za-z0-9+/]{16,}={0,2}|(?=[A-Za-z]*[0-9+/=])[A-Za-z0-9+/]{2,}={0,2}|Proc-Type: .*|DEK-Info: .*)$")
PLACEHOLDER = re.compile(r"(?i)example|changeme|change_me|placeholder|your[_-]|xxxx|dummy|redacted|fake|<|>|\$\{|\{\{")
PEM_MASK = "(private key material masked)"


@dataclass(frozen=True)
class SecretHit:
    path: str
    line: int
    kind: str
    masked: str  # what Shipyard may show, e.g. pvh_live_7Q…3s
    value: str = field(repr=False)  # the raw secret: used only to mask outputs, never shown


@dataclass
class ScanResult:
    hits: list[SecretHit]
    masked: FileDiff  # same structure and line numbers, secret values masked

    @property
    def values(self) -> set[str]:
        return {h.value for h in self.hits}


def secrets_in_line(text: str) -> list[tuple[str, str]]:
    """(kind, value) pairs found in one added line."""
    found: list[tuple[str, str]] = []
    for kind, pattern in SECRET_PATTERNS:
        if kind == "private_key":
            continue  # multi-line: handled by the PEM state in scan_file
        found += [(kind, m.group(0)) for m in pattern.finditer(text)]
    for m in QUOTED_ASSIGNMENT.finditer(text):
        value = m.group(3)
        if looks_secret(value) and not PLACEHOLDER.search(value):
            found.append(("hardcoded_credential", value))
    found += [("bearer_token", m.group(2)) for m in BEARER.finditer(text) if looks_secret(m.group(2))]
    unique: dict[str, str] = {}
    for kind, value in found:
        unique.setdefault(value, kind)
    return [(kind, value) for value, kind in unique.items()]


def _key_material(text: str) -> bool:
    return bool(PEM_BODY.match(text.strip().strip("\"',")))


def _pem_starts(hunk_lines: list[DiffLine], i: int, begin: re.Match[str]) -> bool:
    """A BEGIN marker starts a key only when key material follows, on the same line or the next."""
    rest = hunk_lines[i].text[begin.end():].strip()
    if rest:
        return len(rest) >= 16 and (bool(PEM_END.search(rest)) or _key_material(rest))
    following = hunk_lines[i + 1].text.strip() if i + 1 < len(hunk_lines) else ""
    return len(following) >= 16 and _key_material(following)


def scan_file(diff: FileDiff) -> ScanResult:
    hits: list[SecretHit] = []
    masked_hunks: list[Hunk] = []
    for hunk in diff.hunks:
        lines: list[DiffLine] = []
        in_pem = False  # never carried across hunks: the lines between them are unknown
        for i, ln in enumerate(hunk.lines):
            text = ln.text
            if in_pem:
                if PEM_END.search(text):
                    in_pem = False
                    lines.append(replace(ln, text=PEM_MASK))
                    continue
                if _key_material(text):
                    lines.append(replace(ln, text=PEM_MASK))
                    continue
                if not text.strip():
                    lines.append(ln)  # a blank line inside a key block does not end it
                    continue
                in_pem = False  # not key material: scan this line normally
            begin = PEM_BEGIN.search(text)
            if begin and _pem_starts(hunk.lines, i, begin):
                if ln.kind == "add" and ln.new is not None:
                    hits.append(SecretHit(diff.path, ln.new, "private_key", "-----BEGIN PRIVATE KEY-----…(masked)",
                                          text.strip()))
                in_pem = not PEM_END.search(text[begin.end():])
                lines.append(replace(ln, text=f"{text[:begin.start()]}-----BEGIN PRIVATE KEY----- {PEM_MASK}"))
                continue
            line_secrets = secrets_in_line(text)
            if ln.kind == "add" and ln.new is not None:
                hits += [SecretHit(diff.path, ln.new, kind, mask(value), value) for kind, value in line_secrets]
            for _, value in sorted(line_secrets, key=lambda kv: len(kv[1]), reverse=True):
                text = text.replace(value, mask(value))
            lines.append(replace(ln, text=mask_secrets(text)))
        masked_hunks.append(replace(hunk, lines=lines))
    return ScanResult(hits=hits, masked=replace(diff, hunks=masked_hunks))


def secret_values_in(texts: Iterable[str | None]) -> set[str]:
    """Raw secret values on any line of `texts` (added, removed or context), to mask whole outputs with.

    Pattern-shaped secrets are masked by `mask_secrets` anyway; this adds the quoted-assignment values
    (`DB_PASSWORD = "..."`) that only the scanner recognizes.
    """
    return {value for text in texts if text for line in text.split("\n") for _, value in secrets_in_line(line)}
