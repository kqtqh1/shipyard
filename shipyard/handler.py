"""`handle_event()`: the single entry point shared by the CLI, replay and the webhook server.

It normalizes the event and gathers everything later steps decide on, using read-only GitHub calls
only: the PR snapshot, CI runs for the head SHA (failed jobs, first failed step, job log) and the
policy and labels from the default branch. When a supervisor is passed in, it gets that context and
decides which agents run (see shipyard/graph/). Agents only return proposed actions. Nothing here
writes to GitHub: only the supervisor's executor does, and only when it was built live.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Literal

from pydantic import BaseModel

from shipyard import tracing
from shipyard.config import Settings
from shipyard.events.models import NormalizedEvent
from shipyard.events.normalize import Ignored, normalize
from shipyard.github.errors import GitHubError
from shipyard.github.reader import GitHubReader

log = logging.getLogger(__name__)

POLICY_PATH = ".shipyard/policy.yaml"
LABELS_PATH = ".shipyard/labels.yml"
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
REVIEW_MARKER = "<!-- shipyard:review sha={sha} -->"  # in every review body; one review per head SHA
LINT_FIX_MARKER = "<!-- shipyard:lint-fix sha={sha} -->"  # in the lint suggestions review, which is not the PR's review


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
    head_repo: str | None = None  # owner/name the head branch lives in (a fork's, for fork PRs)
    additions: int
    deletions: int
    changed_files: int | None = None  # GitHub's count, to tell whether `files` is complete
    merged: bool = False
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
    workflow_id: int | None = None
    head_sha: str | None = None
    created_at: str | None = None
    jobs_fetched: bool = False  # failed_jobs is only meaningful when True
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
    policy: Any  # parsed policy.yaml from the default branch, unvalidated (see shipyard.policy.load_policy)
    labels: Any  # parsed labels.yml from the default branch, unvalidated
    policy_error: str | None = None  # policy.yaml could not be read or parsed: every write but comments is blocked
    labels_error: str | None = None
    dry_run: bool
    outcome: Any = None  # SupervisorResult (typed loosely to keep the graph out of this module)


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
    supervisor: Callable[[EventContext], Any] | None = None,
) -> HandleResult:
    action = payload.get("action")
    with tracing.event_trace(f"{event_name}.{action}" if action else event_name, {
        "event": event_name, "action": action, "delivery_id": delivery_id, "repo": settings.target_repo,
        "mode": "dry_run" if dry_run else "live",
    }) as span:
        result = _handle_event(event_name, payload, delivery_id, settings=settings, reader=reader, dry_run=dry_run,
                               supervisor=supervisor)
        tracing.record_event(span, result)
        return result


def _handle_event(
    event_name: str,
    payload: dict[str, Any],
    delivery_id: str,
    *,
    settings: Settings,
    reader: GitHubReader,
    dry_run: bool,
    supervisor: Callable[[EventContext], Any] | None,
) -> HandleResult:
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
    if pr.draft and normalized.action != "closed":  # normalize() filters pull_request drafts; CI events reach here too
        log.info("ignored delivery %s: PR #%s is a draft", delivery_id, pr.number)
        return HandleResult(status="ignored", reason="draft pull request", delivery_id=delivery_id)
    stale = pr.head_sha != normalized.head_sha
    if stale:
        log.warning("PR #%s head moved %s -> %s", pr.number, normalized.head_sha[:7], pr.head_sha[:7])

    # Every run on the SHA, so CI status covers all workflows. Jobs and logs are fetched for failed
    # runs; on a CI event only for the run the event is about.
    ci_runs: list[CIRun] = []
    if normalized.kind == "workflow_run":
        event_run = reader.get_workflow_run(normalized.run_id, normalized.run_attempt)
        ci_runs.append(fetch_ci_run(reader, event_run))
        others = [r for r in reader.list_workflow_runs(normalized.head_sha)
                  if (r["id"], r.get("run_attempt", 1)) != (normalized.run_id, normalized.run_attempt)]
        ci_runs += [fetch_ci_run(reader, run, with_jobs=False) for run in others]
    else:
        ci_runs = [fetch_ci_run(reader, run) for run in reader.list_workflow_runs(normalized.head_sha)]

    policy, policy_error = read_main_yaml(reader, POLICY_PATH)
    labels, labels_error = read_main_yaml(reader, LABELS_PATH)
    if policy is None or labels is None:
        log.warning("%s or %s missing or unreadable on %s", POLICY_PATH, LABELS_PATH, reader.default_branch)

    context = EventContext(
        event=normalized, pr=pr, stale=stale, ci_runs=ci_runs, policy=policy, labels=labels,
        policy_error=policy_error, labels_error=labels_error, dry_run=dry_run,
    )
    if supervisor is not None:
        context.outcome = supervisor(context)
    log.info("%s: processed PR #%s @ %s", "dry-run" if dry_run else "live", pr.number, normalized.head_sha[:7])
    return HandleResult(status="processed", delivery_id=delivery_id, context=context)


def read_main_yaml(reader: GitHubReader, path: str) -> tuple[Any, str | None]:
    """(parsed YAML, error) from the default branch: never the PR's own copy. Errors fail closed later."""
    try:
        return reader.get_yaml(path), None
    except GitHubError as exc:
        return None, f"{path} on {reader.default_branch} could not be read ({exc})"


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
        head_repo=(pull["head"].get("repo") or {}).get("full_name"),
        additions=pull.get("additions", 0),
        deletions=pull.get("deletions", 0),
        changed_files=pull.get("changed_files"),
        merged=bool(pull.get("merged")),
        files=[ChangedFile.model_validate(f) for f in files],
        commits=[Commit(sha=c["sha"], message=c["commit"]["message"]) for c in commits],
        diff=reader.get_pull_diff(number),
    )


def fetch_ci_run(reader: GitHubReader, run: dict[str, Any], *, with_jobs: bool = True) -> CIRun:
    ci_run = CIRun(
        id=run["id"],
        name=run.get("name"),
        workflow_id=run.get("workflow_id"),
        head_sha=run.get("head_sha"),
        created_at=run.get("created_at"),
        event=run.get("event"),
        status=run.get("status"),
        conclusion=run.get("conclusion"),
        run_attempt=run.get("run_attempt", 1),
        html_url=run.get("html_url"),
    )
    if ci_run.conclusion not in FAILED_CONCLUSIONS or not with_jobs:
        return ci_run
    ci_run.jobs_fetched = True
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
