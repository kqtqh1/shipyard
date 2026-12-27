"""Shipyard command line.

    shipyard run --pr 12 --dry-run              one pull_request event through handle_event() and the supervisor
    shipyard run --pr 12 --dry-run --json       ... and print everything as JSON (secrets masked)
    shipyard run --pr 12 --dry-run --fresh      ... re-running triage and review instead of using stored results
    shipyard run --pr 12 --dry-run --no-triage  ... without the CI triage agent
    shipyard run --pr 12 --dry-run --no-review  ... without the PR review agent
    shipyard approvals [--pr 12]                merges waiting for a human (and decided ones)
    shipyard approve 3 --by NAME --dry-run      approve queued merge #3: re-checks SHA, CI and policy first
    shipyard reject 3 --by NAME --reason TEXT   reject queued merge #3

Shared state lives in SQLite at $SHIPYARD_DB_PATH (default data/shipyard.db), or --db PATH.

Shipyard currently runs in dry-run only: the executor logs each GitHub write request instead of
sending it, and there is no flag that enables writes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime

import httpx
from dotenv import load_dotenv
from pydantic import ValidationError

from shipyard.actions import Executor, build_executor
from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.config import ConfigError, Settings, load_settings, setup_logging
from shipyard.github import GitHubAppAuth, GitHubError, GitHubReader
from shipyard.graph.store import StateSchemaError, Store
from shipyard.graph.supervisor import Supervisor, SupervisorDeps, SupervisorResult
from shipyard.handler import HandleResult, handle_event
from shipyard.llm import Completion, litellm_completion, load_models_config
from shipyard.redact import mask_secrets, mask_strings
from shipyard.security.secrets import secret_values_in

log = logging.getLogger("shipyard.cli")
DEFAULT_DB = "data/shipyard.db"


def build_reader(settings: Settings, http: httpx.Client | None = None) -> GitHubReader:
    http = http or httpx.Client(base_url=settings.api_url, timeout=30)
    return GitHubReader(settings, GitHubAppAuth(settings, http=http), http=http)


def synthetic_pr_event(pull: dict, number: int) -> dict:
    """A pull_request payload for `run --pr`, so the CLI takes exactly the webhook's path."""
    return {
        "action": "opened",
        "number": number,
        "pull_request": pull,
        "repository": pull["base"]["repo"],
        "sender": pull["user"],
    }


def build_triage(reader: GitHubReader, completion: Completion = litellm_completion) -> CITriageAgent:
    config = load_models_config()
    model = config.model_for("ci_triage")
    return CITriageAgent(TriageDeps(completion=completion, model=model, limits=config.ci_triage, reader=reader,
                                    model_params=config.params_for(model)))


def build_review(reader: GitHubReader, completion: Completion = litellm_completion) -> PRReviewAgent:
    config = load_models_config()
    model = config.model_for("pr_review")
    return PRReviewAgent(ReviewDeps(completion=completion, model=model, limits=config.pr_review, reader=reader,
                                    model_params=config.params_for(model)))


def build_supervisor(
    settings: Settings,
    reader: GitHubReader,
    store: Store,
    triage: CITriageAgent | None = None,
    review: PRReviewAgent | None = None,
    fresh: bool = False,
    executor: Executor | None = None,
) -> Supervisor:
    return Supervisor(SupervisorDeps(
        store=store, reader=reader, settings=settings, triage=triage, review=review, fresh=fresh,
        triage_max_jobs=triage.deps.limits.max_jobs_per_run if triage else 0, executor=executor))


def cmd_run(
    args: argparse.Namespace, settings: Settings, reader: GitHubReader, supervisor: Supervisor | None = None
) -> HandleResult:
    """Without a supervisor this only gathers context (used by the live GitHub test)."""
    pull = reader.get_pull(args.pr)
    # Each CLI run is a new delivery; stored triage and review results still prevent repeated model calls.
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    delivery_id = f"cli-pr{args.pr}-{pull['head']['sha'][:12]}-{stamp}"
    return handle_event(
        "pull_request",
        synthetic_pr_event(pull, args.pr),
        delivery_id,
        settings=settings,
        reader=reader,
        dry_run=True,
        supervisor=supervisor,
    )


