"""Parse a GitHub file patch into hunks and know exactly which new-file lines can take a comment.

GitHub only accepts an inline review comment on a line that appears in the diff: an added or context
line on the RIGHT side of a hunk. Anything else fails with `422: Line could not be resolved`. The
mapper also renders the patch with explicit new-file line numbers, so the model never has to count:

      44 |         "SELECT merchant_id, name, city, status FROM merchants "
    + 45 |         f"WHERE city = '{city}' AND status = '{status}' ORDER BY name"

Parsing is bounded by the hunk header's line counts and splits only on "\\n", so content that starts
with "--"/"++" or contains other line-break characters (form feed, U+2028) never shifts numbering.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")

LineKind = Literal["add", "context", "delete"]


@dataclass(frozen=True)
class DiffLine:
    kind: LineKind
    old: int | None  # old-file line number (None for added lines)
    new: int | None  # new-file line number (None for deleted lines)
    text: str


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str  # the full "@@ ... @@ section" line
    lines: list[DiffLine] = field(default_factory=list)


@dataclass
class FileDiff:
    path: str
    status: str
    previous_path: str | None
    hunks: list[Hunk]
    has_patch: bool  # False for binary files, pure renames and patches GitHub omits as too large

    @property
    def commentable(self) -> set[int]:
        """New-file lines that can take an inline comment (side RIGHT)."""
        return {ln.new for h in self.hunks for ln in h.lines if ln.new is not None}

    @property
    def added(self) -> dict[int, str]:
        """New-file line number -> text, for added lines only."""
        return {ln.new: ln.text for h in self.hunks for ln in h.lines if ln.kind == "add" and ln.new is not None}

    def new_text(self, line: int) -> str | None:
        """Text of a commentable new-file line, or None if the line is not in the diff."""
        for h in self.hunks:
            for ln in h.lines:
                if ln.new == line:
                    return ln.text
        return None

    def render(self, hunks: list[Hunk] | None = None) -> str:
        """Numbered diff: "+ 45 | code" for added, "  44 | code" for context, "-    | code" for deleted."""
        out: list[str] = []
        for h in self.hunks if hunks is None else hunks:
            out.append(h.header)
            for ln in h.lines:
                if ln.kind == "add":
                    out.append(f"+ {ln.new:>5} | {ln.text}")
                elif ln.kind == "context":
                    out.append(f"  {ln.new:>5} | {ln.text}")
                else:
                    out.append(f"- {'':>5} | {ln.text}")
        return "\n".join(out)


def parse_patch(patch: str) -> list[Hunk]:
    """Hunks of one file's unified-diff patch (GitHub's `patch` field, or a single-file diff)."""
    hunks: list[Hunk] = []
    current: Hunk | None = None
    old_left = new_left = 0
    for raw in patch.split("\n"):
        if current is not None and (old_left > 0 or new_left > 0):
            if raw.startswith("\\"):  # "\ No newline at end of file"
                continue
            prefix, text = (raw[:1], raw[1:]) if raw else (" ", "")  # an empty line is an empty context line
            if prefix == "+" and new_left > 0:
                current.lines.append(DiffLine("add", None, current.new_start + _used(current, "new"), text))
                new_left -= 1
                continue
            if prefix == "-" and old_left > 0:
                current.lines.append(DiffLine("delete", current.old_start + _used(current, "old"), None, text))
                old_left -= 1
                continue
            if prefix == " " and old_left > 0 and new_left > 0:
                current.lines.append(DiffLine("context", current.old_start + _used(current, "old"),
                                              current.new_start + _used(current, "new"), text))
                old_left -= 1
                new_left -= 1
                continue
            # Anything else inside a hunk means the counts were wrong: stop this hunk, look for the next.
            current = None
        if m := HUNK_HEADER.match(raw):
            old_start, old_count, new_start, new_count = (
                int(m.group(1)), int(m.group(2) or 1), int(m.group(3)), int(m.group(4) or 1))
            current = Hunk(old_start, old_count, new_start, new_count, raw)
            hunks.append(current)
            old_left, new_left = old_count, new_count
    return hunks


def _used(hunk: Hunk, side: Literal["old", "new"]) -> int:
    """Lines of `side` already consumed in the hunk (so the next line number is start + used)."""
    if side == "new":
        return sum(1 for ln in hunk.lines if ln.new is not None)
    return sum(1 for ln in hunk.lines if ln.old is not None)


def map_file(path: str, status: str, patch: str | None, previous_path: str | None = None) -> FileDiff:
    hunks = parse_patch(patch) if patch else []
    return FileDiff(path=path, status=status, previous_path=previous_path, hunks=hunks, has_patch=bool(hunks))


def number_patch(patch: str) -> str:
    """Convenience: the numbered rendering of one patch."""
    return map_file("", "modified", patch).render()
