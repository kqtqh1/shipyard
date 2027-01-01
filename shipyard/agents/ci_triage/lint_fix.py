"""Safe auto-fix for lint failures: Ruff's own safe fixes, offered as GitHub suggestions.

Nothing is pushed. The result is one `COMMENT` review with ```suggestion blocks, which the author applies with a
click, so Shipyard needs no new permission and no new write action (`submit_review` is already in the policy).

Plain code, no model: the rule codes and files come from the CI log, the fix comes from Ruff. Only what is clearly
safe is offered:

- rules whose fix doesn't depend on the repository's Ruff settings (pyflakes and pycodestyle), and only the fixes
  Ruff itself marks as safe. The PR's own Ruff configuration is never loaded;
- `.py` files this PR changes, outside `protected_paths` and `skip_paths`;
- changes that fit inside one hunk of the diff, because GitHub accepts a suggestion nowhere else;
- suggestions that leave no new violation when applied alone: the author may take only one of them;
- text without secrets, since a masked suggestion would put the mask into the code.

Everything else is listed as still to fix by hand.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from shipyard.agents.ci_triage.log_reducer import LintViolation
from shipyard.agents.ci_triage.schemas import ProposedAction
from shipyard.agents.pr_review.diff_mapper import FileDiff, map_file
from shipyard.config import SecretMaskingFilter
from shipyard.github.reader import GitHubReader
from shipyard.globs import matches_any
from shipyard.handler import LINT_FIX_MARKER, PRSnapshot
from shipyard.policy.schema import load_policy
from shipyard.redact import mask_secrets
from shipyard.security.secrets import secret_values_in

log = logging.getLogger(__name__)

RULE = re.compile(r"[FEW]\d{3}")  # pyflakes and pycodestyle
MAX_FILES = 5
MAX_FILE_CHARS = 400_000
RUFF_SECONDS = 15


class RuffError(RuntimeError):
    """Ruff is missing, timed out or could not read the file."""


@dataclass
class Suggestion:
    path: str
    start: int  # first and last line replaced, in the new file
    end: int
    lines: list[str]  # the replacement; empty: delete the lines


@dataclass
class LintFix:
    suggestions: list[Suggestion] = field(default_factory=list)
    fixed: Counter[str] = field(default_factory=Counter)  # rule code -> violations the suggestions remove
    left: Counter[str] = field(default_factory=Counter)  # rule code -> violations CI reported that stay
    notes: list[str] = field(default_factory=list)


def _ruff(source: str, path: str, *args: str) -> str:
    """Run Ruff on text from stdin. It parses the code and never runs it. `-I` and an empty working directory keep
    the repository under review out of the import path."""
    with tempfile.TemporaryDirectory() as empty:
        try:
            done = subprocess.run(
                [sys.executable, "-I", "-m", "ruff", "check", "--isolated", "--no-cache", "--quiet", *args,
                 "--stdin-filename", path, "-"],
                input=source.encode(), capture_output=True, timeout=RUFF_SECONDS, cwd=empty, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuffError(type(exc).__name__) from None
    if done.returncode not in (0, 1):  # 1: violations were found
        raise RuffError((done.stderr.decode(errors="replace").strip() or f"exit code {done.returncode}")[:200])
    return done.stdout.decode()


def violations(source: str, path: str, codes: list[str]) -> Counter[str]:
    """Violations of `codes` per rule, plus every pyflakes one: a fix must not add an undefined name."""
    found = json.loads(_ruff(source, path, "--output-format", "json", "--select", ",".join(["F", "E9", *codes])))
    return Counter(v["code"] or "syntax-error" for v in found)


def _apply(lines: list[str], suggestions: list[Suggestion]) -> str:
    out = list(lines)
    for s in sorted(suggestions, key=lambda s: s.start, reverse=True):
        out[s.start - 1:s.end] = s.lines
    return "\n".join(out)


def _suggestable(s: Suggestion, lines: list[str], diff: FileDiff) -> bool:
    """Every replaced line is in one hunk, and the diff shows the same text as the file."""
    wanted = range(s.start, s.end + 1)
    for hunk in diff.hunks:
        shown = {ln.new: ln.text for ln in hunk.lines if ln.new is not None}
        if all(shown.get(n) == lines[n - 1] for n in wanted):
            return True
    return False


def fix_file(source: str, diff: FileDiff, codes: list[str], secrets: set[str]) -> list[Suggestion]:
    lines = source.split("\n")  # like the diff mapper: no other character ends a line
    fixed = _ruff(source, diff.path, "--fix-only", "--select", ",".join(codes)).split("\n")
    before = violations(source, diff.path, codes)
    kept: list[Suggestion] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, lines, fixed, autojunk=False).get_opcodes():
        if tag not in ("replace", "delete"):  # a pure insertion replaces no line a suggestion could anchor to
            continue
        s = Suggestion(diff.path, i1 + 1, i2, fixed[j1:j2])
        text = "\n".join(s.lines)
        if not _suggestable(s, lines, diff) or mask_secrets(text, secrets) != text:
            continue
        after = violations(_apply(lines, [s]), diff.path, codes)
        if after - before or after.total() >= before.total():
            continue
        kept.append(s)
    return kept


def find_fixes(reader: GitHubReader, pr: PRSnapshot, reported: list[LintViolation], protected: list[str],
               cap: int) -> LintFix:
    """`reported` is used for paths and codes only: CI lints the merge commit, so its line numbers can differ."""
    result = LintFix()
    secrets = SecretMaskingFilter.known() | secret_values_in(
        [pr.diff, pr.body, *(f.patch for f in pr.files), *(c.message for c in pr.commits)])
    changed = {f.filename: f for f in pr.files}
    by_path: dict[str, Counter[str]] = {}
    for v in reported:
        by_path.setdefault(v.path.removeprefix("./"), Counter())[v.code] += 1
    for index, (path, codes) in enumerate(by_path.items()):
        result.left += codes
        fixable = sorted(c for c in codes if RULE.fullmatch(c))
        file = changed.get(path)
        if index >= MAX_FILES or not fixable or file is None or not path.endswith(".py") or matches_any(path, protected):
            continue
        source = reader.get_file(path, pr.head_sha)
        if source is None or "\r" in source or len(source) > MAX_FILE_CHARS:
            continue
        room = cap - len(result.suggestions)
        try:
            kept = fix_file(source, map_file(path, file.status, file.patch, file.previous_filename), fixable,
                            secrets)[:room]
            if not kept:
                continue
            removed = violations(source, path, fixable) - violations(_apply(source.split("\n"), kept), path, fixable)
        except RuffError as exc:
            result.notes.append(f"no lint fix for {path}: ruff failed ({exc})")
            continue
        result.suggestions += kept
        result.fixed += removed
        result.left -= removed
    return result


def _comment(s: Suggestion) -> dict[str, Any]:
    text = "\n".join(s.lines)
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    block = [f"{fence}suggestion", *s.lines, fence]
    comment = {"path": s.path, "line": s.end, "side": "RIGHT",
               "body": "\n".join(["Ruff's safe fix" + (" (removes this):" if not s.lines else ":"), "", *block])}
    return comment if s.start == s.end else {**comment, "start_line": s.start, "start_side": "RIGHT"}


def _codes(counts: Counter[str]) -> str:
    return ", ".join(f"`{code}`" + (f" ×{n}" if n > 1 else "") for code, n in sorted(counts.items()))


def render_review(pr: PRSnapshot, fix: LintFix) -> dict[str, Any]:
    body = [LINT_FIX_MARKER.format(sha=pr.head_sha), "### Shipyard lint fix", "",
            f"- **Fixed by the suggestions:** {_codes(fix.fixed)}"]
    if fix.left:
        body.append(f"- **Still to fix by hand:** {_codes(fix.left)}. CI stays red until these are fixed too")
    body += ["", "Use **Commit suggestion** to accept one. Shipyard never pushes to your branch.", "",
             "_The fixes come from Ruff, which marks them as safe. No model wrote them._"]
    return {"commit_id": pr.head_sha, "event": "COMMENT", "body": "\n".join(body),
            "comments": [_comment(s) for s in fix.suggestions]}


def propose_lint_fix(reader: GitHubReader, pr: PRSnapshot, raw_policy: Any,
                     reported: list[LintViolation]) -> tuple[ProposedAction | None, list[str]]:
    """The suggestions review, if there is anything safe to suggest, and notes. Never raises: triage goes on without."""
    policy = load_policy(raw_policy).policy
    if policy is None or "submit_review" not in policy.actions.allowed or not reported:
        return None, []
    try:
        fix = find_fixes(reader, pr, reported, [*policy.merge.protected_paths, *policy.review.skip_paths],
                         policy.review.max_inline_comments)
    except Exception as exc:  # noqa: BLE001 - e.g. a GitHub read error; the fix is an extra, the triage is not
        log.warning("lint fix skipped: %s", type(exc).__name__)
        return None, [f"no lint fix suggested ({type(exc).__name__})"]
    if not fix.suggestions:
        return None, [*fix.notes, "no lint fix suggested: none is safe and inside the diff"]
    return ProposedAction(action="submit_review", kind="lint_fix", review=render_review(pr, fix),
                          reason=f"suggest {len(fix.suggestions)} safe lint fix(es)"), fix.notes
