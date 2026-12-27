"""The `review` and `actions` sections of `.shipyard/policy.yaml`, validated. No built-in fallback values.

If the policy is missing or invalid the review still runs, but fails closed: nothing is skipped,
no review payload or label is proposed, and the verdict can never be `approve`.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from shipyard.agents.pr_review.schemas import Severity


class ReviewRules(BaseModel):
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


class AllowedActions(BaseModel):
    allowed: list[str]


class ReviewPolicy(BaseModel):
    review: ReviewRules
    actions: AllowedActions


def load_review_policy(policy: dict[str, Any] | None) -> tuple[ReviewPolicy | None, str | None]:
    """(validated policy, problem). Exactly one of them is None."""
    if policy is None:
        return None, "policy.yaml missing on main"
    try:
        return ReviewPolicy.model_validate(policy), None
    except ValidationError as exc:
        where = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors(include_url=False)[:3])
        return None, f"policy.yaml on main is invalid ({where})"
