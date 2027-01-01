"""Shipyard command line.

    shipyard run --pr 12 --dry-run              one pull_request event through handle_event() and the supervisor
    shipyard run --pr 12 --dry-run --json       ... and print everything as JSON (secrets masked)
    shipyard run --pr 12 --dry-run --fresh      ... re-running triage and review instead of using stored results
    shipyard run --pr 12 --live                 ... and send the allowed GitHub writes
    shipyard replay events/recorded/<delivery_id>.json --dry-run    a recorded webhook delivery, same path
    shipyard replay-dir events/recorded/ --dry-run                  every recording, oldest first
    shipyard serve [--live]                     the webhook server (POST /webhooks/github) and dashboard API (/api)
    shipyard hash-password NAME                 a dashboard user's SHIPYARD_DASHBOARD_USERS entry (prompts)
    shipyard approvals [--pr 12] [--live]       merges waiting for a human (and decided ones)
    shipyard approve 3 --by NAME [--live]       approve queued merge #3: re-checks SHA, CI and policy first
    shipyard reject 3 --by NAME --reason TEXT   reject queued merge #3
    shipyard check-app                          GitHub App permissions, events and webhook config
    shipyard check-fixtures [DIR ...]           recordings safe to publish? (default events/recorded)

Dry run is the default everywhere: the executor logs each GitHub write request instead of sending
it. `--live` sends them; replay is dry-run only. Each mode keeps its own SQLite state
(data/shipyard.db, data/shipyard-live.db; or --db PATH), see shipyard/runtime.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from typing import Callable

import httpx
from dotenv import load_dotenv
from pydantic import ValidationError

from shipyard import tracing
from shipyard.actions import Executor, build_executor
from shipyard.config import ConfigError, SecretMaskingFilter, Settings, load_settings, setup_logging
from shipyard.events.recorder import EventRecorder, Recording, load_recording, recordings_in, scan_recordings
from shipyard.github import GitHubAppAuth, GitHubError, GitHubReader
from shipyard.github.app_check import AppCheck, check_app
from shipyard.graph.store import StateSchemaError, Store
from shipyard.graph.supervisor import Supervisor, SupervisorResult
from shipyard.handler import HandleResult, handle_event
from shipyard.llm import Completion, litellm_completion
from shipyard.redact import mask_secrets
from shipyard.runtime import (  # noqa: F401 - build_reader, output_secrets: part of the CLI's API
    OUTPUTS_DIR,
    RAW_DIR,
    RECORDED_DIR,
    Mode,
    build_reader,
    build_review,
    build_supervisor,
    build_triage,
    db_path,
    masked_result,
    output_secrets,
    require_live,
    state_lock,
    write_output,
)

log = logging.getLogger("shipyard.cli")
RUN_ERRORS = (GitHubError, ValidationError, httpx.HTTPError)


def synthetic_pr_event(pull: dict, number: int) -> dict:
    """A pull_request payload for `run --pr`, so the CLI takes exactly the webhook's path."""
    return {
        "action": "opened",
        "number": number,
        "pull_request": pull,
        "repository": pull["base"]["repo"],
        "sender": pull["user"],
    }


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
        dry_run=not getattr(args, "live", False),
        supervisor=supervisor,
    )


