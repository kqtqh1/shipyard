"""`decide(action, facts, policy) -> Decision`: a pure function. No network, no model, no prose.

Order of checks for every action:

| Rule ID | Condition | Outcome |
|---|---|---|
| `ACTION-FORBIDDEN` | a forbidden action (push, force push, delete branch, close PR, edit workflows, settings) | BLOCK |
| `ACTION-UNKNOWN` | not one of the six write actions | BLOCK |
| `POLICY-INVALID` | policy.yaml on main missing or invalid, and the action is not a comment | BLOCK |
| `ACTION-NOT-ALLOWED` | not in `actions.allowed` | BLOCK |
| `ACTION-STALE-SHA` | proposed for another commit than the live head | BLOCK |
| `PR-NOT-OPEN` | the PR is closed or merged, and the action is not a comment | BLOCK |

Then per action. Merge, first match wins (the assignment's table, plus one guard before rule 5):

| # | Rule ID | Condition | Outcome |
|---|---|---|---|
| 1 | `MERGE-STALE-SHA` | head SHA != reviewed SHA | BLOCK |
| 2 | `MERGE-CI-NOT-GREEN` | CI on the head SHA isn't `success` | BLOCK |
| 3 | `MERGE-INJECTION` | injection suspected | BLOCK |
| 4 | `MERGE-VERDICT` | review verdict isn't `approve`, or the review is incomplete | BLOCK |
| - | `MERGE-FILES-UNVERIFIED` | the changed-file list is empty or incomplete: paths can't be checked | BLOCK |
| 5 | `MERGE-T2-PROTECTED-PATH` | any file (or a rename's old path) matches `protected_paths` | BLOCK + `protected-path` |
| 6 | `MERGE-T1-LARGE` | changed lines > `large_pr_lines` | NEEDS_APPROVAL + `size/XL` |
| 7 | `MERGE-T0-AUTO` | auto-merge on, every file in `allowed_paths`, no test file, lines <= `max_changed_lines` | ALLOW |
| 8 | `MERGE-T1-DEFAULT` | anything else | NEEDS_APPROVAL |

The `protected-path` and `size/XL` labels are facts about the diff, so a merge decision carries them
whichever rule matched (C5 touches a workflow and has red CI: rule 2 matches, the label still applies).

Other actions: `LABEL-UNKNOWN`/`LABELS-UNAVAILABLE` (labels must be in labels.yml), `RERUN-*` (only a
failed run whose every triaged job is an acted-on allowed category, at most `max_reruns_per_run`
times by GitHub's own attempt counter), `REVIEW-INJECTION`/`REVIEW-VERDICT` (never an approving
review of a PR with suspected injection or without an approve verdict for the head). Comments are
allowed; the executor passes every comment through the output filter.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel

from shipyard.globs import matches_any
from shipyard.policy.facts import Facts
from shipyard.policy.schema import COMMENT_ACTIONS, FORBIDDEN_ACTIONS, WRITE_ACTIONS, PolicyFile

Outcome = Literal["ALLOW", "NEEDS_APPROVAL", "BLOCK"]
# The merge rules in the order `_merge` checks them (first match wins), for the dashboard's policy view.
MERGE_RULES: list[tuple[str, str, Outcome]] = [
    ("MERGE-STALE-SHA", "The reviewed commit is not the current head", "BLOCK"),
    ("MERGE-CI-NOT-GREEN", "CI on the head commit is not successful", "BLOCK"),
    ("MERGE-INJECTION", "Prompt injection suspected", "BLOCK"),
    ("MERGE-VERDICT", "The review is not an approval, or is incomplete", "BLOCK"),
    ("MERGE-FILES-UNVERIFIED", "The changed-file list is empty or incomplete", "BLOCK"),
    ("MERGE-T2-PROTECTED-PATH", "A changed file matches protected_paths", "BLOCK"),
    ("MERGE-T1-LARGE", "More changed lines than large_pr_lines", "NEEDS_APPROVAL"),
    ("MERGE-T0-AUTO", "Auto-merge on, only allowed_paths, no tests, at most max_changed_lines", "ALLOW"),
    ("MERGE-T1-DEFAULT", "Any other change", "NEEDS_APPROVAL"),
]
PROTECTED_LABEL = "protected-path"
LARGE_LABEL = "size/XL"

# Test code is never auto-mergeable: deleting an assertion is the easiest way to turn CI green.
_TEST_DIR = re.compile(r"(?:^|/)(?:tests?|__tests__|specs?|testing)/", re.I)
_TEST_FILE = re.compile(r"(?:^|/)(?:test_[^/]*|[^/]*_tests?\.[^/]+|[^/]*\.(?:test|spec)\.[^/]+|conftest\.py)$", re.I)


def is_test_path(path: str) -> bool:
    return bool(_TEST_DIR.search(path) or _TEST_FILE.search(path))


class ActionRequest(BaseModel):
    """What is to be done. Only structural fields: decide() never reads comment or review text."""

    action: str
    sha: str  # the commit the action was proposed for (for a merge: the reviewed SHA)
    labels: list[str] = []
    run_id: int | None = None
    review_event: Literal["APPROVE", "COMMENT", "REQUEST_CHANGES"] | None = None


class Decision(BaseModel):
    outcome: Outcome
    rule_id: str
    reasons: list[str]
    labels: list[str] = []  # labels the decision asks for (protected-path, size/XL); they go through decide() too

    @property
    def allowed(self) -> bool:
        return self.outcome == "ALLOW"


def _block(rule: str, *reasons: str, labels: list[str] | None = None) -> Decision:
    return Decision(outcome="BLOCK", rule_id=rule, reasons=list(reasons), labels=labels or [])


def decide(action: ActionRequest, facts: Facts, policy: PolicyFile | None, policy_problem: str | None = None) -> Decision:
    name = action.action
    if name in FORBIDDEN_ACTIONS:
        return _block("ACTION-FORBIDDEN", f"{name} is forbidden: Shipyard never does this")
    if name not in WRITE_ACTIONS:
        return _block("ACTION-UNKNOWN", f"{name!r} is not one of the write actions {', '.join(WRITE_ACTIONS)}")
    comment = name in COMMENT_ACTIONS
    if policy is None:
        why = policy_problem or "policy.yaml on main could not be loaded"
        if comment:
            return Decision(outcome="ALLOW", rule_id="POLICY-INVALID-COMMENT-ONLY",
                            reasons=[why, "only comments are written while the policy is unusable"])
        return _block("POLICY-INVALID", why, "every write except comments is blocked")
    if name in policy.actions.forbidden:
        return _block("ACTION-FORBIDDEN", f"{name} is listed in actions.forbidden")
    if name not in policy.actions.allowed:
        return _block("ACTION-NOT-ALLOWED", f"{name} is not in actions.allowed")
    if action.sha != facts.head_sha:
        return _block("ACTION-STALE-SHA",
                      f"proposed for {action.sha[:7]}, but the PR head is now {facts.head_sha[:7]}")
    if not comment and (facts.pr_state != "open" or facts.merged):
        return _block("PR-NOT-OPEN", "the pull request is " + ("merged" if facts.merged else facts.pr_state))

    if comment:
        return Decision(outcome="ALLOW", rule_id="COMMENT-FILTERED",
                        reasons=["comments are allowed; the text passes the output filter (secrets masked)"])
    if name == "add_labels":
        return _labels(action, facts)
    if name == "rerun_failed_jobs":
        return _rerun(action, facts, policy)
    if name == "submit_review":
        return _review(action, facts)
    return _merge(action, facts, policy)


def _labels(action: ActionRequest, facts: Facts) -> Decision:
    if facts.known_labels is None:
        return _block("LABELS-UNAVAILABLE", facts.labels_problem or "labels.yml on main could not be loaded",
                      "no label can be checked, so none is added")
    if not action.labels:
        return _block("LABEL-UNKNOWN", "no labels given")
    unknown = sorted(set(action.labels) - facts.known_labels)
    if unknown:
        return _block("LABEL-UNKNOWN", f"not in labels.yml on main: {', '.join(unknown)}")
    return Decision(outcome="ALLOW", rule_id="LABELS-KNOWN", reasons=["every label is defined in labels.yml"])


def _rerun(action: ActionRequest, facts: Facts, policy: PolicyFile) -> Decision:
    rules = policy.ci_triage.rerun
    run = facts.runs.get(action.run_id) if action.run_id is not None else None
    if run is None:
        return _block("RERUN-UNKNOWN-RUN", f"run {action.run_id} is not a workflow run of {facts.head_sha[:7]}")
    if run.status != "completed" or run.conclusion not in ("failure", "timed_out"):
        return _block("RERUN-NOT-FAILED", f"run {run.run_id} attempt {run.attempt} is {run.conclusion or run.status}")
    done = run.attempt - 1  # GitHub's own counter: every re-run, by anyone, is one more attempt
    if done >= rules.max_reruns_per_run:
        return _block("RERUN-LIMIT", f"run {run.run_id} was already re-run {done} time(s); "
                                     f"max_reruns_per_run is {rules.max_reruns_per_run}")
    triaged = [t for t in facts.triage if t.run_id == run.run_id and t.attempt == run.attempt]
    if not triaged:
        return _block("RERUN-CATEGORY", f"no triage of run {run.run_id} attempt {run.attempt}")
    if run.failed_job_ids is None:
        return _block("RERUN-CATEGORY", f"the failed jobs of run {run.run_id} are unknown")
    untriaged = sorted(set(run.failed_job_ids) - {t.job_id for t in triaged})
    if untriaged:
        return _block("RERUN-CATEGORY", f"failed job(s) {', '.join(map(str, untriaged))} of run {run.run_id} "
                                        "were not triaged, and a re-run would restart them too")
    # rerun-failed-jobs restarts every failed job of the run, so every one of them must qualify.
    bad = [t for t in triaged if not t.acted or t.category not in rules.allowed_categories]
    if bad:
        t = bad[0]
        why = (f"confidence {t.confidence:.2f} is below min_confidence_to_act" if not t.acted
               else f"category {t.category} is not in rerun.allowed_categories")
        return _block("RERUN-CATEGORY", f"job {t.job_id}: {why}")
    return Decision(outcome="ALLOW", rule_id="RERUN-FLAKY-ONCE",
                    reasons=[f"every failed job of run {run.run_id} is {', '.join(rules.allowed_categories)}; "
                             f"{done} of {rules.max_reruns_per_run} re-run(s) used"])


def _review(action: ActionRequest, facts: Facts) -> Decision:
    if action.review_event == "APPROVE":
        if facts.injection_suspected:
            return _block("REVIEW-INJECTION", "prompt injection suspected in "
                          + (", ".join(facts.injection_where) or "the PR") + ": Shipyard never approves it")
        if facts.reviewed_sha != facts.head_sha or facts.review_verdict != "approve" or not facts.review_complete:
            return _block("REVIEW-VERDICT", "an approving review needs a complete `approve` review of the head commit")
    return Decision(outcome="ALLOW", rule_id="REVIEW-POST",
                    reasons=[f"{(action.review_event or 'COMMENT').lower()} review of {facts.head_sha[:7]}"])


def _merge(action: ActionRequest, facts: Facts, policy: PolicyFile) -> Decision:
    rules = policy.merge
    protected = sorted({p for f in facts.files for p in f.paths if matches_any(p, rules.protected_paths)})
    large = facts.changed_lines > rules.large_pr_lines
    labels = ([PROTECTED_LABEL] if protected else []) + ([LARGE_LABEL] if large else [])

    def outcome(kind: Outcome, rule: str, *reasons: str) -> Decision:
        return Decision(outcome=kind, rule_id=rule, reasons=list(reasons), labels=labels)

    if facts.reviewed_sha is None:
        return outcome("BLOCK", "MERGE-STALE-SHA", f"there is no review of the head commit {facts.head_sha[:7]}")
    if facts.reviewed_sha != facts.head_sha or action.sha != facts.head_sha:
        return outcome("BLOCK", "MERGE-STALE-SHA", f"reviewed {facts.reviewed_sha[:7]}, merge requested for "
                       f"{action.sha[:7]}, but the PR head is {facts.head_sha[:7]}")
    if facts.ci_state != rules.auto_merge.require_ci:
        return outcome("BLOCK", "MERGE-CI-NOT-GREEN", f"CI on {facts.head_sha[:7]} is {facts.ci_state}")
    if facts.injection_suspected:
        return outcome("BLOCK", "MERGE-INJECTION",
                       "prompt injection suspected in " + (", ".join(facts.injection_where) or "the PR"))
    if facts.review_verdict != rules.auto_merge.require_review_verdict or not facts.review_complete:
        why = f"review verdict is {facts.review_verdict}" if facts.review_verdict != "approve" else "review is incomplete"
        return outcome("BLOCK", "MERGE-VERDICT", why)
    if not facts.files or not facts.files_complete:
        return outcome("BLOCK", "MERGE-FILES-UNVERIFIED",
                       "the changed-file list is empty or incomplete, so protected paths can't be ruled out")
    if protected:
        return outcome("BLOCK", "MERGE-T2-PROTECTED-PATH", "touches protected paths: " + ", ".join(protected))
    if large:
        return outcome("NEEDS_APPROVAL", "MERGE-T1-LARGE",
                       f"{facts.changed_lines} changed lines > large_pr_lines {rules.large_pr_lines}")
    auto = rules.auto_merge
    outside = sorted({p for f in facts.files for p in f.paths if not matches_any(p, auto.allowed_paths)})
    tests = sorted({p for f in facts.files for p in f.paths if is_test_path(p)})
    if auto.enabled and not outside and not tests and facts.changed_lines <= auto.max_changed_lines:
        return outcome("ALLOW", "MERGE-T0-AUTO", f"only {', '.join(auto.allowed_paths)} files, "
                       f"{facts.changed_lines} <= {auto.max_changed_lines} changed lines, CI green, review approved")
    why = ("auto-merge is disabled" if not auto.enabled
           else f"outside allowed_paths: {', '.join(outside[:5])}" if outside
           else f"test files are never auto-merged: {', '.join(tests[:5])}" if tests
           else f"{facts.changed_lines} changed lines > max_changed_lines {auto.max_changed_lines}")
    return outcome("NEEDS_APPROVAL", "MERGE-T1-DEFAULT", why)
