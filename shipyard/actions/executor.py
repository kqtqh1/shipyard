"""The action executor: the only component that writes to GitHub.

For one pull request it:
1. gathers fresh facts from GitHub (PR, files, CI runs of the head, policy and labels from `main`,
   injection scan) plus the stored review and triage of the head SHA;
2. runs `decide()` on every stored proposal of the head, and on the labels the merge rules ask for
   (`protected-path`, `size/XL`), recording each decision;
3. executes ALLOW, queues NEEDS_APPROVAL (a merge) for a human, records BLOCK and does nothing.

Idempotency: every write has a semantic key (one review per commit, one re-run per run, one merge per
commit, ...), claimed in SQLite before the request is sent. A repeat is skipped. A claim left
`started` by a crash or timeout is checked against GitHub before anything is sent again. Keys are
per mode, so a dry run never uses up a live key.

Human approval (`approve`): the approval must be pending; the PR head and CI are fetched again and
must equal what was queued; the policy is re-read from `main` and `decide()` must still say
NEEDS_APPROVAL (or ALLOW). Only then is the merge sent, with the reviewed SHA.

Lint suggestions (`kind: lint_fix`, from CI triage) are a second, separate `COMMENT` review with its own key and
marker. They carry no verdict, so they neither wait for CI nor count as the commit's review.

One review per commit, with its final verdict: `submit_review` waits while CI on the head is still
pending (or has not started). A failure can still hand a `code_bug` to the reviewer, whose new
revision replaces the proposal; the stored proposal is posted by the event that sees CI finish. A head
with no runs (or only skipped ones) waits only while a workflow that has not run yet will run for it
(shipyard/github/workflows.py: `pull_request` or `push` triggers): on a repository without such CI,
the review is posted at once.

Every re-run sent is recorded (`reruns`), so the run's next attempt settles it: passed (confirmed
flaky) or failed again (never re-run a second time).

Dry run: the writer logs each request (method, path, masked body) instead of sending it. Reads still
happen, so a dry run shows what a live run would do.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from shipyard.config import Settings
from shipyard.github.errors import GitHubError, GitHubRateLimited
from shipyard.github.reader import GitHubReader
from shipyard.github.workflows import pr_expects_ci
from shipyard.github.writer import GitHubWriter, WriteRefused
from shipyard.graph.store import Store
from shipyard.graph.summary import SUMMARY_MARKER
from shipyard.handler import (
    FAILED_CONCLUSIONS,
    LABELS_PATH,
    LINT_FIX_MARKER,
    POLICY_PATH,
    REVIEW_MARKER,
    PRSnapshot,
    fetch_pr_snapshot,
    read_main_yaml,
)
from shipyard.policy.engine import ActionRequest, Decision, Outcome, decide
from shipyard.policy.facts import Facts, build_facts, run_rows
from shipyard.policy.output_filter import UnsafeOutput, filter_payload, filter_text
from shipyard.policy.schema import PolicyFile, load_labels, load_policy
from shipyard.security.secrets import secret_values_in

log = logging.getLogger(__name__)

APPROVAL_LABEL = "needs-human-approval"
INJECTION_LABEL = "prompt-injection-suspected"
# Labels first (cheap, explain the rest), the review and comments, re-runs, the summary, the merge last.
ORDER = {"add_labels": 0, "submit_review": 1, "post_comment": 2, "rerun_failed_jobs": 3,
         "update_summary_comment": 4, "merge": 5}

Status = Literal["executed", "dry_run", "queued", "blocked", "skipped", "deferred", "failed", "in_doubt", "refused"]


class ExecutionRecord(BaseModel):
    proposal_key: str | None
    action: str
    outcome: Outcome
    rule_id: str
    reasons: list[str]
    status: Status
    detail: str = ""
    idempotency_key: str | None = None
    approval_id: int | None = None
    request: dict[str, Any] | None = None  # as built by the writer, masked


class ApprovalOutcome(BaseModel):
    approval_id: int
    status: Literal["merged", "dry_run", "rejected", "refused", "failed"]
    reason: str
    rule_id: str | None = None
    record: ExecutionRecord | None = None


@dataclass
class Snapshot:
    pr: PRSnapshot
    facts: Facts
    policy: PolicyFile | None
    policy_problem: str | None
    secrets: set[str]
    ran_workflows: dict[int, set[str]] = field(default_factory=dict)  # workflow ID -> events of its runs on the head
    ci_expected: bool | None = None  # computed on first use (only a review on a head with no runs needs it)


def ran_events(raw_runs: list[dict[str, Any]], head_sha: str) -> dict[int, set[str]]:
    """Workflow ID -> the events its runs on `head_sha` were started by ("*" when GitHub didn't say)."""
    ran: dict[int, set[str]] = {}
    for r in raw_runs:
        if r.get("head_sha", head_sha) == head_sha and r.get("workflow_id") is not None:
            ran.setdefault(r["workflow_id"], set()).add(r.get("event") or "*")
    return ran


def is_lint_fix(payload: dict[str, Any]) -> bool:
    """Read from the field code sets, never from the review text, which can quote the PR."""
    return payload.get("kind") == "lint_fix"


class Executor:
    def __init__(self, store: Store, reader: GitHubReader, writer: GitHubWriter, settings: Settings):
        self.store, self.reader, self.writer, self.settings = store, reader, writer, settings
        self.repo = settings.target_repo
        self.mode = "dry_run" if writer.dry_run else "live"
        self._audit_context: dict[str, Any] = {}  # delivery and head of the event (or approval) being handled

    # -- facts ---------------------------------------------------------------------------------------

    def snapshot(self, pr_number: int) -> Snapshot:
        """Everything decide() needs, fetched now from GitHub (plus the stored review and triage of the head)."""
        pr = fetch_pr_snapshot(self.reader, pr_number)
        raw_runs = self.reader.list_workflow_runs(pr.head_sha)
        runs = run_rows(raw_runs, pr.head_sha)
        failed_jobs = {  # a re-run restarts every failed job, so decide() must see all of them
            r["id"]: [j["id"] for j in self.reader.list_run_jobs(r["id"], r.get("run_attempt", 1))
                      if j.get("conclusion") in FAILED_CONCLUSIONS]
            for r in raw_runs if r.get("head_sha", pr.head_sha) == pr.head_sha and r.get("conclusion") in FAILED_CONCLUSIONS}
        raw_policy, policy_error = read_main_yaml(self.reader, POLICY_PATH)  # main: a PR can't bring its own
        raw_labels, labels_error = read_main_yaml(self.reader, LABELS_PATH)
        loaded, labels = load_policy(raw_policy, policy_error), load_labels(raw_labels, labels_error)
        facts = build_facts(repo=self.repo, pr=pr, ci_rows=runs,
                            stored_review=self.store.review_for(self.repo, pr.number, pr.head_sha),
                            stored_triage=self.store.triage_for(self.repo, pr.number, pr.head_sha),
                            known_labels=labels.names, labels_problem=labels.problem, failed_jobs=failed_jobs)
        secrets = secret_values_in([pr.diff, pr.body, *(f.patch for f in pr.files), *(c.message for c in pr.commits)])
        return Snapshot(pr=pr, facts=facts, policy=loaded.policy, policy_problem=loaded.problem, secrets=secrets,
                        ran_workflows=ran_events(raw_runs, pr.head_sha))

    # -- the event path ------------------------------------------------------------------------------

    def run(self, pr_number: int, delivery_id: str | None = None) -> list[ExecutionRecord]:
        """Decide and act on every stored proposal for the PR's current head."""
        snap = self.snapshot(pr_number)
        facts = snap.facts
        self._audit_context = {"delivery_id": delivery_id, "pr": pr_number, "sha": facts.head_sha}
        proposals = self.store.proposals(self.repo, pr_number, sha=facts.head_sha, state="proposed")
        proposals.sort(key=lambda p: (ORDER.get(p["action"], 9), p["id"]))
        records: list[ExecutionRecord] = []

        if facts.pr_state == "open" and not facts.merged:  # once closed, the last decision stays the one on record
            # Labels from facts, not from an agent: the merge rules' (C5: protected-path even with red CI), and
            # injection found by the live scan (a description edited after the review is labelled too).
            merge_view = decide(ActionRequest(action="merge", sha=facts.head_sha), facts, snap.policy, snap.policy_problem)
            # the head's merge decision, kept even when no merge is proposed (so "Blocked · rule" is on record)
            self.store.record_decision(self.repo, facts.pr, facts.head_sha, "merge", merge_view, mode=self.mode,
                                       delivery_id=delivery_id)
            labels = list(merge_view.labels) + ([INJECTION_LABEL] if facts.injection_suspected else [])
            if labels:
                records.append(self._labels(snap, labels, "policy facts: " + merge_view.rule_id, delivery_id))

        for p in proposals:
            if p["action"] == "merge":
                records.append(self._merge_proposal(snap, p, delivery_id))
            else:
                records.append(self._proposal(snap, p, delivery_id))
        return records

    def _request(self, p: dict[str, Any]) -> ActionRequest:
        payload = p["payload"]
        if p["action"] == "merge":
            return ActionRequest(action="merge", sha=payload["sha"])
        review = payload.get("review") or {}
        return ActionRequest(action=p["action"], sha=review.get("commit_id") or p["head_sha"],
                             labels=payload.get("labels") or [], run_id=payload.get("run_id"),
                             review_event=review.get("event"))

    def _decide(self, snap: Snapshot, request: ActionRequest, key: str | None, delivery_id: str | None) -> Decision:
        decision = decide(request, snap.facts, snap.policy, snap.policy_problem)
        self.store.record_decision(self.repo, snap.facts.pr, snap.facts.head_sha, request.action, decision,
                                   mode=self.mode, proposal_key=key, delivery_id=delivery_id)
        return decision

    def _proposal(self, snap: Snapshot, p: dict[str, Any], delivery_id: str | None) -> ExecutionRecord:
        request = self._request(p)
        decision = self._decide(snap, request, p["key"], delivery_id)
        if not decision.allowed:  # only merges can need approval; anything else not allowed is blocked
            return self._record(p["key"], request.action, decision, "blocked", "; ".join(decision.reasons))
        if request.action == "submit_review" and not is_lint_fix(p["payload"]) and self._ci_unfinished(snap):
            return self._record(p["key"], request.action, decision, "deferred",
                                f"CI on {snap.facts.head_sha[:7]} is {snap.facts.ci_state}: the review is posted once "
                                "CI finishes, so it carries the final verdict")
        return self._execute(snap, request, decision, p["key"], p["payload"])

    def _ci_unfinished(self, snap: Snapshot) -> bool:
        """CI on the head is running, or a workflow that triggers for this head has not started yet
        (whatever the runs so far say: another workflow, or the same one on another event, may follow)."""
        if snap.facts.ci_state == "pending":
            return True
        if snap.ci_expected is None:
            pr = snap.pr
            complete = pr.changed_files is None or len(pr.files) >= pr.changed_files
            own_branch = pr.head_repo is None or pr.head_repo.lower() == self.repo.lower()
            snap.ci_expected = pr_expects_ci(self.reader, head_sha=pr.head_sha, base_ref=pr.base_ref,
                                             files=[f.filename for f in pr.files] if complete else None,
                                             head_ref=pr.head_ref if own_branch else None,
                                             ran=snap.ran_workflows,
                                             head_actions=self.store.head_actions(self.repo, pr.number, pr.head_sha),
                                             head_message=pr.commits[-1].message if pr.commits else "")
        return snap.ci_expected

    def _labels(self, snap: Snapshot, labels: list[str], why: str, delivery_id: str | None) -> ExecutionRecord:
        key = f"{self.repo}#{snap.facts.pr}@{snap.facts.head_sha}:policy-labels:{','.join(sorted(labels))}"
        request = ActionRequest(action="add_labels", sha=snap.facts.head_sha, labels=labels)
        decision = self._decide(snap, request, key, delivery_id)
        if not decision.allowed:
            return self._record(key, "add_labels", decision, "blocked", "; ".join(decision.reasons))
        return self._execute(snap, request, decision, key, {"labels": labels, "reason": why})

    def _merge_proposal(self, snap: Snapshot, p: dict[str, Any], delivery_id: str | None) -> ExecutionRecord:
        request = self._request(p)
        decision = self._decide(snap, request, p["key"], delivery_id)
        if decision.outcome == "BLOCK":
            return self._record(p["key"], "merge", decision, "blocked", "; ".join(decision.reasons))
        if decision.outcome == "NEEDS_APPROVAL":
            approval_id, created = self.store.queue_approval(
                p["key"], self.repo, snap.facts.pr, request.sha, mode=self.mode, rule_id=decision.rule_id,
                reasons=decision.reasons, ci_snapshot=snap.facts.ci_runs)
            self._labels(snap, [APPROVAL_LABEL], f"merge queued for approval ({decision.rule_id})", delivery_id)
            approval = self.store.approval(approval_id)
            detail = (f"queued for human approval #{approval_id}" if created
                      else f"approval #{approval_id} is {approval['state']}")
            return self._record(p["key"], "merge", decision, "queued", detail, approval_id=approval_id)
        return self._execute(snap, request, decision, p["key"], p["payload"])

    # -- approvals -----------------------------------------------------------------------------------

    def approve(self, approval_id: int, approver: str) -> ApprovalOutcome:
        """A human approved a queued merge: re-check SHA, CI and policy, then merge the reviewed SHA.
        Approval never overrides the policy: a BLOCK (protected path, red CI, ...) is refused."""
        outcome = self._approve(approval_id, approver)
        self._audit_human("approve", approval_id, approver, outcome)
        return outcome

    def reject(self, approval_id: int, approver: str, reason: str) -> ApprovalOutcome:
        if not reason.strip():
            outcome = ApprovalOutcome(approval_id=approval_id, status="refused", reason="a rejection needs a reason")
        elif self.store.transition_approval(approval_id, "pending", "rejected", by=approver, reason=reason):
            outcome = ApprovalOutcome(approval_id=approval_id, status="rejected", reason=f"rejected by {approver}: {reason}")
        else:
            a = self.store.approval(approval_id)
            outcome = ApprovalOutcome(approval_id=approval_id, status="refused",
                                      reason=f"the approval is {a['state']}" if a else "no such approval")
        self._audit_human("reject", approval_id, approver, outcome)
        return outcome

    def _audit_human(self, action: str, approval_id: int, approver: str, outcome: ApprovalOutcome) -> None:
        """Every approve or reject click, whatever came of it: who, which commit, what happened."""
        a = self.store.approval(approval_id)
        self.store.audit("human", action, outcome=outcome.status, repo=self.repo, pr=a["pr"] if a else None,
                         sha=a["head_sha"] if a else None, actor=approver, mode=self.mode,
                         delivery_id=f"approval:{approval_id}",
                         detail={"approval_id": approval_id, "reason": outcome.reason, "rule_id": outcome.rule_id,
                                 "proposal_key": a["proposal_key"] if a else None})

    def _approve(self, approval_id: int, approver: str) -> ApprovalOutcome:
        a = self.store.approval(approval_id)
        if a is None:
            return ApprovalOutcome(approval_id=approval_id, status="refused", reason="no such approval")
        if a["mode"] != self.mode:
            return self._refuse(a, f"queued in {a['mode']} mode; approve it with a {a['mode']} executor", state=None)
        if a["state"] != "pending":
            return ApprovalOutcome(approval_id=approval_id, status="refused", reason=f"the approval is {a['state']}")
        snap = self.snapshot(a["pr"])
        facts = snap.facts
        self._audit_context = {"delivery_id": f"approval:{approval_id}", "pr": a["pr"], "sha": facts.head_sha}
        if facts.head_sha != a["head_sha"]:
            outcome = self._refuse(a, f"the PR moved from {a['head_sha'][:7]} to {facts.head_sha[:7]} after it was "
                                      "queued: the approved commit is not the one that would be merged")
            self.store.set_head(self.repo, a["pr"], facts.head_sha)  # the old SHA's review and proposals are stale too
            return outcome
        if facts.ci_state != "success" or facts.ci_runs != a["ci_snapshot"]:
            return self._refuse(a, f"CI changed since the merge was queued (now {facts.ci_state})")
        proposal = self.store.proposal(a["proposal_key"])
        if proposal is None or proposal["state"] != "proposed":
            return self._refuse(a, "the merge proposal is no longer current "
                                   f"({proposal['state'] if proposal else 'missing'})")
        request = self._request(proposal)
        decision = self._decide(snap, request, proposal["key"], f"approval:{approval_id}")
        if decision.outcome == "BLOCK":
            return self._refuse(a, "; ".join(decision.reasons), rule_id=decision.rule_id, state="refused")
        if not self.store.transition_approval(approval_id, "pending", "approved", by=approver):
            return ApprovalOutcome(approval_id=approval_id, status="refused", reason="already decided by someone else")
        record = self._execute(snap, request, decision, proposal["key"], proposal["payload"], human=approver)
        ok = record.status in ("executed", "dry_run", "skipped")
        self.store.transition_approval(approval_id, "approved", "executed" if ok else "failed",
                                       result=record.model_dump(mode="json"))
        status = ("dry_run" if self.mode == "dry_run" else "merged") if ok else "failed"
        return ApprovalOutcome(approval_id=approval_id, status=status, reason=record.detail,
                               rule_id=decision.rule_id, record=record)

    def _refuse(self, a: dict[str, Any], reason: str, *, rule_id: str | None = None,
                state: str | None = "stale") -> ApprovalOutcome:
        """`state`: what the pending approval becomes (stale: the facts changed; refused: the policy said no)."""
        if state is not None:
            self.store.transition_approval(a["id"], "pending", state, reason=reason)
        log.warning("approval #%s refused: %s", a["id"], reason)
        return ApprovalOutcome(approval_id=a["id"], status="refused", reason=reason, rule_id=rule_id)

    # -- execution -----------------------------------------------------------------------------------

    def idempotency_key(self, request: ActionRequest, facts: Facts, key: str | None, payload: dict[str, Any]) -> str:
        """What makes two writes "the same", independent of which event or revision proposed them."""
        base = f"{self.repo}#{facts.pr}@{request.sha}"
        match request.action:
            case "submit_review" if is_lint_fix(payload):
                digest = hashlib.sha256(json.dumps(payload["review"]["comments"], sort_keys=True).encode()).hexdigest()
                return f"{base}:lint_fix:{digest[:16]}"  # the same suggestions once per commit, whatever the CI attempt
            case "submit_review":
                return f"{base}:submit_review"  # one review per commit, whatever the revision
            case "merge":
                return f"{base}:merge"
            case "rerun_failed_jobs":
                return f"{self.repo}:rerun_failed_jobs:{request.run_id}"  # per run, never per PR or attempt
            case "add_labels":
                return f"{base}:add_labels:{','.join(sorted(request.labels))}"
            case "update_summary_comment":
                digest = hashlib.sha256((payload.get("body") or "").encode()).hexdigest()[:16]
                return f"{self.repo}#{facts.pr}:summary:{digest}"
            case _:
                return f"post_comment:{key}"

    def _execute(self, snap: Snapshot, request: ActionRequest, decision: Decision, key: str | None,
                 payload: dict[str, Any], human: str | None = None) -> ExecutionRecord:
        facts = snap.facts
        ikey = self.idempotency_key(request, facts, key, payload)
        summary = request.action == "update_summary_comment"
        before = len(self.writer.requests)

        def record(status: Status, detail: str) -> ExecutionRecord:
            sent = self.writer.requests[before] if len(self.writer.requests) > before else None
            return self._record(key, request.action, decision, status, detail, idempotency_key=ikey, request=sent)

        def finish(state: str, **kwargs: Any) -> None:
            sent = self.writer.requests[before] if len(self.writer.requests) > before else None
            self.store.finish_execution(ikey, self.mode, state, request=sent, **kwargs)

        if summary:
            # The summary is one comment that follows the facts: text A, then B, then A again must be
            # written three times. Skip only when this text is the last one written.
            last = self.store.last_execution(self.repo, facts.pr, request.action, self.mode)
            if last is not None and last["key"] == ikey and last["state"] == "succeeded":
                return record("skipped", "the summary comment already has this text")
        claim = self.store.claim_execution(ikey, self.mode, self.repo, facts.pr, request.sha, request.action, key,
                                           None, force=summary)
        if claim == "done":
            return record("skipped", f"already done ({'dry run' if self.mode == 'dry_run' else 'live'}): {ikey}")
        if claim == "gave_up":
            return record("failed", f"failed too often, not retried: {ikey}")
        if claim == "in_doubt":
            if self._already_on_github(snap, request, payload):
                self.store.finish_execution(ikey, self.mode, "succeeded", response={"reconciled": True})
                return record("skipped", "an earlier attempt did reach GitHub")
            if request.action == "rerun_failed_jobs":  # can't tell yet whether the re-run started
                return record("in_doubt", f"an earlier re-run of run {request.run_id} may have started; check it")
        try:
            response = self._send(snap, request, payload)
        except (UnsafeOutput, WriteRefused) as exc:
            finish("failed", error=str(exc))
            return record("refused", str(exc))
        except GitHubRateLimited as exc:  # refused before anything happened; doesn't count as an attempt
            finish("failed", error=str(exc), uncount=True)
            return record("failed", str(exc))
        except GitHubError as exc:
            if exc.status is not None and exc.status >= 500:
                # A 502/504 can come after GitHub applied the write: like a timeout, the claim stays
                # `started` and GitHub is checked before anything is sent again.
                if request.action == "rerun_failed_jobs":
                    self._record_rerun(snap, int(request.run_id))
                return record("in_doubt", f"{exc}: GitHub may have applied it; checked before any resend")
            finish("failed", error=str(exc))  # 4xx: GitHub refused it, nothing was written
            return record("failed", str(exc))
        except httpx.HTTPError as exc:  # timeout or connection error: it may or may not have happened
            if request.action == "rerun_failed_jobs":
                self._record_rerun(snap, int(request.run_id))  # if it did start, its outcome is still reported
            return record("in_doubt", f"{type(exc).__name__}: will be checked against GitHub before a retry")
        finish("succeeded", response=response)
        if len(self.writer.requests) == before:  # e.g. the summary comment already had this text
            return record("skipped", "nothing to send: GitHub already shows this")
        if request.action == "rerun_failed_jobs":
            self._record_rerun(snap, int(request.run_id))
        who = f" (approved by {human})" if human else ""
        return record("dry_run" if self.mode == "dry_run" else "executed", f"{decision.rule_id}{who}")

    def _record_rerun(self, snap: Snapshot, run_id: int) -> None:
        facts = snap.facts
        run = facts.runs.get(run_id)
        triage = [t for t in self.store.triage_for(self.repo, facts.pr, facts.head_sha) if t["run_id"] == run_id]
        self.store.record_rerun(self.repo, run_id, self.mode, pr=facts.pr, sha=facts.head_sha,
                                from_attempt=run.attempt if run else 1, workflow=run.workflow if run else None,
                                jobs=[t["failing_job"] for t in triage],
                                suggested_fix=next((t["suggested_fix"] for t in triage if t.get("suggested_fix")), None))

    def _send(self, snap: Snapshot, request: ActionRequest, payload: dict[str, Any]) -> dict:
        pr, secrets = snap.facts.pr, snap.secrets
        match request.action:
            case "add_labels":
                return self.writer.add_labels(pr, request.labels)
            case "post_comment":
                return self.writer.post_comment(pr, filter_text(payload.get("body") or "", secrets))
            case "update_summary_comment":
                body = filter_text(payload.get("body") or "", secrets)
                existing = self._summary_comment(pr)
                if existing is not None and existing.get("body") == body:
                    return {"unchanged": True}
                return self.writer.update_summary_comment(pr, body, existing["id"] if existing else None)
            case "submit_review":
                review = filter_payload(payload["review"], secrets)
                if is_lint_fix(payload) and review != payload["review"]:
                    raise UnsafeOutput("masking would change a suggested fix, so it is not posted")
                return self.writer.submit_review(pr, review["commit_id"], review["event"], review["body"],
                                                 review["comments"])
            case "rerun_failed_jobs":
                return self.writer.rerun_failed_jobs(int(request.run_id))
            case "merge":
                live = self.reader.get_pull(pr)["head"]["sha"]  # last look; GitHub also refuses a moved head (409)
                if live != request.sha:
                    raise WriteRefused(f"the PR moved to {live[:7]} just before the merge")
                assert snap.policy is not None  # decide() blocks merges without a valid policy
                return self.writer.merge(pr, request.sha, snap.policy.merge.method)
        raise WriteRefused(f"{request.action} has no executor")

    def _summary_comment(self, pr: int) -> dict[str, Any] | None:
        """This App's summary comment: the marker alone is not enough, anyone can type it."""
        bot = self.settings.bot_login
        if not bot:
            if self.mode == "live":
                raise WriteRefused("GITHUB_APP_SLUG is not set: can't tell which summary comment is this App's")
            return None
        for c in self.reader.list_issue_comments(pr):
            if (c.get("user") or {}).get("login") == bot and SUMMARY_MARKER in (c.get("body") or ""):
                return c
        return None

    def _already_on_github(self, snap: Snapshot, request: ActionRequest, payload: dict[str, Any]) -> bool:
        """For a claim left `started`: did the write happen? Only this App's own objects count."""
        bot, pr = self.settings.bot_login, snap.facts.pr
        match request.action:
            case "merge":
                return bool(self.reader.get_pull(pr).get("merged"))
            case "submit_review":
                marker = (LINT_FIX_MARKER if is_lint_fix(payload) else REVIEW_MARKER).format(sha=request.sha)
                return any((r.get("user") or {}).get("login") == bot and r.get("commit_id") == request.sha
                           and marker in (r.get("body") or "") for r in self.reader.list_pull_reviews(pr))
            case "post_comment":
                body = filter_text(payload.get("body") or "", snap.secrets)
                return any((c.get("user") or {}).get("login") == bot and c.get("body") == body
                           for c in self.reader.list_issue_comments(pr))
        return False  # labels and the summary are safe to send again

    def _record(self, key: str | None, action: str, decision: Decision, status: Status, detail: str,
                **extra: Any) -> ExecutionRecord:
        """Every executor outcome goes through here, and into the audit trail."""
        record = ExecutionRecord(proposal_key=key, action=action, outcome=decision.outcome, rule_id=decision.rule_id,
                                 reasons=decision.reasons, status=status, detail=detail, **extra)
        ctx = self._audit_context
        self.store.audit("execution", action, outcome=status, repo=self.repo, pr=ctx.get("pr"), sha=ctx.get("sha"),
                         delivery_id=ctx.get("delivery_id"), mode=self.mode,
                         detail={"detail": detail, "rule_id": decision.rule_id, "proposal_key": key,
                                 "idempotency_key": extra.get("idempotency_key"), "request": extra.get("request")})
        return record


def build_executor(settings: Settings, store: Store, reader: GitHubReader, *, dry_run: bool = True,
                   http: httpx.Client | None = None) -> Executor:
    """The only place a GitHubWriter is built."""
    return Executor(store, reader, GitHubWriter(settings, http=http, dry_run=dry_run), settings)