def format_summary(result: HandleResult) -> str:
    if result.status == "ignored":
        return f"ignored ({result.delivery_id}): {result.reason}"
    ctx = result.context
    pr = ctx.pr
    lines = [
        f"[{'dry-run' if ctx.dry_run else 'LIVE'}] PR #{pr.number} {pr.title!r} by {pr.author} ({pr.state})",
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
    if ctx.dry_run:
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


def format_replay_line(name: str, result: HandleResult) -> str:
    if result.status == "ignored":
        return f"{name}: ignored ({result.reason})"
    ctx = result.context
    line = f"{name}: PR #{ctx.pr.number} @ {ctx.event.head_sha[:7]} {ctx.event.kind}/{ctx.event.action}"
    if ctx.stale:
        line += " [stale]"
    o = ctx.outcome
    if o is not None:
        d = o.merge_decision
        line += f" -> {' > '.join(o.route)}"
        if d is not None:
            line += f"; merge {d['outcome']} ({d['rule_id']})"
        line += "; " + (", ".join(f"{e.action}:{e.status}" for e in o.executions) or "no actions")
    return line


def format_app_check(check: AppCheck) -> str:
    lines = [*(f"  {i}" for i in check.info), *(f"  PROBLEM: {p}" for p in check.problems),
             *(f"  warning: {w}" for w in check.warnings)]
    lines.append("  OK: Shipyard can run with these settings" if check.ok else
                 "  NOT OK: fix the problems above in the App settings (and accept them on the installation)")
    return "\n".join(lines)


def _add_agent_flags(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--json", action="store_true", help="print the full result as JSON (secrets masked)")
    cmd.add_argument("--no-triage", action="store_true", help="skip the CI triage agent")
    cmd.add_argument("--no-review", action="store_true", help="skip the PR review agent")
    cmd.add_argument("--fresh", action="store_true", help="re-run triage and review instead of using stored results")


def _add_mode(cmd: argparse.ArgumentParser, *, live: bool = True) -> None:
    group = cmd.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", default=True,
                       help="log each GitHub write instead of sending it (the default)")
    if live:
        group.add_argument("--live", action="store_true", help="send the GitHub writes the policy allows")
    cmd.add_argument("--db", help="SQLite state file (default: data/shipyard.db, or data/shipyard-live.db with --live)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shipyard", description="Shipyard DevOps agent")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="process one pull request through handle_event()")
    run.add_argument("--pr", type=int, required=True, help="pull request number in the target repo")
    _add_mode(run)
    _add_agent_flags(run)

    replay = sub.add_parser("replay", help="process a recorded webhook delivery (dry run)")
    replay.add_argument("file", type=Path)
    _add_mode(replay, live=False)
    _add_agent_flags(replay)
    replay.add_argument("--out", help="also write the masked structured result to this folder")
    replay_dir = sub.add_parser("replay-dir", help="process every recording in a folder, oldest first (dry run)")
    replay_dir.add_argument("directory", type=Path)
    _add_mode(replay_dir, live=False)
    _add_agent_flags(replay_dir)
    replay_dir.add_argument("--out", help="also write each masked structured result to this folder")

    serve = sub.add_parser("serve", help="run the webhook server")
    _add_mode(serve)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--no-triage", action="store_true", help="skip the CI triage agent")
    serve.add_argument("--no-review", action="store_true", help="skip the PR review agent")

    approvals = sub.add_parser("approvals", help="list merges queued for human approval")
    approvals.add_argument("--pr", type=int, help="only this pull request")
    approvals.add_argument("--all", action="store_true", help="include decided and stale approvals")
    _add_mode(approvals)
    approve = sub.add_parser("approve", help="approve a queued merge (re-checks the SHA, CI and policy first)")
    approve.add_argument("id", type=int)
    approve.add_argument("--by", required=True, help="who approves (recorded)")
    _add_mode(approve)
    reject = sub.add_parser("reject", help="reject a queued merge")
    reject.add_argument("id", type=int)
    reject.add_argument("--by", required=True, help="who rejects (recorded)")
    reject.add_argument("--reason", required=True)
    _add_mode(reject)

    sub.add_parser("check-app", help="check the GitHub App's permissions, events and webhook settings")
    fixtures = sub.add_parser("check-fixtures", help="check recordings for secrets before publishing them")
    fixtures.add_argument("directories", nargs="*", type=Path, default=[Path(RECORDED_DIR)])
    hashing = sub.add_parser("hash-password", help="print a dashboard user's SHIPYARD_DASHBOARD_USERS entry")
    hashing.add_argument("name")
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
    return 0 if outcome.status in ("merged", "dry_run", "rejected") else 1


