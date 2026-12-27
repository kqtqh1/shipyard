"""Facts the policy engine decides on. They come from GitHub and deterministic code, never from model prose.

| Fact | Source |
|---|---|
| head SHA, PR state, changed files, line counts | GitHub pull request (fetched again before every write) |
| CI state of the head SHA | GitHub workflow runs for that SHA |
| re-run attempts | GitHub workflow runs (`run_attempt`) |
| injection report | `scan_pull_request` over the live title, description, commits and added lines |
| review verdict, reviewed SHA | the stored review (its verdict is computed by code from severities) |
| triage category per job | the stored triage result for the run's latest attempt |
| known labels | `labels.yml` on `main` |

A model can only make the injection fact *stricter*: hits the review model reported are added to the
deterministic scan, never subtracted from it.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from shipyard.agents.pr_review.diff_mapper import map_file
from shipyard.graph.ci import CIState, ci_status
from shipyard.handler import PRSnapshot
from shipyard.security.injection import InjectionHit, InjectionReport, scan_pull_request


class FileFact(BaseModel):
    path: str
    previous_path: str | None = None  # renames: the old path counts for protected/allowed paths too
    additions: int = 0
    deletions: int = 0

    @property
    def paths(self) -> list[str]:
        return [p for p in (self.path, self.previous_path) if p]


class RunFact(BaseModel):
    run_id: int
    attempt: int  # latest attempt on GitHub
    workflow: str | None = None
    status: str | None = None
    conclusion: str | None = None
    failed_job_ids: list[int] | None = None  # failed jobs of the latest attempt; None: not fetched


class TriageFact(BaseModel):
    run_id: int
    attempt: int
    job_id: int
    category: str
    confidence: float
    acted: bool  # False when below min_confidence_to_act or the policy was unusable


class Facts(BaseModel):
    repo: str
    pr: int
    pr_state: str  # "open" or "closed"
    merged: bool = False
    head_sha: str
    files: list[FileFact]
    files_complete: bool  # the file list GitHub returned covers every changed file of the PR
    changed_lines: int  # additions + deletions
    ci_state: CIState
    ci_runs: list[dict[str, Any]] = []  # latest run per workflow: {workflow, run_id, attempt, status, conclusion}
    runs: dict[int, RunFact] = {}
    injection_suspected: bool
    injection_where: list[str] = []
    reviewed_sha: str | None = None
    review_revision: int | None = None
    review_verdict: str | None = None
    review_complete: bool = False
    triage: list[TriageFact] = []
    known_labels: frozenset[str] | None = None  # None: labels.yml missing or invalid
    labels_problem: str | None = None


def injection_report(pr: PRSnapshot, stored_review: dict[str, Any] | None) -> InjectionReport:
    files = [map_file(f.filename, f.status, f.patch, f.previous_filename) for f in pr.files]
    report = scan_pull_request(pr.title, pr.body, [(c.sha, c.message) for c in pr.commits], files)
    if stored_review is not None:
        for hit in stored_review["result"]["injection"]["hits"]:
            if hit["source"] == "model":
                report.add(InjectionHit.model_validate(hit))
    return report


def run_rows(runs: list[dict[str, Any]], head_sha: str) -> list[dict[str, Any]]:
    """GitHub workflow-run objects as `ci_status` rows, for the head SHA only."""
    return [{"run_id": r["id"], "attempt": r.get("run_attempt", 1), "workflow_id": r.get("workflow_id"),
             "workflow": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion"),
             "created_at": r.get("created_at")}
            for r in runs if r.get("head_sha", head_sha) == head_sha]


def build_facts(
    *,
    repo: str,
    pr: PRSnapshot,
    ci_rows: list[dict[str, Any]],
    stored_review: dict[str, Any] | None,
    stored_triage: list[dict[str, Any]],
    known_labels: frozenset[str] | None,
    labels_problem: str | None = None,
    failed_jobs: dict[int, list[int]] | None = None,
) -> Facts:
    """`pr` and `ci_rows` must be fresh from GitHub; `ci_rows` are `ci_status` rows for `pr.head_sha`.
    `failed_jobs` maps a run ID to the IDs of its failed jobs (latest attempt), where they were fetched."""
    failed_jobs = failed_jobs or {}
    ci = ci_status(pr.head_sha, ci_rows)
    latest: dict[int, dict[str, Any]] = {}
    for row in ci_rows:
        if row["run_id"] not in latest or row["attempt"] > latest[row["run_id"]]["attempt"]:
            latest[row["run_id"]] = row
    runs = {run_id: RunFact(run_id=run_id, attempt=r["attempt"], workflow=r["workflow"], status=r["status"],
                            conclusion=r["conclusion"], failed_job_ids=failed_jobs.get(run_id))
            for run_id, r in latest.items()}
    injection = injection_report(pr, stored_review)
    expected_files = pr.changed_files if pr.changed_files is not None else len(pr.files)
    return Facts(
        repo=repo, pr=pr.number, pr_state=pr.state, merged=pr.merged, head_sha=pr.head_sha,
        files=[FileFact(path=f.filename, previous_path=f.previous_filename, additions=f.additions,
                        deletions=f.deletions) for f in pr.files],
        files_complete=len(pr.files) == expected_files,
        changed_lines=pr.additions + pr.deletions,
        ci_state=ci.state, ci_runs=[w.model_dump() for w in ci.workflows], runs=runs,
        injection_suspected=injection.suspected, injection_where=sorted({h.where for h in injection.hits}),
        reviewed_sha=stored_review["head_sha"] if stored_review else None,
        review_revision=stored_review["revision"] if stored_review else None,
        review_verdict=stored_review["result"]["verdict"] if stored_review else None,
        review_complete=bool(stored_review and stored_review["complete"]),
        triage=[TriageFact(run_id=t["run_id"], attempt=t["run_attempt"], job_id=t["job_id"], category=t["category"],
                           confidence=t["confidence"], acted=t["acted"]) for t in stored_triage],
        known_labels=known_labels, labels_problem=labels_problem,
    )
