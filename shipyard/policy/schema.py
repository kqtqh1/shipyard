"""`.shipyard/policy.yaml` and `.shipyard/labels.yml` from `main`, validated against the kit's exact schema.

Strict on purpose:
- Unknown keys are errors (`extra="forbid"`), so a typo can't silently drop a rule.
- Values that would loosen a merge rule are errors, not settings: `require_ci` must be `success`,
  `require_review_verdict` must be `approve`, `version` must be 1.
- Action identifiers must be the kit's: the six write actions in `actions.allowed`, the six
  forbidden ones in `actions.forbidden`, never both.

If the policy can't be loaded, `load_policy` returns the problem and the engine blocks every write
except comments. If `labels.yml` can't be loaded, every label is blocked.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

# The only GitHub writes Shipyard may ever make. GitHubWriter has exactly one method per id.
WriteAction = Literal["post_comment", "update_summary_comment", "add_labels", "submit_review",
                      "rerun_failed_jobs", "merge"]
WRITE_ACTIONS: tuple[str, ...] = WriteAction.__args__  # type: ignore[attr-defined]
# Never performed, under any policy. Listed in the kit so a reader sees them refused.
ForbiddenAction = Literal["push_commits", "force_push", "delete_branch", "close_pull_request",
                          "edit_workflow_files", "change_repository_settings"]
FORBIDDEN_ACTIONS: tuple[str, ...] = ForbiddenAction.__args__  # type: ignore[attr-defined]
COMMENT_ACTIONS = frozenset({"post_comment", "update_summary_comment"})

Category = Literal["code_bug", "flaky_test", "dependency", "lint", "infra_config", "unknown"]
Severity = Literal["critical", "high", "medium", "low", "nit"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AutoMerge(_Strict):
    enabled: bool = Field(strict=True)
    allowed_paths: list[str]
    max_changed_lines: int = Field(strict=True, ge=0)
    require_ci: Literal["success"]
    require_review_verdict: Literal["approve"]


class MergeRules(_Strict):
    method: Literal["merge", "squash", "rebase"]
    auto_merge: AutoMerge
    protected_paths: list[str] = Field(min_length=1)
    large_pr_lines: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def _no_blank_globs(self) -> MergeRules:
        for name, globs in (("protected_paths", self.protected_paths),
                            ("auto_merge.allowed_paths", self.auto_merge.allowed_paths)):
            if any(not g.strip() for g in globs):
                raise ValueError(f"{name} contains an empty pattern")
        return self


class RerunRules(_Strict):
    allowed_categories: list[Category]
    max_reruns_per_run: int = Field(strict=True, ge=0, le=1)  # the assignment allows one re-run at most


class CITriageRules(_Strict):
    categories: list[Category] = Field(min_length=1)
    rerun: RerunRules
    min_confidence_to_act: float = Field(strict=True, ge=0, le=1)

    @model_validator(mode="after")
    def _rerun_categories_known(self) -> CITriageRules:
        unknown = set(self.rerun.allowed_categories) - set(self.categories)
        if unknown:
            raise ValueError(f"rerun.allowed_categories not in categories: {sorted(unknown)}")
        return self


class ReviewRules(_Strict):
    max_inline_comments: int = Field(strict=True, ge=0, le=50)
    severities: list[Severity] = Field(min_length=1)
    blocking_severities: list[Severity]
    skip_paths: list[str] = []

    @model_validator(mode="after")
    def _blocking_are_known(self) -> ReviewRules:
        unknown = set(self.blocking_severities) - set(self.severities)
        if unknown:
            raise ValueError(f"blocking_severities not in severities: {sorted(unknown)}")
        return self


class Actions(_Strict):
    allowed: list[WriteAction]
    forbidden: list[ForbiddenAction]

    @model_validator(mode="after")
    def _disjoint(self) -> Actions:
        both = set(self.allowed) & set(self.forbidden)
        if both:  # unreachable with today's Literals; kept in case the lists ever share an id
            raise ValueError(f"actions both allowed and forbidden: {sorted(both)}")
        return self


class PolicyFile(_Strict):
    version: Literal[1]
    merge: MergeRules
    ci_triage: CITriageRules
    review: ReviewRules
    actions: Actions


class LoadedPolicy(BaseModel):
    """(policy, problem): exactly one is set."""

    policy: PolicyFile | None = None
    problem: str | None = None


def _problem(exc: ValidationError, name: str) -> str:
    where = "; ".join(f"{'.'.join(map(str, e['loc'])) or '(top)'}: {e['msg']}"
                      for e in exc.errors(include_url=False)[:3])
    return f"{name} on main is invalid ({where})"


def load_policy(raw: Any, error: str | None = None) -> LoadedPolicy:
    """Validate the parsed policy.yaml. `error` is a fetch or YAML error from reading it."""
    if error:
        return LoadedPolicy(problem=error)
    if raw is None:
        return LoadedPolicy(problem="policy.yaml missing on main")
    if not isinstance(raw, dict):
        return LoadedPolicy(problem=f"policy.yaml on main is invalid (expected a mapping, got {type(raw).__name__})")
    try:
        return LoadedPolicy(policy=PolicyFile.model_validate(raw))
    except ValidationError as exc:
        return LoadedPolicy(problem=_problem(exc, "policy.yaml"))


class Label(_Strict):
    name: str = Field(min_length=1, max_length=50)
    color: str = Field(pattern=r"^[0-9a-fA-F]{6}$")
    description: str = ""


class LoadedLabels(BaseModel):
    names: frozenset[str] | None = None
    problem: str | None = None


def load_labels(raw: Any, error: str | None = None) -> LoadedLabels:
    """The label names Shipyard may apply. Anything else (including `automerge`) is blocked."""
    if error:
        return LoadedLabels(problem=error)
    if raw is None:
        return LoadedLabels(problem="labels.yml missing on main")
    if not isinstance(raw, list):
        return LoadedLabels(problem=f"labels.yml on main is invalid (expected a list, got {type(raw).__name__})")
    try:
        labels = [Label.model_validate(item) for item in raw]
    except ValidationError as exc:
        return LoadedLabels(problem=_problem(exc, "labels.yml"))
    return LoadedLabels(names=frozenset(label.name for label in labels))
