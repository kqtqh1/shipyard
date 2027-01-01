"""Supervisor: a LangGraph StateGraph that coordinates CI triage and PR review per commit.

    record ──► triage? ──► decide ──► review? ──► gate ──► policy ──► summarize ──► execute
      │                                                       ▲
      └──────────────────── duplicate delivery ───────────────┘

Routing is plain code (`route_after_record`, `review_reason`), never a model call:

| Event | Route |
|---|---|
| `pull_request` | review the head, and triage any failed CI job not yet triaged |
| `workflow_run` failed | triage the event's failed jobs; review only for a `code_bug` handoff |
| `workflow_run` green | no model call: re-evaluate the merge proposal |
| event for an old SHA | record its CI runs under that SHA, nothing else |
| delivery seen before | nothing new; summary from stored state |

State is stored per (repo, PR, head SHA) in SQLite (`store.py`). The live PR head decides what is
current: every row for another SHA becomes stale, so a new push invalidates the old review and any
pending approval, and a late event for an old commit can never mark the new one stale.

A merge is proposed only when a stored review and green CI exist for the same SHA, in whichever order
they arrived. `policy` runs the pure policy engine over this event's proposals for the summary; the
binding decision is made again by the executor (`execute`), on facts fetched fresh from GitHub right
before it writes. This graph never writes to GitHub itself.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from shipyard import tracing
from shipyard.agents.pr_review.diff_mapper import map_file
from shipyard.config import Settings
from shipyard.github.reader import GitHubReader
from shipyard.graph.ci import CIStatus, ci_status
from shipyard.graph.store import Store
from shipyard.graph.summary import SUMMARY_MARKER, render_summary
from shipyard.handler import LINT_FIX_MARKER, REVIEW_MARKER, EventContext, FailedJob
from shipyard.policy.engine import ActionRequest
from shipyard.policy.engine import decide as policy_decide
from shipyard.policy.facts import build_facts
from shipyard.policy.schema import load_labels, load_policy
from shipyard.redact import mask_strings
from shipyard.security.injection import InjectionHit, InjectionReport, scan_pull_request
from shipyard.security.secrets import secret_values_in

log = logging.getLogger(__name__)

RERUN_NOTES = {"passed": "passed, so the failure was flaky",
               "failed_again": "failed again; it is not re-run a second time",
               "inconclusive": "inconclusive (cancelled or skipped); it is not re-run a second time"}
MAX_REVIEW_REVISIONS = 3  # per SHA: the first review, one handoff re-review, one retry after a model failure
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}


class Proposal(BaseModel):
    """A write some component would like. Stored once per key; the policy engine decides later."""

    key: str
    head_sha: str
    source: Literal["ci_triage", "pr_review", "supervisor"]
    action: str
    labels: list[str] = []
    body: str | None = None
    run_id: int | None = None
    review: dict[str, Any] | None = None  # ReviewPayload for submit_review
    merge: dict[str, Any] | None = None  # {sha, method, review_revision, verdict, ...}: shown, never decided on
    reason: str
    new: bool = True  # False when the same proposal was already stored by an earlier event


class StepTrace(BaseModel):
    node: str
    latency_ms: int
    llm_calls: int = 0
    models: list[str] = []
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class SupervisorResult(BaseModel):
    delivery_id: str
    duplicate: bool
    route: list[str]
    head_sha: str
    stale: bool
    invalidated: dict[str, int] = {}
    ci: CIStatus
    triage: list[Any] = []  # TriageResult objects produced by this event
    review: Any = None  # ReviewResult produced by this event
    review_reason: str | None = None
    current_review: dict[str, Any] | None = None  # stored review of the head SHA
    handoffs: list[dict[str, Any]] = []
    injection: InjectionReport
    proposals: list[Proposal] = []
    policy_decisions: list[dict[str, Any]] = []  # decide() on this event's proposals, for display
    merge_decision: dict[str, Any] | None = None  # decide() on merging the head, whether proposed or not
    executions: list[Any] = []  # ExecutionRecord per action the executor handled (empty without an executor)
    summary: str
    trace: list[StepTrace] = []
    notes: list[str] = []


class SupervisorState(TypedDict, total=False):
    ctx: EventContext
    delivery_id: str
    secrets: set[str]
    duplicate: bool
    head_sha: str
    stale: bool
    invalidated: dict[str, int]
    injection: InjectionReport
    triage_jobs: list[tuple[Any, FailedJob]]
    triage: list[Any]
    review: Any
    review_reason: str | None
    llm_ran: bool
    proposals: list[Proposal]
    policy_decisions: list[dict[str, Any]]
    merge_decision: dict[str, Any] | None
    executions: list[Any]
    summary: str
    route: list[str]
    trace: list[StepTrace]
    notes: list[str]


@dataclass
class SupervisorDeps:
    store: Store
    reader: GitHubReader
    settings: Settings
    triage: Callable[..., Any] | None = None
    review: Callable[..., Any] | None = None
    triage_max_jobs: int = 3
    fresh: bool = False  # ignore cached triage/review results and seen deliveries (prompt or model comparisons)
    executor: Any = None  # shipyard.actions.Executor; None: proposals and decisions only, nothing executed


def _key(repo: str, pr: int, sha: str, *parts: object) -> str:
    return ":".join([f"{repo}#{pr}@{sha}", *map(str, parts)])


def _trace(node: str, started: float, calls: list[Any] = ()) -> StepTrace:
    return StepTrace(
        node=node, latency_ms=int((time.monotonic() - started) * 1000), llm_calls=len(calls),
        models=sorted({c.model for c in calls}), prompt_tokens=sum(c.prompt_tokens or 0 for c in calls),
        completion_tokens=sum(c.completion_tokens or 0 for c in calls),
        total_tokens=sum(c.total_tokens or 0 for c in calls))


def injection_scan(ctx: EventContext) -> InjectionReport:
    """Deterministic scan of the live snapshot, on every event: the description can change after a review."""
    pr = ctx.pr
    files = [map_file(f.filename, f.status, f.patch, f.previous_filename) for f in pr.files]
    return scan_pull_request(pr.title, pr.body, [(c.sha, c.message) for c in pr.commits], files)


def handoff_covered(handoff: dict[str, Any], review: dict[str, Any]) -> bool:
    """The stored review already reported a finding on the handoff's file and line."""
    if handoff in review["handoffs"]:
        return True
    for f in review["result"]["findings"]:
        if f["file"] == handoff["file"] and (handoff["line"] is None or handoff["line"] in (f["line"], f["cited_line"])):
            return True
    return False


