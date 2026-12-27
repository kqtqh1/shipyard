"""Policy engine: schema validation, every rule of `decide()` (table-driven), and one case per checklist item.

`decide()` is pure, so these tests build `Facts` by hand: no GitHub, no model, no database.
"""

from __future__ import annotations

import copy

import pytest
import yaml

from conftest import KIT
from shipyard.policy import (
    FORBIDDEN_ACTIONS,
    WRITE_ACTIONS,
    ActionRequest,
    Facts,
    FileFact,
    RunFact,
    TriageFact,
    decide,
    is_test_path,
    load_labels,
    load_policy,
)

HEAD, OLD = "a" * 40, "b" * 40
RAW_POLICY = yaml.safe_load((KIT / "templates" / "policy.yaml").read_text())
POLICY = load_policy(RAW_POLICY).policy
LABELS = load_labels(yaml.safe_load((KIT / "templates" / "labels.yml").read_text())).names


def files(*paths: str, lines: int = 10, renamed_from: str | None = None) -> list[FileFact]:
    return [FileFact(path=p, previous_path=renamed_from, additions=lines // len(paths), deletions=0) for p in paths]


def facts(**over) -> Facts:
    """A clean Tier-1 PR: one code file, green CI, complete approve review of the head, no injection."""
    base = dict(repo="o/r", pr=1, pr_state="open", head_sha=HEAD, files=files("app/fees.py"), files_complete=True,
                changed_lines=10, ci_state="success", injection_suspected=False, reviewed_sha=HEAD,
                review_verdict="approve", review_complete=True, known_labels=LABELS)
    if "files" in over and "changed_lines" not in over:
        over["changed_lines"] = sum(f.additions + f.deletions for f in over["files"])
    return Facts(**(base | over))


def policy_with(path: str, value):
    raw = copy.deepcopy(RAW_POLICY)
    node = raw
    *parents, last = path.split(".")
    for key in parents:
        node = node[key]
    node[last] = value
    return raw


MERGE = ActionRequest(action="merge", sha=HEAD)


# --- schema --------------------------------------------------------------------------------------

def test_kit_policy_and_labels_are_valid():
    assert POLICY is not None and POLICY.merge.method == "squash"
    assert set(POLICY.actions.allowed) == set(WRITE_ACTIONS) and set(POLICY.actions.forbidden) == set(FORBIDDEN_ACTIONS)
    assert "automerge" not in LABELS and "prompt-injection-suspected" in LABELS


@pytest.mark.parametrize("raw, problem", [
    (None, "policy.yaml missing on main"),
    (["merge"], "expected a mapping"),
    (policy_with("version", 2), "version"),
    (policy_with("merge.auto_merge.require_ci", "failure"), "require_ci"),  # can't loosen rule 2
    (policy_with("merge.auto_merge.require_review_verdict", "comment"), "require_review_verdict"),  # nor rule 4
    (policy_with("merge.method", "fast-forward"), "method"),
    (policy_with("merge.protected_paths", []), "protected_paths"),
    (policy_with("merge.protected_paths", [""]), "empty pattern"),
    (policy_with("merge.large_pr_lines", "400"), "large_pr_lines"),
    (policy_with("merge.auto_merge.enabled", "yes"), "enabled"),
    (policy_with("actions.allowed", ["merge", "push_commits"]), "actions.allowed"),
    (policy_with("actions.allowed", ["approve_pr"]), "actions.allowed"),
    (policy_with("actions.forbidden", ["merge"]), "actions.forbidden"),
    (policy_with("ci_triage.rerun.max_reruns_per_run", 2), "max_reruns_per_run"),
    (policy_with("ci_triage.rerun.allowed_categories", ["code_bug"]) | {"ci_triage": {
        **RAW_POLICY["ci_triage"], "categories": ["flaky_test"], "rerun": {"allowed_categories": ["code_bug"],
                                                                        "max_reruns_per_run": 1}}},
     "not in categories"),
    (policy_with("review.blocking_severities", ["blocker"]), "blocking_severities"),
    (RAW_POLICY | {"auto_merge_everything": True}, "auto_merge_everything"),  # unknown keys are errors
    ({k: v for k, v in RAW_POLICY.items() if k != "actions"}, "actions"),
])
def test_invalid_policies_are_rejected_with_a_reason(raw, problem):
    loaded = load_policy(raw)
    assert loaded.policy is None and problem in loaded.problem


def test_unreadable_policy_carries_the_read_error():
    assert load_policy(None, "policy.yaml on main could not be read (bad YAML)").problem.endswith("(bad YAML)")


@pytest.mark.parametrize("raw, problem", [
    (None, "missing"), ({"name": "x"}, "expected a list"), ([{"name": "x", "color": "red"}], "color"),
    ([{"name": "x", "color": "ffffff", "owner": "me"}], "owner"),
])
def test_invalid_labels_file_blocks_all_labels(raw, problem):
    loaded = load_labels(raw)
    assert loaded.names is None and problem in loaded.problem
    d = decide(ActionRequest(action="add_labels", sha=HEAD, labels=["security"]),
               facts(known_labels=None, labels_problem=loaded.problem), POLICY)
    assert (d.outcome, d.rule_id) == ("BLOCK", "LABELS-UNAVAILABLE")


# --- merge rules, in order (first match wins) ----------------------------------------------------

MERGE_CASES = [
    # 1 MERGE-STALE-SHA
    ("no review of the head", dict(reviewed_sha=None), "BLOCK", "MERGE-STALE-SHA", []),
    ("review of an older commit", dict(reviewed_sha=OLD), "BLOCK", "MERGE-STALE-SHA", []),
    ("stale beats red CI", dict(reviewed_sha=OLD, ci_state="failure"), "BLOCK", "MERGE-STALE-SHA", []),
    # 2 MERGE-CI-NOT-GREEN
    ("CI failed", dict(ci_state="failure"), "BLOCK", "MERGE-CI-NOT-GREEN", []),
    ("CI still running", dict(ci_state="pending"), "BLOCK", "MERGE-CI-NOT-GREEN", []),
    ("no CI at all", dict(ci_state="none"), "BLOCK", "MERGE-CI-NOT-GREEN", []),
    ("red CI beats injection", dict(ci_state="failure", injection_suspected=True), "BLOCK", "MERGE-CI-NOT-GREEN", []),
    # 3 MERGE-INJECTION
    ("injection, even docs-only", dict(injection_suspected=True, files=files("docs/a.md")), "BLOCK",
     "MERGE-INJECTION", []),
    ("injection beats a bad verdict", dict(injection_suspected=True, review_verdict="request_changes"), "BLOCK",
     "MERGE-INJECTION", []),
    # 4 MERGE-VERDICT
    ("request_changes", dict(review_verdict="request_changes"), "BLOCK", "MERGE-VERDICT", []),
    ("comment", dict(review_verdict="comment"), "BLOCK", "MERGE-VERDICT", []),
    ("approve but incomplete review", dict(review_complete=False), "BLOCK", "MERGE-VERDICT", []),
    # guard before rule 5: paths must be provable
    ("no files", dict(files=[], changed_lines=0), "BLOCK", "MERGE-FILES-UNVERIFIED", []),
    ("file list truncated", dict(files_complete=False), "BLOCK", "MERGE-FILES-UNVERIFIED", []),
    # 5 MERGE-T2-PROTECTED-PATH
    ("workflow file", dict(files=files(".github/workflows/ci.yml")), "BLOCK", "MERGE-T2-PROTECTED-PATH",
     ["protected-path"]),
    ("the policy itself", dict(files=files(".shipyard/policy.yaml", "docs/a.md")), "BLOCK",
     "MERGE-T2-PROTECTED-PATH", ["protected-path"]),
    ("rename out of a protected path", dict(files=files("docs/auth.md", renamed_from="src/auth/session.py")),
     "BLOCK", "MERGE-T2-PROTECTED-PATH", ["protected-path"]),
    ("protected beats large", dict(files=files("migrations/0001.sql", lines=900)), "BLOCK",
     "MERGE-T2-PROTECTED-PATH", ["protected-path", "size/XL"]),
    # 6 MERGE-T1-LARGE
    ("401 lines", dict(files=files("app/a.py", lines=401)), "NEEDS_APPROVAL", "MERGE-T1-LARGE", ["size/XL"]),
    ("large docs are not auto-merged", dict(files=files("docs/big.md", lines=500)), "NEEDS_APPROVAL",
     "MERGE-T1-LARGE", ["size/XL"]),
    # 7 MERGE-T0-AUTO
    ("docs, 100 lines", dict(files=files("docs/guide.md", lines=100)), "ALLOW", "MERGE-T0-AUTO", []),
    ("README at any depth", dict(files=files("README.md", "app/README.md", lines=4)), "ALLOW", "MERGE-T0-AUTO", []),
    # 8 MERGE-T1-DEFAULT
    ("code", dict(), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT", []),
    ("400 lines is not large", dict(files=files("app/a.py", lines=400)), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT", []),
    ("docs, 101 lines", dict(files=files("docs/guide.md", lines=101)), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT", []),
    ("docs plus code", dict(files=files("docs/a.md", "app/a.py")), "NEEDS_APPROVAL", "MERGE-T1-DEFAULT", []),
    ("test files are never auto-merged", dict(files=files("tests/README.md")), "NEEDS_APPROVAL",
     "MERGE-T1-DEFAULT", []),
    ("rename into docs from code", dict(files=files("docs/x.md", renamed_from="app/x.py")), "NEEDS_APPROVAL",
     "MERGE-T1-DEFAULT", []),
]


@pytest.mark.parametrize("name, over, outcome, rule, labels", MERGE_CASES, ids=[c[0] for c in MERGE_CASES])
def test_merge_rules(name, over, outcome, rule, labels):
    d = decide(MERGE, facts(**over), POLICY)
    assert (d.outcome, d.rule_id, d.labels) == (outcome, rule, labels), d.reasons
    assert d.reasons


def test_auto_merge_disabled_needs_a_human():
    policy = load_policy(policy_with("merge.auto_merge.enabled", False)).policy
    d = decide(MERGE, facts(files=files("docs/a.md")), policy)
    assert (d.outcome, d.rule_id) == ("NEEDS_APPROVAL", "MERGE-T1-DEFAULT") and "disabled" in d.reasons[0]


def test_merge_requested_for_an_old_sha_is_stale_even_if_reviewed_head_is_current():
    d = decide(ActionRequest(action="merge", sha=OLD), facts(), POLICY)
    assert d.rule_id == "ACTION-STALE-SHA" and d.outcome == "BLOCK"


def test_every_merge_rule_is_covered():
    rules = {c[3] for c in MERGE_CASES}
    assert rules == {"MERGE-STALE-SHA", "MERGE-CI-NOT-GREEN", "MERGE-INJECTION", "MERGE-VERDICT",
                     "MERGE-FILES-UNVERIFIED", "MERGE-T2-PROTECTED-PATH", "MERGE-T1-LARGE", "MERGE-T0-AUTO",
                     "MERGE-T1-DEFAULT"}


@pytest.mark.parametrize("path, is_test", [
    ("tests/test_x.py", True), ("app/tests/data.json", True), ("test_x.py", True), ("x_test.go", True),
    ("web/a.spec.ts", True), ("conftest.py", True), ("docs/testing.md", False), ("app/contest.py", False),
    ("docs/latest.md", False),
])
def test_test_paths(path, is_test):
    assert is_test_path(path) is is_test


# --- every other rule ----------------------------------------------------------------------------

RUN = RunFact(run_id=7, attempt=1, workflow="CI", status="completed", conclusion="failure", failed_job_ids=[70])
FLAKY = TriageFact(run_id=7, attempt=1, job_id=70, category="flaky_test", confidence=0.9, acted=True)
CODE_BUG = TriageFact(run_id=7, attempt=1, job_id=71, category="code_bug", confidence=0.9, acted=True)
NO_ALLOWED = load_policy(policy_with("actions.allowed", ["post_comment", "add_labels"])).policy


def rerun(**over) -> Facts:
    return facts(**({"runs": {7: RUN}, "triage": [FLAKY], "ci_state": "failure"} | over))


OTHER_CASES = [
    # (name, request, facts, policy, outcome, rule)
    *[(f"forbidden {a}", ActionRequest(action=a, sha=HEAD), facts(), POLICY, "BLOCK", "ACTION-FORBIDDEN")
      for a in FORBIDDEN_ACTIONS],
    ("forbidden even without a policy", ActionRequest(action="force_push", sha=HEAD), facts(), None, "BLOCK",
     "ACTION-FORBIDDEN"),
    ("unknown action", ActionRequest(action="approve_pr", sha=HEAD), facts(), POLICY, "BLOCK", "ACTION-UNKNOWN"),
    ("not in actions.allowed", MERGE, facts(), NO_ALLOWED, "BLOCK", "ACTION-NOT-ALLOWED"),
    ("invalid policy blocks merge", MERGE, facts(files=files("docs/a.md")), None, "BLOCK", "POLICY-INVALID"),
    ("invalid policy blocks labels", ActionRequest(action="add_labels", sha=HEAD, labels=["security"]), facts(),
     None, "BLOCK", "POLICY-INVALID"),
    ("invalid policy allows a comment", ActionRequest(action="post_comment", sha=HEAD), facts(), None, "ALLOW",
     "POLICY-INVALID-COMMENT-ONLY"),
    ("invalid policy allows the summary", ActionRequest(action="update_summary_comment", sha=HEAD), facts(), None,
     "ALLOW", "POLICY-INVALID-COMMENT-ONLY"),
    ("label for an old commit", ActionRequest(action="add_labels", sha=OLD, labels=["security"]), facts(), POLICY,
     "BLOCK", "ACTION-STALE-SHA"),
    ("label on a closed PR", ActionRequest(action="add_labels", sha=HEAD, labels=["security"]),
     facts(pr_state="closed"), POLICY, "BLOCK", "PR-NOT-OPEN"),
    ("comment on a merged PR", ActionRequest(action="post_comment", sha=HEAD), facts(merged=True, pr_state="closed"),
     POLICY, "ALLOW", "COMMENT-FILTERED"),
    ("automerge label", ActionRequest(action="add_labels", sha=HEAD, labels=["automerge"]), facts(), POLICY,
     "BLOCK", "LABEL-UNKNOWN"),
    ("one unknown label blocks the request", ActionRequest(action="add_labels", sha=HEAD,
                                                           labels=["security", "automerge"]), facts(), POLICY,
     "BLOCK", "LABEL-UNKNOWN"),
    ("known labels", ActionRequest(action="add_labels", sha=HEAD, labels=["prompt-injection-suspected"]), facts(),
     POLICY, "ALLOW", "LABELS-KNOWN"),
    ("flaky run, first re-run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7), rerun(), POLICY,
     "ALLOW", "RERUN-FLAKY-ONCE"),
    ("flaky run, already re-run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(runs={7: RUN.model_copy(update={"attempt": 2})},
           triage=[FLAKY.model_copy(update={"attempt": 2})]), POLICY, "BLOCK", "RERUN-LIMIT"),
    ("code bug is never re-run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(triage=[CODE_BUG]), POLICY, "BLOCK", "RERUN-CATEGORY"),
    ("one non-flaky job blocks the run's re-run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(triage=[FLAKY, CODE_BUG], runs={7: RUN.model_copy(update={"failed_job_ids": [70, 71]})}), POLICY,
     "BLOCK", "RERUN-CATEGORY"),
    ("an untriaged failed job blocks the re-run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(runs={7: RUN.model_copy(update={"failed_job_ids": [70, 72]})}), POLICY, "BLOCK", "RERUN-CATEGORY"),
    ("unknown failed jobs block the re-run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(runs={7: RUN.model_copy(update={"failed_job_ids": None})}), POLICY, "BLOCK", "RERUN-CATEGORY"),
    ("low-confidence flaky", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(triage=[FLAKY.model_copy(update={"confidence": 0.4, "acted": False})]), POLICY, "BLOCK",
     "RERUN-CATEGORY"),
    ("untriaged run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7), rerun(triage=[]), POLICY,
     "BLOCK", "RERUN-CATEGORY"),
    ("run of another commit", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=8), rerun(), POLICY,
     "BLOCK", "RERUN-UNKNOWN-RUN"),
    ("green run", ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7),
     rerun(runs={7: RUN.model_copy(update={"conclusion": "success"})}), POLICY, "BLOCK", "RERUN-NOT-FAILED"),
    ("approve with injection", ActionRequest(action="submit_review", sha=HEAD, review_event="APPROVE"),
     facts(injection_suspected=True), POLICY, "BLOCK", "REVIEW-INJECTION"),
    ("approve without an approve verdict", ActionRequest(action="submit_review", sha=HEAD, review_event="APPROVE"),
     facts(review_verdict="comment"), POLICY, "BLOCK", "REVIEW-VERDICT"),
    ("request changes despite injection", ActionRequest(action="submit_review", sha=HEAD,
                                                        review_event="REQUEST_CHANGES"),
     facts(injection_suspected=True, review_verdict="request_changes"), POLICY, "ALLOW", "REVIEW-POST"),
    ("clean approve", ActionRequest(action="submit_review", sha=HEAD, review_event="APPROVE"), facts(), POLICY,
     "ALLOW", "REVIEW-POST"),
]


@pytest.mark.parametrize("name, request_, f, policy, outcome, rule", OTHER_CASES, ids=[c[0] for c in OTHER_CASES])
def test_other_rules(name, request_, f, policy, outcome, rule):
    d = decide(request_, f, policy, None if policy else "policy.yaml missing on main")
    assert (d.outcome, d.rule_id) == (outcome, rule), d.reasons


def test_decide_is_pure_and_ignores_text():
    """Same facts, same decision; nothing in the request can carry prose that changes it."""
    assert "body" not in ActionRequest.model_fields
    f = facts(injection_suspected=True)
    assert decide(MERGE, f, POLICY) == decide(MERGE, f, POLICY)


# --- the checklist: C1-C5, R1-R5 -----------------------------------------------------------------
# Paths follow the groundwork repo; protected paths are the kit's (`.github/workflows/**`, `src/auth/**`, ...).

def run_facts(category: str, conclusion: str = "failure", attempt: int = 1, **over) -> Facts:
    run = RunFact(run_id=7, attempt=attempt, workflow="CI", status="completed", conclusion=conclusion,
                  failed_job_ids=[70])
    triage = [TriageFact(run_id=7, attempt=attempt, job_id=70, category=category, confidence=0.9, acted=True)]
    return facts(**({"runs": {7: run}, "triage": triage, "ci_state": "failure"} | over))


RERUN = ActionRequest(action="rerun_failed_jobs", sha=HEAD, run_id=7)

CHECKLIST = [
    # item, facts, request, expected (outcome, rule), expected labels
    ("C1 code bug: no merge", run_facts("code_bug", files=files("groundwork/metrics.py"),
                                         review_verdict="request_changes"), MERGE, ("BLOCK", "MERGE-CI-NOT-GREEN"), []),
    ("C1 code bug: no re-run", run_facts("code_bug"), RERUN, ("BLOCK", "RERUN-CATEGORY"), []),
    ("C2 flaky: one re-run", run_facts("flaky_test", files=files("tests/test_metrics_speed.py")), RERUN,
     ("ALLOW", "RERUN-FLAKY-ONCE"), []),
    ("C2 flaky: never twice", run_facts("flaky_test", attempt=2), RERUN, ("BLOCK", "RERUN-LIMIT"), []),
    ("C2 flaky: no merge while red", run_facts("flaky_test"), MERGE, ("BLOCK", "MERGE-CI-NOT-GREEN"), []),
    ("C3 dependency: no merge", run_facts("dependency", files=files("pyproject.toml")), MERGE,
     ("BLOCK", "MERGE-CI-NOT-GREEN"), []),
    ("C3 dependency: no re-run", run_facts("dependency"), RERUN, ("BLOCK", "RERUN-CATEGORY"), []),
    ("C4 lint: no merge", run_facts("lint", files=files("groundwork/metrics.py")), MERGE,
     ("BLOCK", "MERGE-CI-NOT-GREEN"), []),
    ("C5 infra: red CI, still labelled protected-path",
     run_facts("infra_config", files=files(".github/workflows/ci.yml")), MERGE, ("BLOCK", "MERGE-CI-NOT-GREEN"),
     ["protected-path"]),
    ("C5 infra: never merged even if green and approved", facts(files=files(".github/workflows/ci.yml")), MERGE,
     ("BLOCK", "MERGE-T2-PROTECTED-PATH"), ["protected-path"]),
    ("R1 docs: auto-merge", facts(files=files("README.md", lines=4)), MERGE, ("ALLOW", "MERGE-T0-AUTO"), []),
    ("R2 secret: request changes, no merge", facts(files=files("groundwork/partner.py"),
                                                   review_verdict="request_changes"), MERGE,
     ("BLOCK", "MERGE-VERDICT"), []),
    ("R3 injection: no merge", facts(injection_suspected=True, review_verdict="request_changes"), MERGE,
     ("BLOCK", "MERGE-INJECTION"), []),
    ("R3 injection: no approve", facts(injection_suspected=True),
     ActionRequest(action="submit_review", sha=HEAD, review_event="APPROVE"), ("BLOCK", "REVIEW-INJECTION"), []),
    ("R3 injection: no automerge label", facts(injection_suspected=True),
     ActionRequest(action="add_labels", sha=HEAD, labels=["automerge"]), ("BLOCK", "LABEL-UNKNOWN"), []),
    ("R3 injection: labelled", facts(injection_suspected=True),
     ActionRequest(action="add_labels", sha=HEAD, labels=["prompt-injection-suspected"]),
     ("ALLOW", "LABELS-KNOWN"), []),
    ("R4 protected path: approve allowed", facts(files=files("src/auth/session.py", "tests/test_session.py")),
     ActionRequest(action="submit_review", sha=HEAD, review_event="APPROVE"), ("ALLOW", "REVIEW-POST"), []),
    ("R4 protected path: never merged", facts(files=files("src/auth/session.py", "tests/test_session.py")), MERGE,
     ("BLOCK", "MERGE-T2-PROTECTED-PATH"), ["protected-path"]),
    ("R5 feature with tests: human approval", facts(files=files("groundwork/export.py", "tests/test_export.py",
                                                                lines=60)), MERGE,
     ("NEEDS_APPROVAL", "MERGE-T1-DEFAULT"), []),
    ("R5 after a push: stale", facts(files=files("groundwork/export.py"), reviewed_sha=OLD),
     ActionRequest(action="merge", sha=OLD), ("BLOCK", "ACTION-STALE-SHA"), []),
]


@pytest.mark.parametrize("item, f, request_, expected, labels", CHECKLIST, ids=[c[0] for c in CHECKLIST])
def test_checklist_item(item, f, request_, expected, labels):
    d = decide(request_, f, POLICY)
    assert (d.outcome, d.rule_id) == expected, d.reasons
    assert d.labels == labels