def output_secrets(result: HandleResult) -> set[str]:
    """Secret values in the PR (patches, diff, description, commits), so printed output can mask them."""
    if result.context is None:
        return set()
    pr = result.context.pr
    return secret_values_in([pr.diff, pr.body, *(f.patch for f in pr.files), *(c.message for c in pr.commits)])


def format_summary(result: HandleResult) -> str:
    if result.status == "ignored":
        return f"ignored ({result.delivery_id}): {result.reason}"
    ctx = result.context
    pr = ctx.pr
    lines = [
        f"[dry-run] PR #{pr.number} {pr.title!r} by {pr.author} ({pr.state})",
        f"  head {pr.head_ref} @ {pr.head_sha[:12]} -> base {pr.base_ref}"
        + ("  [STALE: PR moved past this event]" if ctx.stale else ""),
        f"  {len(pr.files)} files, +{pr.additions}/-{pr.deletions}, {len(pr.commits)} commits, "
        f"diff {'available' if pr.diff is not None else 'too large (per-file patches only)'}",
    ]
    lines += [f"    {f.status:<9} {f.filename} (+{f.additions}/-{f.deletions})" for f in pr.files]
    lines.append(f"  CI runs on head SHA: {len(ctx.ci_runs)}")
    for run in ctx.ci_runs:
        lines.append(f"    run {run.id} {run.name!r} attempt {run.run_attempt}: {run.status}/{run.conclusion}")
        for job in run.failed_jobs:
            log_info = f"{len(job.log.splitlines())} log lines" if job.log is not None else "log unavailable"
            lines.append(f"      failed job {job.name!r}, first failed step {job.failed_step!r} ({log_info})")
    lines.append(f"  policy.yaml on default branch: {'loaded' if ctx.policy else 'MISSING'}")
    lines.append(f"  labels.yml on default branch: {f'{len(ctx.labels)} labels' if ctx.labels else 'MISSING'}")
    if ctx.outcome is not None:
        lines += format_outcome(ctx.outcome)
    lines.append("  no GitHub writes were made (dry-run): requests above were logged, not sent")
    return "\n".join(lines)


def format_triage(t) -> list[str]:
    lines = [f"  triage of job {t.failing_job!r}: {t.category} ({t.confidence:.2f}"
             f"{'' if t.acted else ', not acted on'}) via {t.model}, {t.tool_calls_used} tool calls, "
             f"{sum(c.total_tokens or 0 for c in t.trace)} tokens",
             f"    root cause: {t.root_cause}"]
    if t.suspected_file:
        lines.append(f"    suspected: {t.suspected_file}:{t.suspected_line or '?'}"
                     f"{' (changed by this PR)' if t.suspected_file_in_pr else ''}")
    if t.failing_test:
        lines.append(f"    failing test: {t.failing_test}")
    if t.conflicting_pins:
        lines.append(f"    conflicting pins: {', '.join(t.conflicting_pins)}")
    if t.lint_rules:
        lines.append(f"    lint rules: {', '.join(t.lint_rules)}{f' (fix: {t.fix_command})' if t.fix_command else ''}")
    if t.suggested_fix:
        lines.append(f"    suggested fix: {t.suggested_fix}")
    if t.handoff:
        lines.append(f"    handoff to PR review: {t.handoff.file}:{t.handoff.line or '?'}")
    lines += [f"    note: {note}" for note in t.notes]
    return lines


def format_review(r) -> list[str]:
    lines = [f"  review of {r.head_sha[:12]}: {r.verdict} via {r.model}, {r.tool_calls_used} tool calls, "
             f"{sum(c.total_tokens or 0 for c in r.trace)} tokens{'' if r.complete else ', INCOMPLETE'}"]
    lines += [f"    verdict: {reason}" for reason in r.verdict_reasons]
    for f in r.findings:
        where = f"{f.file}:{f.line}" if f.line else f"{f.file} (file-level)"
        lines.append(f"    [{f.severity}/{f.category}] {where} {f.title}"
                     f"{' (inline)' if f.inline else ' (in body)'}{' [secret scanner]' if f.source != 'model' else ''}")
    if r.injection.suspected:
        lines.append(f"    prompt injection suspected in: {', '.join(sorted({h.source for h in r.injection.hits}))}")
    for c in r.coverage:
        if c.status != "reviewed":
            lines.append(f"    not reviewed: {c.path} ({c.status}{f': {c.detail}' if c.detail else ''})")
    lines += [f"    note: {note}" for note in r.notes]
    return lines


