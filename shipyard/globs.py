"""Path globs for policy.yaml (`skip_paths`, later `allowed_paths` and `protected_paths`).

One small, explicit matcher, because the standard ones disagree: `fnmatch`'s `*` crosses "/",
`PurePath.match` does not treat `**` as recursive, and `PurePath.full_match` needs Python 3.13.

Rules:
- `**` matches any number of path segments, including none (`docs/**` matches `docs/a/b.md`).
- `*` and `?` never cross "/".
- A pattern without "/" matches the file name at any depth (`*.lock` matches `uv.lock` and `a/b.lock`),
  like `.gitignore`. A pattern with "/" is anchored at the repository root.
"""

from __future__ import annotations

import re
from functools import lru_cache


@lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern[str]:
    pattern = pattern.strip().lstrip("/")
    if "/" not in pattern:
        pattern = "**/" + pattern
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, pattern: str) -> bool:
    return bool(pattern.strip()) and _compile(pattern).match(path.lstrip("/")) is not None


def matches_any(path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    return any(matches(path, p) for p in patterns)
