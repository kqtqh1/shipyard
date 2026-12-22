"""Shipyard command line.

    shipyard run --pr 12 --dry-run          gather context for one PR through handle_event()
    shipyard run --pr 12 --dry-run --json   ... and print the full context as JSON

Shipyard currently runs in dry-run only: there is no flag that enables GitHub writes.
"""

from __future__ import annotations

import argparse
import logging
import sys

import httpx
from dotenv import load_dotenv
from pydantic import ValidationError

from shipyard.config import ConfigError, Settings, load_settings, setup_logging
from shipyard.github import GitHubAppAuth, GitHubError, GitHubReader
from shipyard.handler import HandleResult, handle_event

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


def cmd_run(args: argparse.Namespace, settings: Settings, reader: GitHubReader) -> HandleResult:
    pull = reader.get_pull(args.pr)
    delivery_id = f"cli-pr{args.pr}-{pull['head']['sha'][:12]}"
    return handle_event(
        "pull_request",
        synthetic_pr_event(pull, args.pr),
        delivery_id,
        settings=settings,
        reader=reader,
        dry_run=True,
    )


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
    lines.append("  no GitHub writes were made (dry-run)")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shipyard", description="Shipyard DevOps agent (read-only)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="process one pull request through handle_event()")
    run.add_argument("--pr", type=int, required=True, help="pull request number in the target repo")
    run.add_argument(
        "--dry-run", action="store_true", default=True, help="log instead of writing (currently the only mode)"
    )
    run.add_argument("--json", action="store_true", help="print the full gathered context as JSON")
    return parser


def main(argv: list[str] | None = None, *, reader: GitHubReader | None = None) -> int:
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
        result = cmd_run(args, settings, reader)
    except (GitHubError, ValidationError, httpx.HTTPError) as exc:
        log.error("%s: %s", type(exc).__name__, exc)
        return 1
    print(result.model_dump_json(indent=2) if args.json else format_summary(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
