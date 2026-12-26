"""Turn a classification into proposed actions. Plain code: the model never chooses actions.

Everything comes from the validated policy on `main` (categories, threshold, re-run rules, allowed
action ids) and from `labels.yml` on `main` (only labels listed there are proposed). There are no
built-in fallback values: if the policy is missing or invalid, nothing is acted on and only
`needs-human-triage` is proposed (fail closed).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, ValidationError

from shipyard.agents.ci_triage.schemas import Category, ProposedAction, TriageResult

CATEGORY_LABELS = {
    "code_bug": "ci:code-bug",
    "flaky_test": "ci:flaky",
    "dependency": "ci:dependency",
    "lint": "ci:lint",
    "infra_config": "ci:infra",
    "unknown": "needs-human-triage",
}
HUMAN_TRIAGE_LABEL = "needs-human-triage"
COMMENT_MARKER = "<!-- shipyard:ci-triage run={run_id} attempt={attempt} job={job_id} -->"

class RerunRules(BaseModel):
    allowed_categories: list[Category]
    max_reruns_per_run: int = Field(strict=True, ge=0)


class CITriageRules(BaseModel):
    categories: list[Category] = Field(min_length=1)
    rerun: RerunRules
    min_confidence_to_act: float = Field(strict=True, ge=0, le=1)


class AllowedActions(BaseModel):
    allowed: list[str]


class TriagePolicy(BaseModel):
    """The parts of `.shipyard/policy.yaml` the triage agent uses. Other sections are ignored here."""

    ci_triage: CITriageRules
    actions: AllowedActions


def load_triage_policy(policy: dict[str, Any] | None) -> tuple[TriagePolicy | None, str | None]:
    """(validated policy, problem). Exactly one of them is None."""
    if policy is None:
        return None, "policy.yaml missing on main"
    try:
        return TriagePolicy.model_validate(policy), None
    except ValidationError as exc:
        where = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors(include_url=False)[:3])
        return None, f"policy.yaml on main is invalid ({where})"


def min_confidence(policy: dict[str, Any] | None) -> float | None:
    """The policy's threshold, or None (never act) when the policy is missing or invalid."""
    rules, _ = load_triage_policy(policy)
    return rules.ci_triage.min_confidence_to_act if rules else None


def category_enabled(policy: dict[str, Any] | None, category: str) -> bool:
    rules, _ = load_triage_policy(policy)
    return rules is not None and category in rules.ci_triage.categories


def propose_actions(
    result: TriageResult, policy: dict[str, Any] | None, labels: list[dict[str, Any]] | None
) -> tuple[list[ProposedAction], list[str]]:
    """Proposed actions for `result`, and notes about anything the policy or labels removed."""
    rules, problem = load_triage_policy(policy)
    notes = [f"{problem}: nothing acted on, only {HUMAN_TRIAGE_LABEL} proposed"] if problem else []
    known_labels = {label.get("name") for label in labels or [] if isinstance(label, dict)}

    def label(name: str) -> list[str]:
        if labels is not None and name not in known_labels:
            notes.append(f"label {name!r} is not in labels.yml on main; not proposed")
            return []
        return [name]

    actions: list[ProposedAction] = []
    if rules is None:  # fail closed: no threshold, rules or allow-list to act on
        if wanted := label(HUMAN_TRIAGE_LABEL):
            actions.append(ProposedAction(action="add_labels", labels=wanted, reason=problem or "no policy"))
        return actions, notes
    if not result.acted:
        if wanted := label(HUMAN_TRIAGE_LABEL):
            if result.category == "unknown":
                reason = "category unknown"
            elif result.category not in rules.ci_triage.categories:
                reason = f"category {result.category!r} is not in the policy's ci_triage.categories"
            else:
                reason = f"confidence {result.confidence:.2f} below {rules.ci_triage.min_confidence_to_act}"
            actions.append(ProposedAction(action="add_labels", labels=wanted, reason=reason))
    else:
        if wanted := label(CATEGORY_LABELS[result.category]):
            actions.append(ProposedAction(action="add_labels", labels=wanted, reason=f"classified {result.category}"))
        rerun = rules.ci_triage.rerun
        if result.category in rerun.allowed_categories:
            if result.run_attempt <= rerun.max_reruns_per_run:
                actions.append(ProposedAction(
                    action="rerun_failed_jobs", run_id=result.run_id,
                    reason=f"{result.category}: re-run once (attempt {result.run_attempt})",
                ))
            else:
                notes.append(f"attempt {result.run_attempt} failed again after a re-run: not re-running")
        actions.append(ProposedAction(action="post_comment", body=render_comment(result, notes),
                                      reason="explain the failure on the PR"))

    allowed = set(rules.actions.allowed)
    kept = [a for a in actions if a.action in allowed]
    notes += [f"action {a.action!r} is not in actions.allowed; not proposed" for a in actions if a.action not in allowed]
    return kept, notes


def render_comment(result: TriageResult, notes: list[str]) -> str:
    """Markdown for the PR comment. The caller masks secrets in the finished result."""
    lines = [
        COMMENT_MARKER.format(run_id=result.run_id, attempt=result.run_attempt, job_id=result.job_id),
        f"### CI triage: `{result.category}` ({result.confidence:.0%} confidence)",
        f"**Job:** `{result.failing_job}` · **Step:** `{result.failing_step or 'unknown'}` · "
        f"**Attempt:** {result.run_attempt}",
        "",
        f"**Root cause:** {result.root_cause}",
    ]
    if result.suspected_file:
        where = f"{result.suspected_file}:{result.suspected_line}" if result.suspected_line else result.suspected_file
        lines.append(f"**Suspected location:** `{where}`")
    if result.failing_test:
        lines.append(f"**Failing test:** `{result.failing_test}`")
    if result.conflicting_pins:
        lines.append("**Conflicting pins:** " + ", ".join(f"`{p}`" for p in result.conflicting_pins))
    if result.lint_rules:
        lines.append("**Rules:** " + ", ".join(f"`{r}`" for r in result.lint_rules))
    if result.fix_command:
        lines.append(f"**Fix command:** `{result.fix_command}`")
    if result.category == "infra_config":
        lines.append("**Workflow owner:** this failure is in CI configuration, not in the PR's code.")
    if result.suggested_fix:
        lines.append(f"**Suggested fix:** {result.suggested_fix}")
    if result.category == "flaky_test" and result.run_attempt > 1:
        lines.append("**Re-run:** the job already failed again after one re-run, so Shipyard will not re-run it.")
    if result.evidence:
        lines += ["", "<details><summary>Evidence from the log</summary>", "", "```text", *(e.replace("```", "'''") for e in result.evidence),
                  "```", "</details>"]
    lines += ["", "_Proposed by Shipyard's CI triage agent._"]
    return "\n".join(lines)
