"""`handle_event()`: the single entry point shared by the CLI, replay and (later) the webhook server.

It normalizes the event and gathers everything later steps decide on, using read-only GitHub calls
only: the PR snapshot, CI runs for the head SHA (failed jobs, first failed step, job log) and the
policy and labels from the default branch. When a triage agent is passed in, every failed job is
triaged; when a review agent is passed in, the PR head is reviewed once, after triage, so code-bug
handoffs reach the reviewer. Agents only return proposed actions. Nothing here writes to GitHub.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Literal

from pydantic import BaseModel

from shipyard.config import Settings
from shipyard.events.models import NormalizedEvent
from shipyard.events.normalize import Ignored, normalize
from shipyard.github.reader import GitHubReader

log = logging.getLogger(__name__)

POLICY_PATH = ".shipyard/policy.yaml"
LABELS_PATH = ".shipyard/labels.yml"
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
REVIEW_MARKER = "<!-- shipyard:review sha={sha} -->"  # in every review body; one review per head SHA


class ChangedFile(BaseModel):
    filename: str
    status: str
    additions: int
    deletions: int
    previous_filename: str | None = None
    patch: str | None = None  # None for binary or very large files


class Commit(BaseModel):
    sha: str
    message: str


class PRSnapshot(BaseModel):
    number: int
    title: str
    body: str | None
    author: str
    state: str
    draft: bool
    html_url: str
    base_ref: str
    head_ref: str
    head_sha: str
    additions: int
    deletions: int
    files: list[ChangedFile]
    commits: list[Commit]
    diff: str | None


class FailedJob(BaseModel):
    id: int
    name: str
    conclusion: str | None
    html_url: str | None
    failed_step: str | None
    failed_step_number: int | None
    log: str | None = None


class CIRun(BaseModel):
    id: int
    name: str | None
    event: str | None
    status: str | None
    conclusion: str | None
    run_attempt: int
    html_url: str | None
    failed_jobs: list[FailedJob] = []


class EventContext(BaseModel):
    event: NormalizedEvent
    pr: PRSnapshot
    stale: bool  # the PR has moved past the event's head SHA
    ci_runs: list[CIRun]
    policy: dict[str, Any] | None
    labels: list[dict[str, Any]] | None
    dry_run: bool
    triage: list[Any] = []  # TriageResult per failed job (typed loosely to keep agents out of this module)
    review: Any = None  # ReviewResult for the PR head
    review_skipped: str | None = None


class HandleResult(BaseModel):
    status: Literal["processed", "ignored"]
    reason: str | None = None
    delivery_id: str
    context: EventContext | None = None


def handle_event(
    event_name: str,
    payload: dict[str, Any],
    delivery_id: str,
    *,
    settings: Settings,
    reader: GitHubReader,
    dry_run: bool = True,
    triage: Callable[..., Any] | None = None,
    triage_max_jobs: int = 3,
    review: Callable[..., Any] | None = None,
) -> HandleResult:
    if not dry_run:
        raise ValueError("live mode is not available yet: Shipyard only runs with dry_run=True")

    normalized = normalize(
        event_name, payload, delivery_id, target_repo=settings.target_repo, bot_login=settings.bot_login
    )
    if isinstance(normalized, Ignored):
        log.info("ignored delivery %s: %s", delivery_id, normalized.reason)
        return HandleResult(status="ignored", reason=normalized.reason, delivery_id=delivery_id)

    if normalized.pr_number is None:
        pulls = reader.find_pulls_for_sha(normalized.head_sha)
        if not pulls:
            reason = f"no open pull request has head {normalized.head_sha[:7]}"
            log.info("ignored delivery %s: %s", delivery_id, reason)
            return HandleResult(status="ignored", reason=reason, delivery_id=delivery_id)
        normalized = normalized.model_copy(update={"pr_number": pulls[0]["number"]})
        log.info("resolved PR #%s from head SHA %s", normalized.pr_number, normalized.head_sha[:7])

    pr = fetch_pr_snapshot(reader, normalized.pr_number)
    if pr.draft:  # pull_request events are filtered in normalize(); CI events reach here for drafts too
        log.info("ignored delivery %s: PR #%s is a draft", delivery_id, pr.number)
        return HandleResult(status="ignored", reason="draft pull request", delivery_id=delivery_id)
    stale = pr.head_sha != normalized.head_sha
    if stale:
        log.warning("PR #%s head moved %s -> %s", pr.number, normalized.head_sha[:7], pr.head_sha[:7])

    if normalized.kind == "workflow_run":
        runs = [reader.get_workflow_run(normalized.run_id, normalized.run_attempt)]
    else:
        runs = reader.list_workflow_runs(normalized.head_sha)
    ci_runs = [fetch_ci_run(reader, run) for run in runs]

    policy = reader.get_yaml(POLICY_PATH)
    labels = reader.get_yaml(LABELS_PATH)
    if policy is None or labels is None:
        log.warning("%s or %s missing on %s", POLICY_PATH, LABELS_PATH, reader.default_branch)

    context = EventContext(
        event=normalized, pr=pr, stale=stale, ci_runs=ci_runs, policy=policy, labels=labels, dry_run=dry_run
    )
    if triage is not None and stale:
        log.info("PR #%s: skipped triage, the event's commit %s is no longer the PR head",
                 pr.number, normalized.head_sha[:7])
    elif triage is not None:
        for run in ci_runs:
            jobs = run.failed_jobs
            if not jobs and run.conclusion in FAILED_CONCLUSIONS:
                # e.g. startup_failure from an invalid workflow file: no job ran, so there is no log.
                jobs = [FailedJob(id=0, name="(no job ran)", conclusion=run.conclusion, html_url=run.html_url,
                                  failed_step=None, failed_step_number=None, log=None)]
            for job in jobs[:triage_max_jobs]:
                context.triage.append(triage(job, run, pr, policy, labels))
            if len(run.failed_jobs) > triage_max_jobs:
                log.warning("run %s: triaged %d of %d failed jobs", run.id, triage_max_jobs, len(run.failed_jobs))
    if review is not None:
        context.review_skipped = review_skip_reason(reader, normalized, pr, stale, settings.bot_login)
        if context.review_skipped:
            log.info("PR #%s: skipped review: %s", pr.number, context.review_skipped)
        else:
            handoffs = [t.handoff for t in context.triage if getattr(t, "handoff", None)]
            context.review = review(pr, policy, labels, handoffs)
    log.info("dry-run: gathered context for PR #%s @ %s; no GitHub writes", pr.number, normalized.head_sha[:7])
    return HandleResult(status="processed", delivery_id=delivery_id, context=context)


def review_skip_reason(
    reader: GitHubReader, event: NormalizedEvent, pr: PRSnapshot, stale: bool, bot_login: str | None
) -> str | None:
    """Review each head SHA once: on pull_request events, and not when this App already reviewed it."""
    if stale:
        return f"the event's commit {event.head_sha[:7]} is no longer the PR head"
    if event.kind != "pull_request":
        return "reviews run on pull_request events; CI events only triage"
    if not bot_login:
        log.warning("GITHUB_APP_SLUG is not set: cannot tell whether this App already reviewed %s", pr.head_sha[:7])
    marker = REVIEW_MARKER.format(sha=pr.head_sha)
    for existing in reader.list_pull_reviews(pr.number):
        # Only this App's own reviews count: a marker in someone else's review must not suppress ours.
        if (bot_login and (existing.get("user") or {}).get("login") == bot_login
                and existing.get("commit_id") == pr.head_sha and marker in (existing.get("body") or "")):
            return f"this App already reviewed {pr.head_sha[:7]}"
    return None


def fetch_pr_snapshot(reader: GitHubReader, number: int) -> PRSnapshot:
    pull = reader.get_pull(number)
    files = reader.list_pull_files(number)
    commits = reader.list_pull_commits(number)
    return PRSnapshot(
        number=pull["number"],
        title=pull["title"],
        body=pull.get("body"),
        author=pull["user"]["login"],
        state=pull["state"],
        draft=pull.get("draft", False),
        html_url=pull["html_url"],
        base_ref=pull["base"]["ref"],
        head_ref=pull["head"]["ref"],
        head_sha=pull["head"]["sha"],
        additions=pull.get("additions", 0),
        deletions=pull.get("deletions", 0),
        files=[ChangedFile.model_validate(f) for f in files],
        commits=[Commit(sha=c["sha"], message=c["commit"]["message"]) for c in commits],
        diff=reader.get_pull_diff(number),
    )


def fetch_ci_run(reader: GitHubReader, run: dict[str, Any]) -> CIRun:
    ci_run = CIRun(
        id=run["id"],
        name=run.get("name"),
        event=run.get("event"),
        status=run.get("status"),
        conclusion=run.get("conclusion"),
        run_attempt=run.get("run_attempt", 1),
        html_url=run.get("html_url"),
    )
    if ci_run.conclusion not in FAILED_CONCLUSIONS:
        return ci_run
    for job in reader.list_run_jobs(ci_run.id, ci_run.run_attempt):
        if job.get("conclusion") not in FAILED_CONCLUSIONS:
            continue
        failed_steps = sorted(
            (s for s in job.get("steps") or [] if s.get("conclusion") in FAILED_CONCLUSIONS),
            key=lambda s: s["number"],
        )
        first = failed_steps[0] if failed_steps else None
        ci_run.failed_jobs.append(
            FailedJob(
                id=job["id"],
                name=job["name"],
                conclusion=job.get("conclusion"),
                html_url=job.get("html_url"),
                failed_step=first["name"] if first else None,
                failed_step_number=first["number"] if first else None,
                log=reader.get_job_log(job["id"]),
            )
        )
    return ci_run
