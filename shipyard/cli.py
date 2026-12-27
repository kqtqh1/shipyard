"""Shipyard command line.

    shipyard run --pr 12 --dry-run              gather context, triage failed CI jobs, review the PR head
    shipyard run --pr 12 --dry-run --json       ... and print everything as JSON (secrets masked)
    shipyard run --pr 12 --dry-run --no-triage  ... without the CI triage agent
    shipyard run --pr 12 --dry-run --no-review  ... without the PR review agent

Shipyard currently runs in dry-run only: there is no flag that enables GitHub writes.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import httpx
from dotenv import load_dotenv
from pydantic import ValidationError

from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.config import ConfigError, Settings, load_settings, setup_logging
from shipyard.github import GitHubAppAuth, GitHubError, GitHubReader
from shipyard.handler import HandleResult, handle_event
from shipyard.llm import Completion, litellm_completion, load_models_config
from shipyard.redact import mask_secrets, mask_strings
from shipyard.security.secrets import secret_values_in

log = logging.getLogger("shipyard.cli")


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


def cmd_run(
    args: argparse.Namespace,
    settings: Settings,
    reader: GitHubReader,
    triage: CITriageAgent | None = None,
    review: PRReviewAgent | None = None,
) -> HandleResult:
    pull = reader.get_pull(args.pr)
    delivery_id = f"cli-pr{args.pr}-{pull['head']['sha'][:12]}"
    return handle_event(
        "pull_request",
        synthetic_pr_event(pull, args.pr),
        delivery_id,
        settings=settings,
        reader=reader,
        dry_run=True,
        triage=triage,
        triage_max_jobs=triage.deps.limits.max_jobs_per_run if triage else 0,
        review=review,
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
    for t in ctx.triage:
        lines.append(f"  triage of job {t.failing_job!r}: {t.category} ({t.confidence:.2f}"
                     f"{'' if t.acted else ', not acted on'}) via {t.model}, {t.tool_calls_used} tool calls, "
                     f"{sum(c.total_tokens or 0 for c in t.trace)} tokens")
        lines.append(f"    root cause: {t.root_cause}")
        if t.suspected_file:
            lines.append(f"    suspected: {t.suspected_file}:{t.suspected_line or '?'}"
                         f"{' (changed by this PR)' if t.suspected_file_in_pr else ''}")
        if t.failing_test:
            lines.append(f"    failing test: {t.failing_test}")
        if t.conflicting_pins:
            lines.append(f"    conflicting pins: {', '.join(t.conflicting_pins)}")
        if t.lint_rules:
            lines.append(f"    lint rules: {', '.join(t.lint_rules)}"
                         f"{f' (fix: {t.fix_command})' if t.fix_command else ''}")
        if t.suggested_fix:
            lines.append(f"    suggested fix: {t.suggested_fix}")
        for action in t.proposed_actions:
            detail = ", ".join(action.labels) or (f"run {action.run_id}" if action.run_id else "comment")
            lines.append(f"    proposed {action.action}: {detail}")
        if t.handoff:
            lines.append(f"    handoff to PR review: {t.handoff.file}:{t.handoff.line or '?'}")
        lines += [f"    note: {note}" for note in t.notes]
    lines += format_review(ctx)
    lines.append("  no GitHub writes were made (dry-run): actions above are proposals only")
    return "\n".join(lines)


def format_review(ctx) -> list[str]:
    if ctx.review_skipped:
        return [f"  review skipped: {ctx.review_skipped}"]
    r = ctx.review
    if r is None:
        return []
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
    for action in r.proposed_actions:
        if action.action == "submit_review" and r.payload:
            lines.append(f"    proposed submit_review: {r.payload.event} on {r.payload.commit_id[:12]} "
                         f"with {len(r.payload.comments)} inline comment(s)")
        else:
            lines.append(f"    proposed {action.action}: {', '.join(action.labels)}")
    lines += [f"    note: {note}" for note in r.notes]
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shipyard", description="Shipyard DevOps agent (read-only)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="process one pull request through handle_event()")
    run.add_argument("--pr", type=int, required=True, help="pull request number in the target repo")
    run.add_argument(
        "--dry-run", action="store_true", default=True, help="log instead of writing (currently the only mode)"
    )
    run.add_argument("--json", action="store_true", help="print the full gathered context as JSON")
    run.add_argument("--no-triage", action="store_true", help="skip the CI triage agent")
    run.add_argument("--no-review", action="store_true", help="skip the PR review agent")
    return parser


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
    try:
        triage = None if args.no_triage else build_triage(reader, completion or litellm_completion)
        review = None if args.no_review else build_review(reader, completion or litellm_completion)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        result = cmd_run(args, settings, reader, triage, review)
    except (GitHubError, ValidationError, httpx.HTTPError) as exc:
        log.error("%s: %s", type(exc).__name__, exc)
        return 1
    secrets = output_secrets(result)
    if args.json:
        print(json.dumps(mask_strings(result.model_dump(mode="json"), secrets), indent=2, ensure_ascii=False))
    else:
        print(mask_secrets(format_summary(result), secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