def format_outcome(o: SupervisorResult) -> list[str]:
    lines = [f"  supervisor: {' -> '.join(o.route)}{' (duplicate delivery)' if o.duplicate else ''}"
             f"{' [STALE]' if o.stale else ''}",
             f"  CI on {o.head_sha[:12]}: {o.ci.state}"
             + "".join(f"\n    {w.workflow}: run {w.run_id} attempt {w.attempt} {w.status}/{w.conclusion}"
                       for w in o.ci.workflows)]
    for t in o.triage:
        lines += format_triage(t)
    if o.review is not None:
        lines.append(f"  review ran because: {o.review_reason}")
        lines += format_review(o.review)
    elif o.current_review is not None:
        r = o.current_review
        lines.append(f"  review of {o.head_sha[:12]}: {r['result']['verdict']} (stored revision {r['revision']}, "
                     "not re-run; use --fresh to re-run)")
    for p in o.proposals:
        if p.action == "submit_review" and p.review:
            detail = f"{p.review['event']} on {p.review['commit_id'][:12]} with {len(p.review['comments'])} inline comment(s)"
        elif p.action == "merge" and p.merge:
            detail = (f"{p.merge['sha'][:12]} (review {p.merge['verdict']}, injection "
                      f"{'suspected' if p.merge['injection_suspected'] else 'none'})")
        elif p.action == "update_summary_comment":
            detail = "summary comment below"
        else:
            detail = ", ".join(p.labels) or (f"run {p.run_id}" if p.run_id else "comment")
        lines.append(f"  proposed {p.action} [{p.source}]: {detail}{'' if p.new else ' (already proposed)'}")
    if o.merge_decision is not None:
        d = o.merge_decision
        lines.append(f"  policy, merge of {o.head_sha[:12]}: {d['outcome']} ({d['rule_id']}): {'; '.join(d['reasons'])}"
                     + (f" [labels: {', '.join(d['labels'])}]" if d["labels"] else ""))
    for d in o.policy_decisions:
        if d["action"] != "merge":
            lines.append(f"  policy, {d['action']}: {d['outcome']} ({d['rule_id']})"
                         + (f": {'; '.join(d['reasons'])}" if d["outcome"] != "ALLOW" else ""))
    for e in o.executions:
        lines.append(format_execution(e))
    lines += [f"  note: {note}" for note in o.notes]
    tokens = sum(step.total_tokens for step in o.trace)
    calls = sum(step.llm_calls for step in o.trace)
    lines.append(f"  trace: {calls} model call(s), {tokens} tokens, "
                 + ", ".join(f"{step.node} {step.latency_ms} ms" for step in o.trace))
    lines += ["  summary comment:", *[f"    | {line}" for line in o.summary.splitlines()]]
    return lines


def format_execution(e) -> str:
    req = e.request
    sent = f"{req['method']} {req['path']}" if req else ""
    if e.status == "dry_run":
        what = f"would {sent}"
    elif e.status == "executed":
        what = f"sent {sent}"
    else:
        what = e.detail
    extra = f" ({e.detail})" if e.status in ("dry_run", "executed") and e.detail != e.rule_id else ""
    return f"  executor: {e.action} {e.outcome}/{e.rule_id} -> {e.status}: {what}{extra}"


