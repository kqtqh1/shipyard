"""Pydantic schemas for the webhook payloads Shipyard consumes, and the normalized event record.

Payload models keep only the fields Shipyard reads and ignore the rest (`extra="ignore"`), so the
trimmed fixtures in `shipyard_kit/sample_events/` and full GitHub deliveries both validate.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SHA_PATTERN = r"^[0-9a-f]{40}$"


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Account(_Lenient):
    login: str
    type: str | None = None


class Repository(_Lenient):
    full_name: str
    default_branch: str | None = None
    private: bool | None = None


class Installation(_Lenient):
    id: int


class GitRef(_Lenient):
    ref: str
    sha: str | None = Field(default=None, pattern=SHA_PATTERN)
    repo: Repository | None = None


class PullRequest(_Lenient):
    number: int
    state: str | None = None
    title: str | None = None
    body: str | None = None
    user: Account | None = None
    draft: bool = False
    head: GitRef
    base: GitRef
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    html_url: str | None = None


class PullRequestEvent(_Lenient):
    action: str
    number: int
    pull_request: PullRequest
    before: str | None = Field(default=None, pattern=SHA_PATTERN)
    after: str | None = Field(default=None, pattern=SHA_PATTERN)
    repository: Repository
    installation: Installation | None = None
    sender: Account


class RunPullRequest(_Lenient):
    number: int
    head: GitRef | None = None
    base: GitRef | None = None


class WorkflowRun(_Lenient):
    id: int
    name: str | None = None
    event: str | None = None
    status: str | None = None
    conclusion: str | None = None
    run_attempt: int = 1
    head_branch: str | None = None
    head_sha: str = Field(pattern=SHA_PATTERN)
    html_url: str | None = None
    pull_requests: list[RunPullRequest] = []


class WorkflowRunEvent(_Lenient):
    action: str
    workflow_run: WorkflowRun
    repository: Repository
    installation: Installation | None = None
    sender: Account


EventKind = Literal["pull_request", "workflow_run"]


class NormalizedEvent(BaseModel):
    """The small record every downstream step works from (and the key for per-commit state)."""

    model_config = ConfigDict(frozen=True)

    delivery_id: str
    kind: EventKind
    action: str
    repo: str
    pr_number: int | None = None
    head_sha: str = Field(pattern=SHA_PATTERN)
    before_sha: str | None = None  # synchronize only: the commit whose review is now stale
    sender: str
    installation_id: int | None = None
    run_id: int | None = None
    run_attempt: int | None = None
    conclusion: str | None = None
    workflow_name: str | None = None
