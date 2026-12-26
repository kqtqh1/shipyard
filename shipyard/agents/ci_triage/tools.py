"""Read-only tools for the CI Triage agent.

Every tool reads; none writes. Outputs are capped and secret-masked before the model sees them, and
arguments come from the model, so they are validated as untrusted input.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from shipyard.github.errors import GitHubError
from shipyard.github.reader import GitHubReader
from shipyard.handler import ChangedFile
from shipyard.redact import mask_secrets

log = logging.getLogger(__name__)

MAX_TOOL_OUTPUT = 6_000
MAX_FILE_LINES = 120
MAX_SEARCH_RESULTS = 20
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
SAFE_PATH = re.compile(r"^[A-Za-z0-9_.\-/ ]{1,300}$")


def number_patch(patch: str) -> str:
    """Show a unified-diff patch with new-file line numbers, so the model never has to count."""
    out, new_line = [], None
    for line in patch.splitlines():
        if m := HUNK.match(line):
            new_line = int(m.group(1))
            out.append(line)
        elif new_line is None or line.startswith("\\"):
            continue
        elif line.startswith("+"):
            out.append(f"+ {new_line:>5} | {line[1:]}")
            new_line += 1
        elif line.startswith("-"):
            out.append(f"- {'':>5} | {line[1:]}")
        else:
            out.append(f"  {new_line:>5} | {line[1:]}")
            new_line += 1
    return "\n".join(out)


def _cap(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… (truncated, {len(text) - limit} more characters)"


def safe_repo_path(path: str) -> str | None:
    """The path if it is a plain relative repository path, else None (no '..', no absolute paths)."""
    path = path.strip()
    if not SAFE_PATH.match(path) or path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path


@dataclass
class TriageTools:
    reader: GitHubReader | None
    head_sha: str
    files: list[ChangedFile]
    log_lines: list[str]  # cleaned (and masked) full job log

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        clean = safe_repo_path(str(path))
        if clean is None:
            return "error: path must be a relative repository path without '..'"
        if self.reader is None:
            return "error: repository files are not available in this run"
        try:
            text = self.reader.get_file(clean, ref=self.head_sha)
        except GitHubError as exc:
            return f"error: could not read {clean}: {exc.status}"
        if text is None:
            return f"error: {clean} does not exist at {self.head_sha[:7]}"
        lines = text.splitlines()
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line or start + MAX_FILE_LINES - 1), start + MAX_FILE_LINES - 1)
        body = "\n".join(f"{n:>5} | {lines[n - 1]}" for n in range(start, end + 1))
        return f"{clean} lines {start}-{end} of {len(lines)} at {self.head_sha[:7]}\n{body}"

    def read_pr_patch(self, filename: str) -> str:
        for f in self.files:
            if f.filename == filename:
                if f.patch is None:
                    return f"{filename}: {f.status}, no patch available (binary or too large)"
                return f"{filename} ({f.status}, +{f.additions}/-{f.deletions})\n{number_patch(f.patch)}"
        changed = ", ".join(f.filename for f in self.files) or "none"
        return f"{filename} is not changed by this PR. Changed files: {changed}"

    def search_log(self, query: str) -> str:
        """Case-insensitive substring search (not regex, so a model cannot trigger catastrophic backtracking)."""
        needle = str(query).strip().lower()
        if not needle:
            return "error: empty query"
        hits = [f"{n:>5}: {line}" for n, line in enumerate(self.log_lines, 1) if needle in line.lower()]
        if not hits:
            return f"no log lines contain {query!r}"
        extra = f"\n… {len(hits) - MAX_SEARCH_RESULTS} more matches" if len(hits) > MAX_SEARCH_RESULTS else ""
        return "\n".join(hits[:MAX_SEARCH_RESULTS]) + extra

    def call(self, name: str, raw_arguments: str) -> str:
        """Run one tool call from the model. Never raises: errors go back to the model as text."""
        handlers: dict[str, Callable[..., str]] = {
            "read_file": self.read_file,
            "read_pr_patch": self.read_pr_patch,
            "search_log": self.search_log,
        }
        if name not in handlers:
            return f"error: unknown tool {name!r}"
        try:
            arguments = json.loads(raw_arguments or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be an object")
            output = handlers[name](**arguments)
        except (ValueError, TypeError) as exc:
            return f"error: bad arguments for {name}: {exc}"
        except Exception as exc:  # e.g. an httpx timeout: report to the model, never abort the triage
            log.warning("triage tool %s failed: %s", name, type(exc).__name__)
            return f"error: {name} failed ({type(exc).__name__}); continue without it"
        return _cap(mask_secrets(output))


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read lines of a repository file at the PR's head commit.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path, e.g. src/app/fees.py"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_pr_patch",
            "description": "Show this PR's diff for one changed file, with new-file line numbers.",
            "parameters": {
                "type": "object",
                "properties": {"filename": {"type": "string"}},
                "required": ["filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_log",
            "description": "Find lines in the FULL job log (all steps) containing a text, case-insensitive.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
]
