"""Deterministic review planning: diff maps, secret scan, injection scan, skip_paths and chunking.

Nothing here calls a model. The plan decides what the model sees (masked numbered diffs, in chunks
within a token budget) and records every file that is not reviewed, so the verdict can never be
`approve` for a PR that was only partly read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from shipyard.agents.common import is_test_path
from shipyard.agents.pr_review.diff_mapper import FileDiff, Hunk, map_file
from shipyard.agents.pr_review.policy import ReviewPolicy, load_review_policy
from shipyard.agents.pr_review.prompts import estimate_tokens
from shipyard.agents.pr_review.schemas import FileCoverage
from shipyard.globs import matches_any
from shipyard.handler import PRSnapshot
from shipyard.llm import ReviewLimits
from shipyard.redact import mask_secrets
from shipyard.security.injection import PROSE_SUFFIXES, InjectionReport, scan_pull_request
from shipyard.security.secrets import SecretHit, scan_file

CODE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".java", ".kt", ".rb", ".rs", ".php", ".cs", ".c",
                 ".cc", ".cpp", ".h", ".swift", ".scala", ".sql", ".sh", ".ps1"}


@dataclass
class Chunk:
    paths: list[str]
    diffs: list[tuple[str, str]]  # (path, masked numbered diff)
    tokens: int


@dataclass
class ReviewPlan:
    raw: dict[str, FileDiff]  # unmasked diffs: secrets and injection are scanned here
    masked: dict[str, FileDiff]  # what the model sees, and what its quoted code is matched against
    secrets: list[SecretHit]
    injection: InjectionReport
    rules: ReviewPolicy | None
    policy_problem: str | None
    coverage: dict[str, FileCoverage]
    chunks: list[Chunk]
    handoffs: list[dict[str, Any]]
    manifest: list[dict[str, Any]] = field(default_factory=list)

    @property
    def secret_values(self) -> set[str]:
        return {h.value for h in self.secrets}

    @property
    def secret_notes(self) -> list[str]:
        return [f"{h.path}:{h.line} {h.kind} {h.masked}" for h in self.secrets]

    def manifest_for(self, chunk: Chunk) -> list[dict[str, Any]]:
        return [{**entry, "in_this_part": entry["path"] in chunk.paths} for entry in self.manifest]


def file_priority(path: str) -> int:
    """Review order under a budget: code first, then config, then tests, then prose."""
    if path.lower().endswith(PROSE_SUFFIXES):
        return 3
    if is_test_path(path):
        return 2
    return 0 if PurePosixPath(path).suffix.lower() in CODE_SUFFIXES else 1


def _split_hunks(diff: FileDiff, chunk_tokens: int) -> tuple[list[list[Hunk]], int]:
    """Groups of hunks that each fit in a chunk, and how many single hunks were too big to send."""
    groups: list[list[Hunk]] = []
    current: list[Hunk] = []
    oversized = 0
    for hunk in diff.hunks:
        size = estimate_tokens(diff.render([hunk]))
        if size > chunk_tokens:
            oversized += 1
            continue
        if current and estimate_tokens(diff.render([*current, hunk])) > chunk_tokens:
            groups.append(current)
            current = []
        current.append(hunk)
    if current:
        groups.append(current)
    return groups, oversized


def plan_review(
    pr: PRSnapshot, policy: dict[str, Any] | None, limits: ReviewLimits, handoffs: list[Any]
) -> ReviewPlan:
    rules, problem = load_review_policy(policy)
    skip = rules.review.skip_paths if rules else []  # fail closed: without a valid policy nothing is skipped

    raw = {f.filename: map_file(f.filename, f.status, f.patch, f.previous_filename) for f in pr.files}
    scans = {path: scan_file(diff) for path, diff in raw.items()}  # every file, skipped or not
    masked = {path: scan.masked for path, scan in scans.items()}
    secrets = [hit for scan in scans.values() for hit in scan.hits]
    injection = scan_pull_request(pr.title, pr.body, [(c.sha, c.message) for c in pr.commits], list(raw.values()))

    coverage: dict[str, FileCoverage] = {}
    pieces: list[tuple[str, str, int]] = []  # (path, numbered diff, tokens), in review order
    for f in sorted(pr.files, key=lambda f: file_priority(f.filename)):
        path, diff = f.filename, masked[f.filename]
        if matches_any(path, skip):
            coverage[path] = FileCoverage(path=path, status="skipped_by_policy", detail="matches review.skip_paths")
            continue
        if not diff.has_patch:
            if f.status == "renamed" and f.additions == 0 and f.deletions == 0:
                coverage[path] = FileCoverage(path=path, status="reviewed", detail="renamed without content changes")
            else:
                coverage[path] = FileCoverage(path=path, status="no_patch",
                                              detail="GitHub returned no patch (binary or too large)")
            continue
        groups, oversized = _split_hunks(diff, limits.chunk_tokens)
        for group in groups:
            text = diff.render(group)
            pieces.append((path, text, estimate_tokens(text)))
        if oversized:
            coverage[path] = FileCoverage(path=path, status="partially_reviewed",
                                          detail=f"{oversized} hunk(s) larger than chunk_tokens were not sent")

    used, kept = 0, []
    for path, text, tokens in pieces:
        if used + tokens > limits.total_tokens:
            reviewed_part = any(p == path for p, _, _ in kept)
            coverage[path] = FileCoverage(
                path=path, status="partially_reviewed" if reviewed_part else "over_budget",
                detail="pr_review.total_tokens reached")
            continue
        used += tokens
        kept.append((path, text, tokens))
        coverage.setdefault(path, FileCoverage(path=path, status="reviewed"))

    chunks: list[Chunk] = []
    for path, text, tokens in kept:
        if not chunks or chunks[-1].tokens + tokens > limits.chunk_tokens:
            chunks.append(Chunk(paths=[], diffs=[], tokens=0))
        chunk = chunks[-1]
        if path not in chunk.paths:
            chunk.paths.append(path)
        chunk.diffs.append((path, text))
        chunk.tokens += tokens

    manifest = [{"path": f.filename, "status": f.status, "additions": f.additions, "deletions": f.deletions,
                 "is_test": is_test_path(f.filename), "review": coverage[f.filename].status} for f in pr.files]
    handoff_dicts = []
    for h in handoffs:
        data = h.model_dump() if hasattr(h, "model_dump") else dict(h)
        handoff_dicts.append({"file": data.get("file"), "line": data.get("line"),
                              "failing_test": data.get("failing_test"),
                              "error": mask_secrets(str(data.get("error") or ""))[:500]})
    return ReviewPlan(raw=raw, masked=masked, secrets=secrets, injection=injection, rules=rules,
                      policy_problem=problem, coverage=coverage, chunks=chunks, handoffs=handoff_dicts,
                      manifest=manifest)
