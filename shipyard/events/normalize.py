"""Turn a raw webhook payload into a `NormalizedEvent`, or decide to ignore it.

Works offline: resolving a PR by head SHA (for `workflow_run` events without a PR reference) is
done later by `handle_event`, which has a GitHub client.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shipyard.events.models import NormalizedEvent, PullRequestEvent, WorkflowRunEvent

PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}
RUN_ACTIONS = {"completed"}


@dataclass(frozen=True)
class Ignored:
    reason: str


def infer_event_name(payload: dict[str, Any]) -> str | None:
    """Event name for a recorded payload saved without its X-GitHub-Event header."""
    if "workflow_run" in payload:
        return "workflow_run"
    if "pull_request" in payload:
        return "pull_request"
    return None


def load_event_file(path: Path) -> tuple[str, dict[str, Any]]:
    """Read a recorded payload (or a kit sample) and return (event_name, payload)."""
    payload = json.loads(Path(path).read_text())
    event_name = infer_event_name(payload)
    if event_name is None:
        raise ValueError(f"{path}: not a pull_request or workflow_run payload")
    return event_name, payload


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


def _common_ignore(repo: str, sender: str, target_repo: str, bot_login: str | None) -> Ignored | None:
    if repo.lower() != target_repo.lower():
        return Ignored(f"repository {repo} is not the configured target")
    if bot_login and sender.lower() == bot_login.lower():
        return Ignored("event caused by Shipyard itself")
    return None


def _normalize_pull_request(
    event: PullRequestEvent, delivery_id: str, target_repo: str, bot_login: str | None
) -> NormalizedEvent | Ignored:
    if ignored := _common_ignore(event.repository.full_name, event.sender.login, target_repo, bot_login):
        return ignored
    if event.action not in PR_ACTIONS:
        return Ignored(f"pull_request action {event.action!r} is not handled")
    pr = event.pull_request
    if pr.draft:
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
    if ignored := _common_ignore(event.repository.full_name, event.sender.login, target_repo, bot_login):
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