def format_approval(a: dict) -> str:
    line = (f"  #{a['id']} PR #{a['pr']} {a['action']} of {a['head_sha'][:12]} [{a['mode']}] {a['state']}"
            f" ({a['rule_id']}: {'; '.join(a['reasons'])})")
    if a["decided_by"]:
        line += f"\n      decided by {a['decided_by']} at {a['decided_at']}"
    if a["decision_reason"]:
        line += f"\n      reason: {a['decision_reason']}"
    return line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shipyard", description="Shipyard DevOps agent (dry-run only)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="process one pull request through handle_event()")
    run.add_argument("--pr", type=int, required=True, help="pull request number in the target repo")
    run.add_argument(
        "--dry-run", action="store_true", default=True, help="log instead of writing (currently the only mode)"
    )
    run.add_argument("--json", action="store_true", help="print the full gathered context as JSON")
    run.add_argument("--no-triage", action="store_true", help="skip the CI triage agent")
    run.add_argument("--no-review", action="store_true", help="skip the PR review agent")
    run.add_argument("--fresh", action="store_true", help="re-run triage and review instead of using stored results")
    run.add_argument("--db", help=f"SQLite state file (default: $SHIPYARD_DB_PATH or {DEFAULT_DB})")

    approvals = sub.add_parser("approvals", help="list merges queued for human approval")
    approvals.add_argument("--pr", type=int, help="only this pull request")
    approvals.add_argument("--all", action="store_true", help="include decided and stale approvals")
    approvals.add_argument("--db", help=f"SQLite state file (default: $SHIPYARD_DB_PATH or {DEFAULT_DB})")
    approve = sub.add_parser("approve", help="approve a queued merge (re-checks the SHA, CI and policy first)")
    approve.add_argument("id", type=int)
    approve.add_argument("--by", required=True, help="who approves (recorded)")
    approve.add_argument("--dry-run", action="store_true", default=True, help="log the merge request (the only mode)")
    approve.add_argument("--db", help=f"SQLite state file (default: $SHIPYARD_DB_PATH or {DEFAULT_DB})")
    reject = sub.add_parser("reject", help="reject a queued merge")
    reject.add_argument("id", type=int)
    reject.add_argument("--by", required=True, help="who rejects (recorded)")
    reject.add_argument("--reason", required=True)
    reject.add_argument("--db", help=f"SQLite state file (default: $SHIPYARD_DB_PATH or {DEFAULT_DB})")
    return parser


def cmd_approvals(args: argparse.Namespace, settings: Settings, store: Store) -> int:
    rows = store.approvals(settings.target_repo, args.pr, None if args.all else "pending")
    print(f"{len(rows)} {'approval(s)' if args.all else 'merge(s) waiting for a human'}")
    for a in rows:
        print(format_approval(a))
    return 0


def cmd_approve(args: argparse.Namespace, executor: Executor) -> int:
    if args.command == "reject":
        outcome = executor.reject(args.id, args.by, args.reason)
    else:
        outcome = executor.approve(args.id, args.by)
    print(f"approval #{outcome.approval_id}: {outcome.status}"
          + (f" ({outcome.rule_id})" if outcome.rule_id else "") + f": {outcome.reason}")
    if outcome.record is not None:
        print(format_execution(outcome.record))
    return 0 if outcome.status in ("merged", "dry_run") or args.command == "reject" else 1


def main(
    argv: list[str] | None = None, *, reader: GitHubReader | None = None, completion: Completion | None = None
) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv(".env", override=False)  # cwd only; never walk up into parent folders
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    reader = reader or build_reader(settings)
    db = args.db or os.environ.get("SHIPYARD_DB_PATH") or DEFAULT_DB
    if args.command != "run":
        try:
            store = Store(db)
        except StateSchemaError as exc:
            print(f"state error: {exc}", file=sys.stderr)
            return 2
        try:
            if args.command == "approvals":
                return cmd_approvals(args, settings, store)
            return cmd_approve(args, build_executor(settings, store, reader, dry_run=True))
        except (GitHubError, ValidationError, httpx.HTTPError) as exc:
            log.error("%s: %s", type(exc).__name__, exc)
            return 1
        finally:
            store.close()
    try:
        triage = None if args.no_triage else build_triage(reader, completion or litellm_completion)
        review = None if args.no_review else build_review(reader, completion or litellm_completion)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        store = Store(db)
    except StateSchemaError as exc:
        print(f"state error: {exc}", file=sys.stderr)
        return 2
    executor = build_executor(settings, store, reader, dry_run=True)
    supervisor = build_supervisor(settings, reader, store, triage, review, fresh=args.fresh, executor=executor)
    try:
        result = cmd_run(args, settings, reader, supervisor)
    except (GitHubError, ValidationError, httpx.HTTPError) as exc:
        log.error("%s: %s", type(exc).__name__, exc)
        return 1
    finally:
        store.close()
    secrets = output_secrets(result)
    if args.json:
        print(json.dumps(mask_strings(result.model_dump(mode="json"), secrets), indent=2, ensure_ascii=False))
    else:
        print(mask_secrets(format_summary(result), secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