def cmd_check_fixtures(args: argparse.Namespace) -> int:
    bad = 0
    for directory in args.directories:
        if not directory.is_dir():
            print(f"{directory}: not a folder")
            bad += 1
            continue
        report = scan_recordings(directory, SecretMaskingFilter.known())
        files = len(list(directory.glob("*.json")))
        print(f"{directory}: {files} recording(s), {len(report)} with problems")
        for name, problems in report.items():
            print(f"  {name}: {', '.join(problems)}")
        bad += len(report)
    return 1 if bad else 0


def _print_result(result: HandleResult, as_json: bool) -> None:
    if as_json:
        print(json.dumps(masked_result(result), indent=2, ensure_ascii=False))
    else:
        print(mask_secrets(format_summary(result), output_secrets(result)))


def _replay_one(path: Path, recording: Recording, settings: Settings, reader: GitHubReader,
                supervisor: Supervisor) -> HandleResult:
    # A new delivery ID per replay: the original one was already processed, so the supervisor would
    # treat it as a duplicate and do nothing.
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    delivery_id = f"replay-{recording.delivery_id or path.stem}-{stamp}"
    return handle_event(recording.event, recording.payload, delivery_id, settings=settings, reader=reader,
                        dry_run=True, supervisor=supervisor)


def cmd_hash_password(args: argparse.Namespace, prompt: Callable[[str], str] | None = None) -> int:
    """Prompt for a password and print the SHIPYARD_DASHBOARD_USERS entry. The password is not echoed
    or stored; only its scrypt hash is printed, for the user to put in .env themselves."""
    import getpass

    from shipyard.api.auth import hash_password, valid_name

    if not valid_name(args.name):
        print("the name may use letters, digits and . _ - @ (at most 64)", file=sys.stderr)
        return 2
    ask = prompt or getpass.getpass
    password = ask(f"Password for {args.name}: ")
    if len(password) < 12:
        print("use at least 12 characters", file=sys.stderr)
        return 2
    if ask("Again: ") != password:
        print("the passwords differ", file=sys.stderr)
        return 2
    print(f"SHIPYARD_DASHBOARD_USERS={args.name}:{hash_password(password)}")
    print("Add it to .env (separate several users with commas), then restart `shipyard serve`.", file=sys.stderr)
    return 0


def cmd_serve(args: argparse.Namespace, settings: Settings, reader: GitHubReader, mode: Mode, db: str,
              agents: tuple, http: httpx.Client | None = None) -> int:
    import uvicorn

    from shipyard.api.app import create_app
    from shipyard.api.auth import Auth
    from shipyard.api.dashboard import DashboardConfig
    from shipyard.api.worker import Worker, WorkerConfig

    if settings.webhook_secret is None:
        print("configuration error: GITHUB_WEBHOOK_SECRET is not set", file=sys.stderr)
        return 2
    try:
        check = check_app(GitHubAppAuth(settings), settings.target_repo)
    except (GitHubError, httpx.HTTPError) as exc:
        check = AppCheck(problems=[f"the App settings could not be read: {exc}"])
    print("GitHub App check:\n" + format_app_check(check))
    if mode == "live" and not check.ok:
        print("refusing to start in live mode until the App check passes", file=sys.stderr)
        return 2
    recorder = EventRecorder(RECORDED_DIR, RAW_DIR, SecretMaskingFilter.known())
    worker = Worker(WorkerConfig(settings=settings, mode=mode, db=db, recorder=recorder, outputs_dir=OUTPUTS_DIR,
                                 make_reader=lambda: reader, make_agents=lambda _reader: agents, http=http))
    auth = Auth.from_env(os.environ)
    dashboard_reader = build_reader(settings)  # its own client: dashboard requests run beside the worker
    app = create_app(settings, worker=worker, db=db, recorder=recorder, mode=mode,
                     dashboard=DashboardConfig(auth=auth, make_reader=lambda: dashboard_reader, http=http))
    print(f"Shipyard webhook server, {mode} mode: POST http://{args.host}:{args.port}/webhooks/github")
    print(f"Dashboard API: http://{args.host}:{args.port}/api ({len(auth.users)} user(s) configured)"
          + ("" if auth.users else "; add one with `shipyard hash-password NAME`"))
    # proxy_headers off: the dashboard proxy passes on whatever X-Forwarded-For the browser sent, so it
    # must not decide who the client is.
    uvicorn.run(app, host=args.host, port=args.port, log_config=None, workers=1, proxy_headers=False)
    return 0


