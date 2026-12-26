"""Deterministic CI log reducer. Runs before any LLM call.

1. Strip timestamps and ANSI colour codes.
2. Keep only the failed step's section: the step that contains the first `##[error]` line. API step
   names ("Run tests") rarely match log headers ("Run pytest -q"), so the error line is the anchor
   and the step name is only a fallback.
3. Inside that section keep the lines around error markers (pytest failures, tracebacks, resolver
   errors, lint rule codes, setup errors), and cap the result.
4. Extract signals (failing tests, lint codes, resolver lines, whether tests ran) as plain facts.
"""

from __future__ import annotations

import re

from pydantic import BaseModel

TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
# Real logs carry ESC sequences; copies that lost the ESC byte keep bare "[36;1m" codes.
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\[\d{1,3}(?:;\d{1,3})*m")
STEP_HEADER = re.compile(r"^##\[group\](Run |Post )")
ERROR_ANNOTATION = "##[error]"
MAX_LINE_CHARS = 1_000  # CI output is attacker-controlled: bound every regex below to short lines

MARKERS: dict[str, re.Pattern[str]] = {
    "error_annotation": re.compile(r"##\[error\]|^::error"),
    "pytest": re.compile(
        r"^(FAILED|ERROR) \S+|^E\s+\S|^>\s|^_{3,} .+ _{3,}$|^\S+\.py:\d+: \w+|"
        r"^=+ (FAILURES|ERRORS|short test summary info) =+|^=*\s*\d+ (failed|errors?)\b"
    ),
    "unittest": re.compile(r"^(FAIL|ERROR): \w+ \(|^Ran \d+ tests? in |^FAILED \((failures|errors)="),
    "traceback": re.compile(r"Traceback \(most recent call last\)|^\s+File \".+\", line \d+|^\w+(Error|Exception)\b:"),
    "dependency": re.compile(
        r"ResolutionImpossible|conflicting dependencies|The conflict is caused by|\bdepends on\b|"
        r"No matching distribution|Could not find a version|Cannot install|version solving failed|ERESOLVE|"
        r"requires .+ but .+ (is|was) installed|incompatible|"
        r"No solution found when resolving|we can conclude that|needs to be updated, but `--locked`"
    ),
    "lint": re.compile(
        r"^\S+:\d+:\d+: [A-Z]{1,4}\d{2,4}\b|^\s*\|?\s*\^+ [A-Z]{1,4}\d{2,4}$|^Found \d+ errors?\b|would reformat|"
        r"^[A-Z]{1,4}\d{3,4} (\[\*\] )?\S"  # ruff's default "full" format: code first, location on the next line
    ),
    "infra": re.compile(
        r"(?i)was not found|unable to resolve action|invalid workflow file|no space left|"
        r"the operation was canceled|timed out|permission denied|unrecognized named-value|"
        r"exit code \d+|command not found|no such file or directory|no version found|unable to find .*version"
    ),
    "error_line": re.compile(r"(?i)^(error|fatal)\b|\berror:"),
}

FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) (\S+?\.py)::(\S+)")
ERROR_LOCATION = re.compile(r"^(\S+\.py):(\d+): (\w+)")
LINT_VIOLATION = re.compile(r"^(\S+):(\d+):(\d+): ([A-Z]{1,4}\d{2,4})\b")
# ruff "full" format: "F401 [*] `os` imported but unused" then "  --> path/to/file.py:8:8"
LINT_HEADER = re.compile(r"^([A-Z]{1,4}\d{3,4}) (?:\[\*\] )?\S")
LINT_ARROW = re.compile(r"^-->\s*(\S+):(\d+):(\d+)")
LINT_CODE_IN_ANNOTATION = re.compile(r"\b([A-Z]{1,4}\d{3,4})\b")
# unittest: "FAIL: test_x (pkg.test_mod.TestCase.test_x)" on Python 3.11+, "(pkg.test_mod.TestCase)" before.
UNITTEST_FAILED = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)")
TESTS_RAN = re.compile(r"\b\d+ (passed|failed)\b|collected \d+ items?|^Ran \d+ tests? in ")


class LintViolation(BaseModel):
    path: str
    line: int
    code: str


class LogSignals(BaseModel):
    """Facts read from the failed step. Evidence for the model, never a classification by itself."""

    step_header: str | None = None
    error_annotations: list[str] = []
    failing_tests: list[str] = []  # "path::test_name"
    error_locations: list[str] = []  # "path:line: ErrorType"
    lint_violations: list[LintViolation] = []
    lint_codes: list[str] = []
    dependency_lines: list[str] = []
    tests_ran: bool = False
    markers_found: list[str] = []


class ReducedLog(BaseModel):
    text: str
    original_lines: int
    reduced_lines: int
    section: str | None  # header of the step the reducer kept, or None for the whole log
    truncated: bool
    signals: LogSignals


def clean_lines(raw: str) -> list[str]:
    lines = []
    for line in raw.splitlines():
        line = line[: MAX_LINE_CHARS * 2]  # bound the ANSI/timestamp pass too
        line = ANSI.sub("", TIMESTAMP.sub("", line)).rstrip()
        lines.append(line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + " …(line truncated)")
    return lines


