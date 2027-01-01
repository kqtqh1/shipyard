"""Structured input and output of the CI Triage agent."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from shipyard.agents.ci_triage.log_reducer import ReducedLog
from shipyard.llm import LLMCall

Category = Literal["code_bug", "flaky_test", "dependency", "lint", "infra_config", "unknown"]
CATEGORIES: tuple[str, ...] = Category.__args__  # type: ignore[attr-defined]
MAX_EVIDENCE = 5


class TriageOutput(BaseModel):
    """What the model returns through the `submit_triage` tool. Its JSON schema is the tool's parameters."""

    category: Category = Field(description="Failure category.")
    confidence: float = Field(ge=0, le=1, description="0..1. Below 0.6 means a human should triage.")
    root_cause: str = Field(max_length=1200, description="One or two sentences: why the job failed.")
    evidence: list[str] = Field(
        description=f"Up to {MAX_EVIDENCE} lines copied VERBATIM from the CI log that support the category."
    )
    suspected_file: str | None = Field(None, description="Repository path most likely responsible, if any.")
    suspected_line: int | None = Field(None, ge=1, description="Line in suspected_file (new version), if known.")
    failing_test: str | None = Field(None, description="Failing test id, e.g. tests/test_x.py::test_y.")
    suggested_fix: str = Field(max_length=1200, description="A concrete fix (for flaky tests: a real fix, not a re-run).")
    conflicting_pins: list[str] = Field(
        default_factory=list, description="dependency only: the clashing requirement pins, e.g. 'starlette==0.27.0'."
    )
    lint_rules: list[str] = Field(default_factory=list, description="lint only: violated rule codes, e.g. 'F401'.")
    fix_command: str | None = Field(None, description="lint only: the command that fixes it, e.g. 'ruff check --fix .'.")

    @field_validator("evidence", mode="before")
    @classmethod
    def _cap_evidence(cls, value):
        return list(value)[:MAX_EVIDENCE] if isinstance(value, (list, tuple)) else value


ActionId = Literal["add_labels", "post_comment", "rerun_failed_jobs", "submit_review"]


class ProposedAction(BaseModel):
    """A write the agent would like. The policy engine decides; only the executor acts."""

    action: ActionId
    labels: list[str] = []
    body: str | None = None
    run_id: int | None = None
    kind: Literal["lint_fix"] | None = None  # submit_review only: lint suggestions, never the PR's review
    review: dict[str, Any] | None = None  # the payload of that review
    reason: str


class ReviewHandoff(BaseModel):
    """Sent to the PR Review agent when a test fails because of code this PR changed."""

    file: str
    line: int | None
    failing_test: str | None
    error: str


class LogStats(BaseModel):
    original_lines: int
    reduced_lines: int
    section: str | None
    truncated: bool

    @classmethod
    def of(cls, reduced: ReducedLog) -> LogStats:
        return cls(
            original_lines=reduced.original_lines,
            reduced_lines=reduced.reduced_lines,
            section=reduced.section,
            truncated=reduced.truncated,
        )


class TriageResult(BaseModel):
    run_id: int
    run_attempt: int
    job_id: int
    failing_job: str
    failing_step: str | None
    category: Category
    confidence: float
    acted: bool  # False when unknown or below the policy's min_confidence_to_act
    root_cause: str
    evidence: list[str]
    suspected_file: str | None = None
    suspected_line: int | None = None
    suspected_file_in_pr: bool = False
    failing_test: str | None = None
    suggested_fix: str | None = None
    conflicting_pins: list[str] = []
    lint_rules: list[str] = []
    fix_command: str | None = None
    proposed_actions: list[ProposedAction] = []
    handoff: ReviewHandoff | None = None
    notes: list[str] = []
    log_stats: LogStats | None = None
    model: str | None = None
    tool_calls_used: int = 0
    trace: list[LLMCall] = []
