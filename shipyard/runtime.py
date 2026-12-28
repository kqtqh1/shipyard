"""What the CLI, `shipyard replay` and the webhook server share: how a mode is wired.

Modes:

- `dry_run` (the default everywhere): the executor logs each GitHub write request instead of sending it.
- `live`: the executor sends the writes. Only `shipyard serve --live`, `run --live`, `approve --live`
  and `reject --live` build it; replay is dry-run only.

Each mode has its own SQLite file (`data/shipyard.db`, `data/shipyard-live.db`). Reviews and proposals
are not split by mode inside a file, so a dry run (say with `--fresh`) must never share the live file.

`state_lock()` serializes work on one state file across processes (the server's worker and a CLI
`approve`), so an idempotency claim left `started` can only mean a crash, never "busy elsewhere".
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal, Mapping

import httpx

from shipyard.actions import Executor
from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.config import ConfigError, Settings
from shipyard.github import GitHubAppAuth, GitHubReader
from shipyard.graph.store import Store
from shipyard.graph.supervisor import Supervisor, SupervisorDeps
from shipyard.handler import HandleResult
from shipyard.llm import Completion, litellm_completion, load_models_config
from shipyard.redact import mask_strings
from shipyard.security.secrets import secret_values_in

Mode = Literal["dry_run", "live"]
DEFAULT_DB: dict[str, str] = {"dry_run": "data/shipyard.db", "live": "data/shipyard-live.db"}
DB_ENV: dict[str, str] = {"dry_run": "SHIPYARD_DB_PATH", "live": "SHIPYARD_LIVE_DB_PATH"}
RECORDED_DIR = "events/recorded"  # public, committed: sanitized recordings
RAW_DIR = "data/raw_events"  # private, git-ignored: bodies exactly as GitHub sent them
OUTPUTS_DIR = "data/outputs"  # private, git-ignored: the masked structured result of every delivery


def db_path(mode: Mode, override: str | None = None, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    path = override or env.get(DB_ENV[mode]) or DEFAULT_DB[mode]
    if path == ":memory:":
        return path
    other = "live" if mode == "dry_run" else "dry_run"
    if Path(path).resolve() == Path(env.get(DB_ENV[other]) or DEFAULT_DB[other]).resolve():
        raise ConfigError(f"the {mode} state file must not be the {other} one ({path})")
    return path


def require_live(settings: Settings) -> None:
    """Live writes need to recognize the App's own summary comment, reviews and events."""
    if not settings.bot_login:
        raise ConfigError("live mode needs GITHUB_APP_SLUG, so Shipyard can recognize its own comments and events")


class StateBusy(RuntimeError):
    """The state file stayed locked (the worker is handling an event) for longer than the caller waits."""


@contextmanager
def state_lock(db: str, timeout: float | None = None) -> Iterator[None]:
    """An exclusive lock per state file, held while one event or one approval is handled. With a
    `timeout`, raise StateBusy instead of waiting longer (the dashboard must answer, not hang)."""
    if db == ":memory:":
        yield
        return
    lock_path = Path(f"{db}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as handle:
        if timeout is None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StateBusy(f"{db} is busy") from None
                    time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# -- builders ------------------------------------------------------------------------------------


def build_reader(settings: Settings, http: httpx.Client | None = None) -> GitHubReader:
    http = http or httpx.Client(base_url=settings.api_url, timeout=30)
    return GitHubReader(settings, GitHubAppAuth(settings, http=http), http=http)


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


# -- outputs -------------------------------------------------------------------------------------


def output_secrets(result: HandleResult) -> set[str]:
    """Secret values in the PR (patches, diff, description, commits), so printed output can mask them."""
    if result.context is None:
        return set()
    pr = result.context.pr
    return secret_values_in([pr.diff, pr.body, *(f.patch for f in pr.files), *(c.message for c in pr.commits)])


def masked_result(result: HandleResult) -> dict:
    return mask_strings(result.model_dump(mode="json"), output_secrets(result))


def write_output(directory: str | Path, name: str, result: HandleResult) -> Path:
    """The masked structured result of one delivery, kept privately (it holds diffs and CI logs)."""
    path = Path(directory) / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(masked_result(result), handle, indent=2, ensure_ascii=False)
    return path