def failed_section(lines: list[str], step_name: str | None = None) -> tuple[int, int, str | None]:
    """(start, end, header) of the failed step's lines."""
    headers = [i for i, line in enumerate(lines) if STEP_HEADER.match(line)]
    # The LAST error annotation outside a "Post" step: an earlier step may report errors and still
    # pass (continue-on-error), and the failing step's own annotations come right before the job ends.
    in_post = [False] * len(lines)
    current = False
    for i, line in enumerate(lines):
        if STEP_HEADER.match(line):
            current = line.startswith("##[group]Post ")
        in_post[i] = current
    errors = [i for i, line in enumerate(lines) if ERROR_ANNOTATION in line and not in_post[i]]
    anchor = errors[-1] if errors else None
    if anchor is None and step_name:
        wanted = step_name.lower().removeprefix("run ").strip()
        anchor = next((i for i in headers if wanted and wanted in lines[i].lower()), None)
    if anchor is None:
        # No error annotation and no matching header: the last non-"Post" step is the best guess.
        candidates = [i for i in headers if not lines[i].startswith("##[group]Post ")]
        if not candidates:
            return 0, len(lines), None
        anchor = candidates[-1]
    start = max((i for i in headers if i <= anchor), default=0)
    end = min((i for i in headers if i > anchor), default=len(lines))
    header = lines[start].removeprefix("##[group]") if start in headers else None
    return start, end, header


def extract_signals(section: list[str], header: str | None) -> LogSignals:
    signals = LogSignals(step_header=header)
    pending_code: str | None = None  # a ruff "full" header waiting for its "-->" location line
    for line in section:
        stripped = line.strip()
        if pending_code and (m := LINT_ARROW.match(stripped)):
            signals.lint_violations.append(LintViolation(path=m.group(1), line=int(m.group(2)), code=pending_code))
            signals.lint_codes.append(pending_code)
            pending_code = None
        elif m := LINT_HEADER.match(line):
            pending_code = m.group(1)
        if ERROR_ANNOTATION in line:
            signals.error_annotations.append(line.split(ERROR_ANNOTATION, 1)[1].strip())
            signals.lint_codes += LINT_CODE_IN_ANNOTATION.findall(line)
        if m := FAILED_TEST.match(stripped):
            signals.failing_tests.append(f"{m.group(1)}::{m.group(2)}")
        if m := UNITTEST_FAILED.match(stripped):
            name, test_id = m.groups()
            signals.failing_tests.append(test_id if test_id.endswith(f".{name}") else f"{test_id}.{name}")
        if m := ERROR_LOCATION.match(stripped):
            signals.error_locations.append(f"{m.group(1)}:{m.group(2)}: {m.group(3)}")
        if m := LINT_VIOLATION.match(stripped):
            signals.lint_violations.append(LintViolation(path=m.group(1), line=int(m.group(2)), code=m.group(4)))
            signals.lint_codes.append(m.group(4))
        if MARKERS["dependency"].search(line):
            signals.dependency_lines.append(stripped)
        if TESTS_RAN.search(stripped):
            signals.tests_ran = True
    signals.markers_found = sorted({name for name, rx in MARKERS.items() for line in section if rx.search(line)})
    signals.lint_codes = list(dict.fromkeys(signals.lint_codes))
    signals.failing_tests = list(dict.fromkeys(signals.failing_tests))
    signals.dependency_lines = signals.dependency_lines[:10]
    return signals


def _header_block_end(section: list[str], limit: int = 40) -> int:
    """Lines of the step's header group: the command and its inputs (e.g. `python-version: 3.1`).

    Actions such as setup-uv list 20+ inputs, so the limit is generous; an unclosed group keeps 2 lines.
    """
    end = next((i for i, line in enumerate(section[:limit]) if line.startswith("##[endgroup]")), None)
    return end + 1 if end is not None else min(2, len(section))


def reduce_log(
    raw: str,
    step_name: str | None = None,
    *,
    max_lines: int = 200,
    max_chars: int = 12_000,
    context: int = 3,
) -> ReducedLog:
    lines = clean_lines(raw)
    start, end, header = failed_section(lines, step_name)
    section = lines[start:end]
    signals = extract_signals(section, header)

    hits = [i for i, line in enumerate(section) if any(rx.search(line) for rx in MARKERS.values())]
    keep: set[int] = set(range(_header_block_end(section))) if header else set()
    for i in hits:
        keep.update(range(max(0, i - context), min(len(section), i + context + 1)))
    if not hits:
        keep.update(range(max(0, len(section) - max_lines), len(section)))  # no markers: keep the tail

    kept: list[str] = []
    previous = None
    for i in sorted(keep):
        if previous is not None and i != previous + 1:
            kept.append(f"… ({i - previous - 1} lines omitted)")
        kept.append(section[i])
        previous = i

    truncated = False
    if len(kept) > max_lines:
        half = max_lines // 2
        kept = kept[:half] + [f"… ({len(kept) - 2 * half} reduced lines omitted)"] + kept[-half:]
        truncated = True
    text = "\n".join(kept)
    if len(text) > max_chars:
        half = max_chars // 2
        text = text[:half] + f"\n… ({len(text) - 2 * half} characters omitted)\n" + text[-half:]
        truncated = True
    return ReducedLog(
        text=text,
        original_lines=len(lines),
        reduced_lines=text.count("\n") + 1 if text else 0,
        section=header,
        truncated=truncated,
        signals=signals,
    )
