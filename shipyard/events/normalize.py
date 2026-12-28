"""Turn a raw webhook payload into a `NormalizedEvent`, or decide to ignore it.

Works offline: resolving a PR by head SHA (for `workflow_run` events without a PR reference) is
done later by `handle_event`, which has a GitHub client.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shipyard.events.models import NormalizedEvent, PullRequestEvent, WorkflowRunEvent
from shipyard.events.recorder import load_recording

PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review", "closed"}  # closed: recorded only
RUN_ACTIONS = {"completed"}


@dataclass(frozen=True)
class Ignored:
    reason: str


def load_event_file(path: Path) -> tuple[str, dict[str, Any]]:
    """Read a recording (see recorder.py) or a bare payload such as a kit sample: (event_name, payload)."""
    recording = load_recording(path)
    return recording.event, recording.payload


def normalize(
    event_name: str,
    payload: dict[str, Any],
    delivery_id: str,
    *,
    target_repo: str,
    bot_login: str | None = None,
) -> NormalizedEvent | Ignored:
    """Validate and normalize. Raises pydantic.ValidationError for malformed payloads."""
    if event_name == "pull_request":
        return _normalize_pull_request(PullRequestEvent.model_validate(payload), delivery_id, target_repo, bot_login)
    if event_name == "workflow_run":
        return _normalize_workflow_run(WorkflowRunEvent.model_validate(payload), delivery_id, target_repo, bot_login)
    return Ignored(f"unsupported event type {event_name!r}")


def _common_ignore(repo: str, target_repo: str) -> Ignored | None:
    if repo.lower() != target_repo.lower():
        return Ignored(f"repository {repo} is not the configured target")
    return None


def _normalize_pull_request(
    event: PullRequestEvent, delivery_id: str, target_repo: str, bot_login: str | None
) -> NormalizedEvent | Ignored:
    if ignored := _common_ignore(event.repository.full_name, target_repo):
        return ignored
    # A close is taken even from the bot (its own merge): it only records state and can't loop.
    closed = event.action == "closed"
    if not closed and bot_login and event.sender.login.lower() == bot_login.lower():
        return Ignored("event caused by Shipyard itself")
    if event.action not in PR_ACTIONS:
        return Ignored(f"pull_request action {event.action!r} is not handled")
    pr = event.pull_request
    if pr.draft and not closed:
        return Ignored("draft pull request")
    head_sha = pr.head.sha or event.after
    if not head_sha:
        return Ignored("pull_request payload has no head SHA")
    return NormalizedEvent(
        delivery_id=delivery_id,
        kind="pull_request",
        action=event.action,
        repo=event.repository.full_name,
        pr_number=pr.number,
        head_sha=head_sha,
        before_sha=event.before if event.action == "synchronize" else None,
        sender=event.sender.login,
        installation_id=event.installation.id if event.installation else None,
    )


def _normalize_workflow_run(
    event: WorkflowRunEvent, delivery_id: str, target_repo: str, bot_login: str | None
) -> NormalizedEvent | Ignored:
    # Not filtered by sender: when Shipyard re-runs a flaky job, the run's completion is sent by
    # Shipyard's bot, and it carries the re-run's outcome. It can't loop: a run is re-run at most once
    # (RERUN-LIMIT), and Shipyard's other writes (comments, labels, reviews, merges) don't start a
    # workflow_run on the PR's head.
    if ignored := _common_ignore(event.repository.full_name, target_repo):
        return ignored
    if event.action not in RUN_ACTIONS:
        return Ignored(f"workflow_run action {event.action!r} is not handled")
    run = event.workflow_run
    # pull_requests is empty for fork PRs, and can list PRs of other repositories that share the head
    # branch. Keep only PRs on the target; with none, handle_event looks the PR up by head SHA.
    pr_number = next((p.number for p in run.pull_requests if p.targets(target_repo)), None)
    return NormalizedEvent(
        delivery_id=delivery_id,
        kind="workflow_run",
        action=event.action,
        repo=event.repository.full_name,
        pr_number=pr_number,
        head_sha=run.head_sha,
        sender=event.sender.login,
        installation_id=event.installation.id if event.installation else None,
        run_id=run.id,
        run_attempt=run.run_attempt,
        conclusion=run.conclusion,
        workflow_name=run.name,
    )