def main(
    argv: list[str] | None = None, *, reader: GitHubReader | None = None, completion: Completion | None = None
) -> int:
    try:
        return _main(argv, reader, completion)
    finally:
        tracing.flush()  # after the state lock is released; waits a few seconds at most


def _main(argv: list[str] | None, reader: GitHubReader | None, completion: Completion | None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "check-fixtures":  # needs no GitHub App configuration
        return cmd_check_fixtures(args)
    if args.command == "hash-password":
        return cmd_hash_password(args)
    load_dotenv(".env", override=False)  # cwd only; never walk up into parent folders
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    tracing.configure()
    mode: Mode = "live" if getattr(args, "live", False) else "dry_run"
    try:
        if mode == "live":
            require_live(settings)
        db = db_path(mode, getattr(args, "db", None))
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    if args.command == "check-app":
        try:
            check = check_app(GitHubAppAuth(settings), settings.target_repo)
        except RUN_ERRORS as exc:
            log.error("%s: %s", type(exc).__name__, exc)
            return 1
        print(format_app_check(check))
        return 0 if check.ok else 1
    reader = reader or build_reader(settings)
    if args.command in ("approvals", "approve", "reject"):
        try:
            store = Store(db)
        except StateSchemaError as exc:
            print(f"state error: {exc}", file=sys.stderr)
            return 2
        try:
            if args.command == "approvals":
                return cmd_approvals(args, settings, store)
            with state_lock(db):
                return cmd_approve(args, build_executor(settings, store, reader, dry_run=mode == "dry_run"))
        except RUN_ERRORS as exc:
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
    if args.command == "serve":
        return cmd_serve(args, settings, reader, mode, db, (triage, review))
    if args.command in ("replay", "replay-dir"):
        try:
            items = ([(args.file, load_recording(args.file))] if args.command == "replay"
                     else recordings_in(args.directory))
        except (OSError, ValueError) as exc:
            print(f"cannot read recordings: {exc}", file=sys.stderr)
            return 2
    try:
        store = Store(db)
    except StateSchemaError as exc:
        print(f"state error: {exc}", file=sys.stderr)
        return 2
    executor = build_executor(settings, store, reader, dry_run=mode == "dry_run")
    supervisor = build_supervisor(settings, reader, store, triage, review, fresh=args.fresh, executor=executor)
    try:
        with state_lock(db):
            if args.command == "run":
                result = cmd_run(args, settings, reader, supervisor)
                _print_result(result, args.json)
                return 0
            failures = 0
            for path, recording in items:
                try:
                    result = _replay_one(path, recording, settings, reader, supervisor)
                except (*RUN_ERRORS, ValueError) as exc:
                    failures += 1
                    print(f"{path.name}: error: {type(exc).__name__}: {mask_secrets(str(exc))}")
                    continue
                if args.out:
                    write_output(args.out, result.delivery_id, result)
                if args.command == "replay":
                    _print_result(result, args.json)
                else:
                    print(mask_secrets(format_replay_line(path.name, result), output_secrets(result)))
            return 1 if failures else 0
    except RUN_ERRORS as exc:
        log.error("%s: %s", type(exc).__name__, exc)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