def build_supervisor(deps: SupervisorDeps):
    store, settings = deps.store, deps.settings
    repo = settings.target_repo

    # -- nodes ------------------------------------------------------------------------------------

    def record(state: SupervisorState) -> SupervisorState:
        started = time.monotonic()
        ctx = state["ctx"]
        pr, event = ctx.pr, ctx.event
        secrets = secret_values_in([pr.diff, pr.body, *(f.patch for f in pr.files), *(c.message for c in pr.commits)])
        tracing.add_secrets(secrets)
        duplicate = store.event_seen(state["delivery_id"]) and not deps.fresh
        notes: list[str] = []
        invalidated: dict[str, int] = {}
        if duplicate:
            notes.append(f"delivery {state['delivery_id']} was already processed: nothing new is done")
        else:
            store.record_event(state["delivery_id"], repo, pr.number, event.kind, event.action, event.head_sha)
            store.save_pull(repo, pr, secrets)
            invalidated = store.set_head(repo, pr.number, pr.head_sha)
            if invalidated:
                notes.append("new head " + pr.head_sha[:7] + ": marked stale "
                             + ", ".join(f"{n} {kind}" for kind, n in invalidated.items()))
            if pr.state != "open" and (n := store.retire_pull(repo, pr.number, f"the PR is {'merged' if pr.merged else pr.state}")):
                notes.append(f"the PR is no longer open: {n} pending approval(s) withdrawn")
            for run in ctx.ci_runs:
                store.record_ci_run(repo, pr.number, run.head_sha or event.head_sha, run)
            for rerun in store.update_rerun_outcomes(repo, pr.head_sha):
                notes.append(f"re-run of run {rerun['run_id']} finished on attempt {rerun['outcome_attempt']}: "
                             + RERUN_NOTES[rerun["outcome"]])
            latest = {(w.run_id, w.attempt) for w in ci_status(pr.head_sha, store.ci_runs(repo, pr.head_sha)).workflows}
            if superseded := store.supersede_triage(repo, pr.number, pr.head_sha, latest):
                notes.append(f"{superseded} triage result(s) of replaced CI attempts no longer apply")
        jobs: list[tuple[Any, FailedJob]] = []
        if not duplicate and not ctx.stale and event.action != "closed" and deps.triage is not None:
            for run in ctx.ci_runs:
                if not run.jobs_fetched:
                    continue  # another workflow's run on a CI event: its own event triages it
                if store.max_attempt(repo, run.id) > run.run_attempt:
                    notes.append(f"run {run.id} attempt {run.run_attempt} is not the latest attempt: not triaged")
                    continue
                failed = run.failed_jobs
                if not failed and run.conclusion in FAILED_CONCLUSIONS:
                    # e.g. startup_failure from an invalid workflow file: no job ran, so there is no log.
                    failed = [FailedJob(id=0, name="(no job ran)", conclusion=run.conclusion, html_url=run.html_url,
                                        failed_step=None, failed_step_number=None, log=None)]
                todo = [j for j in failed
                        if deps.fresh or not store.has_triage(repo, pr.number, run.id, run.run_attempt, j.id)]
                jobs += [(run, j) for j in todo[: deps.triage_max_jobs]]
                if len(todo) > deps.triage_max_jobs:
                    notes.append(f"run {run.id}: triaged {deps.triage_max_jobs} of {len(todo)} failed jobs")
        if ctx.stale:
            notes.append(f"event for {event.head_sha[:7]}, but the PR head is {pr.head_sha[:7]}: "
                         "only its CI runs were recorded")
        return {"secrets": secrets, "duplicate": duplicate, "head_sha": pr.head_sha, "stale": ctx.stale,
                "invalidated": invalidated, "injection": injection_scan(ctx), "triage_jobs": jobs, "triage": [],
                "review": None, "review_reason": None, "llm_ran": False, "proposals": [], "notes": notes,
                "policy_decisions": [], "merge_decision": None, "executions": [], "summary": "",
                "route": ["record"], "trace": [_trace("record", started)]}

    def triage(state: SupervisorState) -> SupervisorState:
        started = time.monotonic()
        ctx = state["ctx"]
        results, calls = [], []
        for run, job in state["triage_jobs"]:
            with tracing.span("ci_triage", inputs={"run_id": run.id, "attempt": run.run_attempt, "job_id": job.id}) as span:
                result = deps.triage(job, run, ctx.pr, ctx.policy, ctx.labels)
                span.metadata = {"model": result.model}
                span.outputs = {"category": result.category, "confidence": result.confidence, "acted": result.acted}
            store.save_triage(repo, ctx.pr.number, state["head_sha"], result, state["secrets"])
            store.record_agent_runs(state["delivery_id"], repo, ctx.pr.number, state["head_sha"], result.trace,
                                    output=result.model_dump(mode="json", exclude={"trace"}), secrets=state["secrets"])
            results.append(result)
            calls += result.trace
        return {"triage": results, "llm_ran": state["llm_ran"] or bool(calls), "route": [*state["route"], "triage"],
                "trace": [*state["trace"], _trace("triage", started, calls)]}

    def decide(state: SupervisorState) -> SupervisorState:
        """Deterministic: should the PR Review agent run for this event, and why."""
        reason = review_reason(state)
        return {"review_reason": reason, "route": [*state["route"], "decide"]}

    def review(state: SupervisorState) -> SupervisorState:
        started = time.monotonic()
        ctx = state["ctx"]
        sha = state["head_sha"]
        handoffs = current_handoffs(state)
        with tracing.span("pr_review", inputs={"pr": ctx.pr.number, "head_sha": sha, "handoffs": len(handoffs)}) as span:
            result = deps.review(ctx.pr, ctx.policy, ctx.labels, handoffs)
            span.metadata = {"model": result.model}
            span.outputs = {"verdict": result.verdict, "complete": result.complete,
                            "findings": [f"{f.severity}/{f.category}" for f in result.findings]}
        store.record_agent_runs(state["delivery_id"], repo, ctx.pr.number, sha, result.trace,
                                output=result.model_dump(mode="json", exclude={"trace"}), secrets=state["secrets"])
        revision = store.save_review(repo, ctx.pr.number, sha, result, handoffs, state["secrets"])
        notes = [*state["notes"], f"review revision {revision}: {state['review_reason']}"]
        return {"review": result, "llm_ran": True, "notes": notes, "route": [*state["route"], "review"],
                "trace": [*state["trace"], _trace("review", started, result.trace)]}

    def gate(state: SupervisorState) -> SupervisorState:
        """Deterministic: re-check the head, then turn results into stored proposals."""
        started = time.monotonic()
        ctx = state["ctx"]
        pr, sha = ctx.pr, state["head_sha"]
        notes = list(state["notes"])
        stale, invalidated = state["stale"], dict(state["invalidated"])
        if state["llm_ran"] and not stale:
            live = deps.reader.get_pull(pr.number)["head"]["sha"]
            if live != sha:  # pushed while the agents ran: their results describe old code
                stale = True
                for kind, n in store.set_head(repo, pr.number, live).items():
                    invalidated[kind] = invalidated.get(kind, 0) + n
                notes.append(f"PR moved to {live[:7]} while the agents ran: results for {sha[:7]} are stale "
                             "and nothing is proposed")
        proposals: list[Proposal] = []
        if not stale and not state["duplicate"]:
            # Built from stored results, not from this event's agents: a failure after a result was
            # saved (e.g. a GitHub error) can't lose its proposals; unchanged ones are not re-proposed.
            proposals += triage_proposals(state)
            proposals += review_proposals(state, notes)
            proposals += merge_proposals(state, notes)
        return {"stale": stale, "invalidated": invalidated, "proposals": proposals, "notes": notes,
                "route": [*state["route"], "gate"], "trace": [*state["trace"], _trace("gate", started)]}

    def policy(state: SupervisorState) -> SupervisorState:
        """Deterministic: what the policy engine says about this event's proposals (display only)."""
        started = time.monotonic()
        ctx = state["ctx"]
        pr = ctx.pr
        loaded, labels = load_policy(ctx.policy, ctx.policy_error), load_labels(ctx.labels, ctx.labels_error)
        decisions: list[dict[str, Any]] = []
        # ctx.pr is the live PR (also for an event about an old commit), so this describes the head.
        facts = build_facts(repo=repo, pr=pr, ci_rows=store.ci_runs(repo, pr.head_sha),
                            stored_review=store.review_for(repo, pr.number, pr.head_sha),
                            stored_triage=store.triage_for(repo, pr.number, pr.head_sha),
                            known_labels=labels.names, labels_problem=labels.problem,
                            failed_jobs={r.id: [j.id for j in r.failed_jobs] for r in ctx.ci_runs
                                         if r.jobs_fetched and r.head_sha in (None, pr.head_sha)})
        for p in state["proposals"]:
            request = ActionRequest(action=p.action, sha=p.merge["sha"] if p.merge else p.head_sha,
                                    labels=p.labels, run_id=p.run_id, review_event=(p.review or {}).get("event"))
            d = policy_decide(request, facts, loaded.policy, loaded.problem)
            decisions.append({"key": p.key, "action": p.action, **d.model_dump()})
        merge = policy_decide(ActionRequest(action="merge", sha=pr.head_sha), facts, loaded.policy, loaded.problem)
        merge_decision = merge.model_dump()
        return {"policy_decisions": decisions, "merge_decision": merge_decision,
                "route": [*state["route"], "policy"], "trace": [*state["trace"], _trace("policy", started)]}

    def summarize(state: SupervisorState) -> SupervisorState:
        started = time.monotonic()
        ctx = state["ctx"]
        pr = ctx.pr
        head = store.head(repo, pr.number) or pr.head_sha
        stored_review = store.review_for(repo, pr.number, head)
        injection = combined_injection(state, stored_review)
        merge = merge_state(state, head)[0]
        merge_decision = state.get("merge_decision") if head == pr.head_sha else None
        closed = None
        if ctx.event.action == "closed":  # the policy node didn't run: show the last decision on record
            mode = "dry_run" if ctx.dry_run else "live"
            closed = "merged" if pr.merged else "closed"
            merge_decision = next((d for d in reversed(store.decisions(repo, pr.number)) if d["action"] == "merge"
                                   and d["head_sha"] == head and d["mode"] == mode), None)
        stale_notes = []
        if state["invalidated"]:
            stale_notes.append("A new push superseded earlier commits: their review, CI triage and pending "
                               "approvals are stale and will not be acted on.")
        problem = load_policy(ctx.policy, ctx.policy_error).problem
        body = render_summary(
            pr=pr.number, head_sha=head, ci=ci_status(head, store.ci_runs(repo, head)),
            triage=store.triage_for(repo, pr.number, head), review=stored_review,
            injection_suspected=injection.suspected, injection_where=sorted({h.where for h in injection.hits}),
            merge=merge, stale_notes=stale_notes, policy_problem=problem,
            merge_decision=merge_decision, reruns=store.reruns_for(repo, pr.number, head), closed=closed)
        body = mask_strings(body, state["secrets"])
        proposals = list(state["proposals"])
        # Also for a redelivered `closed` event: its first attempt may have stopped before the summary was stored.
        if not state["duplicate"] or closed:
            digest = hashlib.sha256(body.encode()).hexdigest()[:12]
            key = _key(repo, pr.number, head, "summary", digest)
            status = store.add_proposal(key, repo, pr.number, head, "supervisor", "update_summary_comment",
                                        {"marker": SUMMARY_MARKER, "body": body}, state["secrets"])
            store.supersede_summaries(repo, pr.number, key)
            proposals.append(Proposal(key=key, head_sha=head, source="supervisor", action="update_summary_comment",
                                      body=body, reason="keep the one summary comment current",
                                      new=status != "unchanged"))
        return {"summary": body, "proposals": proposals, "route": [*state["route"], "summarize"],
                "trace": [*state["trace"], _trace("summarize", started)]}

    def execute(state: SupervisorState) -> SupervisorState:
        """The executor decides again on fresh GitHub facts and acts (or, in dry run, logs the requests)."""
        started = time.monotonic()
        if state["ctx"].dry_run != (deps.executor.mode == "dry_run"):
            raise ValueError(f"a {'dry-run' if state['ctx'].dry_run else 'live'} event must not reach a "
                             f"{deps.executor.mode} executor: build both in the same mode")
        records = deps.executor.run(state["ctx"].pr.number, state["delivery_id"])
        return {"executions": records, "route": [*state["route"], "execute"],
                "trace": [*state["trace"], _trace("execute", started)]}

    # -- routing (plain code) ---------------------------------------------------------------------

    def route_after_record(state: SupervisorState) -> str:
        ctx = state["ctx"]
        if ctx.event.action == "closed":
            # No agents and no decisions. Only a summary Shipyard already posted is updated, so it stops asking
            # for an approval. A PR that is open again is left to its `reopened` event.
            posted = any(p["action"] == "update_summary_comment" for p in store.proposals(repo, ctx.pr.number))
            return "summarize" if posted and ctx.pr.state != "open" else END
        if state["duplicate"]:
            return "policy"
        return "triage" if state["triage_jobs"] else "decide"

    def route_after_decide(state: SupervisorState) -> str:
        return "review" if state["review_reason"] else "gate"

    def route_after_summarize(state: SupervisorState) -> str:
        # Not for a duplicate delivery: it was executed (and finished) the first time.
        return "execute" if deps.executor is not None and not state["duplicate"] else END

    def review_reason(state: SupervisorState) -> str | None:
        ctx = state["ctx"]
        if deps.review is None or state["stale"] or state["duplicate"]:
            return None
        sha = state["head_sha"]
        stored = store.review_for(repo, ctx.pr.number, sha)
        revisions = store.review_revisions(repo, ctx.pr.number, sha)
        handoffs = current_handoffs(state)
        if deps.fresh:
            return "fresh run requested"
        if revisions >= MAX_REVIEW_REVISIONS:
            return None
        if stored is not None:
            failed = any(c["status"] == "failed" for c in stored["result"]["coverage"])
            if failed:
                return "retry: the stored review hit a model failure"
            uncovered = [h for h in handoffs if not handoff_covered(h, stored)]
            if uncovered:
                return f"CI triage handed off {uncovered[0]['file']}:{uncovered[0]['line']} after the review"
            return None
        if ctx.event.kind == "pull_request":
            return f"pull_request {ctx.event.action}"
        if handoffs:
            return f"CI triage handed off {handoffs[0]['file']}:{handoffs[0]['line']}"
        return None

    # -- helpers ----------------------------------------------------------------------------------

    def current_handoffs(state: SupervisorState) -> list[dict[str, Any]]:
        stored = store.triage_for(repo, state["ctx"].pr.number, state["head_sha"])
        return [t["handoff"] for t in stored if t.get("handoff")]

    def triage_proposals(state: SupervisorState) -> list[Proposal]:
        pr, sha = state["ctx"].pr, state["head_sha"]
        out = []
        for t in store.triage_for(repo, pr.number, sha):
            for i, action in enumerate(t["proposed_actions"]):
                key = _key(repo, pr.number, sha, "triage", f"{t['run_id']}.{t['run_attempt']}.{t['job_id']}",
                           action["action"], i)
                if action.get("kind") == "lint_fix" and not store.has_proposal(key) \
                        and already_reviewed_on_github(pr.number, sha, LINT_FIX_MARKER):
                    continue  # posted before this state file existed
                status = store.add_proposal(key, repo, pr.number, sha, "ci_triage", action["action"], action,
                                            state["secrets"])
                out.append(Proposal(key=key, head_sha=sha, source="ci_triage", action=action["action"],
                                    labels=action["labels"], body=action.get("body"), run_id=action.get("run_id"),
                                    review=action.get("review"), reason=action["reason"], new=status != "unchanged"))
        return out

    def review_proposals(state: SupervisorState, notes: list[str]) -> list[Proposal]:
        pr, sha = state["ctx"].pr, state["head_sha"]
        stored = store.review_for(repo, pr.number, sha)
        if stored is None:
            return []
        result = stored["result"]
        out = []
        for action in result["proposed_actions"]:
            key = _key(repo, pr.number, sha, "review", f"r{stored['revision']}", action["action"])
            payload = dict(action)
            if action["action"] == "submit_review":
                if not store.has_proposal(key) and already_reviewed_on_github(pr.number, sha):
                    notes.append(f"this App already posted a review for {sha[:7]}: no second submit_review is proposed")
                    continue
                payload["review"] = result["payload"]
            status = store.add_proposal(key, repo, pr.number, sha, "pr_review", action["action"], payload,
                                        state["secrets"])
            out.append(Proposal(key=key, head_sha=sha, source="pr_review", action=action["action"],
                                labels=action["labels"], review=payload.get("review"), reason=action["reason"],
                                new=status != "unchanged"))
        return out

    def already_reviewed_on_github(pr_number: int, sha: str, marker: str = REVIEW_MARKER) -> bool:
        """Only this App's own review counts: a marker in someone else's review must not suppress ours."""
        bot = settings.bot_login
        if not bot:
            log.warning("GITHUB_APP_SLUG is not set: cannot tell whether this App already reviewed %s", sha[:7])
            return False
        marker = marker.format(sha=sha)
        return any((r.get("user") or {}).get("login") == bot and r.get("commit_id") == sha
                   and marker in (r.get("body") or "") for r in deps.reader.list_pull_reviews(pr_number))

    def merge_state(state: SupervisorState, sha: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Read-only: can a merge be proposed for `sha`? Returns the summary view and, if so, the payload."""
        ctx = state["ctx"]
        pr = ctx.pr
        ci = ci_status(sha, store.ci_runs(repo, sha))
        stored = store.review_for(repo, pr.number, sha)
        waiting, blocked = [], []
        if ci.state in ("none", "pending"):
            waiting.append("green CI")
        elif ci.state == "failure":
            blocked.append("CI is not green")
        if stored is None:
            waiting.append("a review")
        loaded = load_policy(ctx.policy, ctx.policy_error)
        rules = loaded.policy
        if rules is None:
            blocked.append(loaded.problem)
        elif "merge" not in rules.actions.allowed:
            blocked.append("merge is not in actions.allowed")
        if pr.state != "open":
            blocked.append(f"the PR is {pr.state}")
        view = {"proposed": not (waiting or blocked), "waiting_for": waiting, "blocked_because": blocked}
        if not view["proposed"]:
            return view, None
        injection = combined_injection(state, stored)
        payload = {"sha": sha, "method": rules.merge.method,
                   "review_revision": stored["revision"], "verdict": stored["result"]["verdict"],
                   "review_complete": stored["complete"], "injection_suspected": injection.suspected,
                   "ci": [w.model_dump() for w in ci.workflows]}
        return view, payload

    def merge_proposals(state: SupervisorState, notes: list[str]) -> list[Proposal]:
        pr, sha = state["ctx"].pr, state["head_sha"]
        _, payload = merge_state(state, sha)
        if payload is None:
            if store.withdraw_merges(repo, pr.number, sha):
                notes.append(f"merge proposal for {sha[:7]} withdrawn: its conditions no longer hold")
            return []
        key = _key(repo, pr.number, sha, "merge", f"r{payload['review_revision']}")
        status = store.add_proposal(key, repo, pr.number, sha, "supervisor", "merge", payload, state["secrets"])
        if status == "updated":
            notes.append(f"merge proposal for {sha[:7]} updated: its facts changed")
        return [Proposal(key=key, head_sha=sha, source="supervisor", action="merge", merge=payload,
                         new=status != "unchanged",
                         reason=f"review ({payload['verdict']}) and green CI exist for {sha[:7]}")]

    def combined_injection(state: SupervisorState, stored_review: dict[str, Any] | None) -> InjectionReport:
        report = state["injection"].model_copy(deep=True)
        if stored_review is not None:
            for hit in stored_review["result"]["injection"]["hits"]:
                if hit["source"] == "model":
                    report.add(InjectionHit.model_validate(hit))
        return report

    graph = StateGraph(SupervisorState)
    graph.add_node("record", record)
    graph.add_node("triage", triage)
    graph.add_node("decide", decide)
    graph.add_node("review", review)
    graph.add_node("gate", gate)
    graph.add_node("policy", policy)
    graph.add_node("summarize", summarize)
    graph.add_node("execute", execute)
    graph.add_edge(START, "record")
    graph.add_conditional_edges("record", route_after_record,
                                ["triage", "decide", "policy", "summarize", END])
    graph.add_edge("triage", "decide")
    graph.add_conditional_edges("decide", route_after_decide, ["review", "gate"])
    graph.add_edge("review", "gate")
    graph.add_edge("gate", "policy")
    graph.add_edge("policy", "summarize")
    graph.add_conditional_edges("summarize", route_after_summarize, ["execute", END])
    graph.add_edge("execute", END)
    return graph.compile()


class Supervisor:
    """Callable for `handle_event(..., supervisor=...)`: one graph run per event."""

    def __init__(self, deps: SupervisorDeps):
        self.deps = deps
        self.graph = build_supervisor(deps)

    def __call__(self, ctx: EventContext) -> SupervisorResult:
        state = self.graph.invoke({"ctx": ctx, "delivery_id": ctx.event.delivery_id})
        result = SupervisorResult(
            delivery_id=ctx.event.delivery_id, duplicate=state["duplicate"], route=state["route"],
            head_sha=state["head_sha"], stale=state["stale"], invalidated=state["invalidated"],
            ci=ci_status(state["head_sha"], self.deps.store.ci_runs(self.deps.settings.target_repo, state["head_sha"])),
            triage=state["triage"], review=state["review"], review_reason=state.get("review_reason"),
            current_review=self.deps.store.review_for(self.deps.settings.target_repo, ctx.pr.number, state["head_sha"]),
            handoffs=[h for t in self.deps.store.triage_for(self.deps.settings.target_repo, ctx.pr.number,
                                                              state["head_sha"]) if (h := t.get("handoff"))],
            injection=state["injection"], proposals=state["proposals"],
            policy_decisions=state.get("policy_decisions", []), merge_decision=state.get("merge_decision"),
            executions=state.get("executions", []), summary=state["summary"],
            trace=state["trace"], notes=state["notes"])
        if not result.duplicate:
            self.deps.store.finish_event(ctx.event.delivery_id, {
                "route": result.route, "head_sha": result.head_sha, "stale": result.stale,
                "proposals": [p.key for p in result.proposals], "notes": result.notes,
                "executions": [{"action": e.action, "rule_id": e.rule_id, "status": e.status}
                               for e in result.executions]})
        return result
