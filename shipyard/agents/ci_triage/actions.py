"""Turn a classification into proposed actions. Plain code: the model never chooses actions.

Everything comes from the policy on `main` (threshold, re-run rules, allowed action ids) and from
`labels.yml` on `main` (only labels listed there are proposed). The kit's defaults apply only when
the policy could not be loaded, and the result says so.
"""

from __future__ import annotations

from typing import Any

from shipyard.agents.ci_triage.schemas import ProposedAction, TriageResult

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

# Values of shipyard_kit/templates/policy.yaml, used only if policy.yaml is missing on main.
DEFAULT_TRIAGE_POLICY = {
    "min_confidence_to_act": 0.6,
    "rerun": {"allowed_categories": ["flaky_test"], "max_reruns_per_run": 1},
}
DEFAULT_ALLOWED_ACTIONS = ["post_comment", "update_summary_comment", "add_labels", "submit_review",
                           "rerun_failed_jobs", "merge"]


def triage_policy(policy: dict[str, Any] | None) -> tuple[dict[str, Any], list[str], bool]:
    """(ci_triage section, allowed action ids, loaded_from_main)."""
    if not isinstance(policy, dict):
        return DEFAULT_TRIAGE_POLICY, DEFAULT_ALLOWED_ACTIONS, False
    section = {**DEFAULT_TRIAGE_POLICY, **(policy.get("ci_triage") or {})}
    allowed = (policy.get("actions") or {}).get("allowed") or []
    return section, list(allowed), True


def min_confidence(policy: dict[str, Any] | None) -> float:
    return float(triage_policy(policy)[0]["min_confidence_to_act"])


def propose_actions(
    result: TriageResult, policy: dict[str, Any] | None, labels: list[dict[str, Any]] | None
) -> tuple[list[ProposedAction], list[str]]:
    """Proposed actions for `result`, and notes about anything the policy or labels removed."""
    section, allowed, from_main = triage_policy(policy)
    notes = [] if from_main else ["policy.yaml missing on main: kit defaults used; policy engine will restrict writes"]
    known_labels = {label.get("name") for label in labels or [] if isinstance(label, dict)}

    def label(name: str) -> list[str]:
        if labels is not None and name not in known_labels:
            notes.append(f"label {name!r} is not in labels.yml on main; not proposed")
            return []
        return [name]

    actions: list[ProposedAction] = []
    if not result.acted:
        if wanted := label(HUMAN_TRIAGE_LABEL):
            reason = ("category unknown" if result.category == "unknown"
                      else f"confidence {result.confidence:.2f} below {section['min_confidence_to_act']}")
            actions.append(ProposedAction(action="add_labels", labels=wanted, reason=reason))
    else:
        if wanted := label(CATEGORY_LABELS[result.category]):
            actions.append(ProposedAction(action="add_labels", labels=wanted, reason=f"classified {result.category}"))
        rerun = section.get("rerun") or {}
        if result.category in (rerun.get("allowed_categories") or []):
            if result.run_attempt <= int(rerun.get("max_reruns_per_run", 0)):
                actions.append(ProposedAction(
                    action="rerun_failed_jobs", run_id=result.run_id,
                    reason=f"{result.category}: re-run once (attempt {result.run_attempt})",
                ))
            else:
                notes.append(f"attempt {result.run_attempt} failed again after a re-run: not re-running")
        actions.append(ProposedAction(action="post_comment", body=render_comment(result, notes),
                                      reason="explain the failure on the PR"))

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
