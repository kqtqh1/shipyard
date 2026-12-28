"""Will CI still run for a pull request's head? Read-only, from the repository's workflow files.

The executor holds a PR review back while CI on the head has not finished, so the review carries the
final verdict. "Not started yet" and "never starts" look the same in the runs API (no run), so the
review would wait forever on a repository without CI. This module tells them apart.

A workflow is still coming when, as it is at the PR's head, it triggers for this head on an event it
has no run for yet:

- `pull_request` / `pull_request_target`: filtered by the base branch, the PR's changed files and
  `types`;
- `push` to the head branch, when that branch lives in the target repository (a fork's pushes run in
  the fork): filtered by the head branch and the files of the head commit (the push that made it).

The filters follow GitHub's syntax for `*`, `**` (also zero directories in `**/`), `?` and
`!negation`, with `branches`, `paths`, `tags` and their `-ignore` forms. Where Shipyard can't tell
(any error, an incomplete file list, `[...]`, `{...}`, `+` or `\\` in a pattern), it counts the
workflow as coming: the review waits for CI.

`pull_request_target` runs the base branch's copy of the file, so that copy decides it. A head commit
whose message holds a skip token (`[skip ci]` and the like) starts no `push` or `pull_request` run.

Known gaps: `push` paths are checked against the head commit only (a push of several commits is
judged by its last), and a workflow file that exists only on the PR branch is unknown to GitHub's
workflow list until its first run.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable, Mapping

from shipyard.github.errors import GitHubError
from shipyard.github.reader import GitHubReader

log = logging.getLogger(__name__)
PR_EVENTS = ("pull_request", "pull_request_target")
HEAD_ACTIONS = {"opened", "synchronize", "reopened"}  # the actions that start CI for a new head
DEFAULT_TYPES = HEAD_ACTIONS
ANY_EVENT = "*"  # a run whose event is unknown counts for every event
COMMIT_FILES_CAP = 300  # GitHub's commit endpoint lists at most this many files
SKIP_TOKENS = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]")


class _Unsure(Exception):
    """A filter Shipyard can't evaluate: count the workflow as running."""


def _glob(pattern: str) -> re.Pattern[str]:
    """GitHub filter pattern: `**` matches anything (`**/` also no directory), `*` anything but `/`,
    `?` zero or one of the preceding character."""
    if any(c in pattern for c in "[]{}+\\"):
        raise _Unsure(pattern)
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            if not out:
                raise _Unsure(pattern)
            out[-1] = f"(?:{out[-1]})?"
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _included(value: str, patterns: Iterable[Any]) -> bool:
    """GitHub's order-sensitive include list: a later `!pattern` excludes, a later pattern re-includes."""
    included = False
    for pattern in patterns:
        pattern = str(pattern)
        negate = pattern.startswith("!")
        if _glob(pattern[1:] if negate else pattern).match(value):
            included = not negate
    return included


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _filters_match(config: Any, branch: str, files: Callable[[], list[str] | None], *, push: bool = False,
                   actions: set[str] | frozenset[str] = frozenset(HEAD_ACTIONS)) -> bool:
    """`branch`: the base branch for `pull_request`, the pushed branch for `push`. `files`: the files
    to check `paths` against, fetched only when needed (None: unknown)."""
    if config is None:
        return True
    if not isinstance(config, dict):
        return True  # unusual: count it, the review then waits for CI
    try:
        if push:
            if ("tags" in config or "tags-ignore" in config) and not ("branches" in config or "branches-ignore" in config):
                return False  # tags only: a branch push doesn't run it
        else:
            types = _as_list(config.get("types")) or list(DEFAULT_TYPES)
            if not actions & {str(t) for t in types}:
                return False
        if "branches" in config and not _included(branch, _as_list(config["branches"])):
            return False
        if "branches-ignore" in config and _included(branch, _as_list(config["branches-ignore"])):
            return False
        if "paths" in config or "paths-ignore" in config:
            changed = files()
            if changed is None:  # the file list is incomplete or unknown: can't rule the workflow out
                return True
            if "paths" in config and not any(_included(f, _as_list(config["paths"])) for f in changed):
                return False
            if "paths-ignore" in config and all(_included(f, _as_list(config["paths-ignore"])) for f in changed):
                return False
    except _Unsure:
        return True
    return True


def _known(files: list[str] | None) -> Callable[[], list[str] | None]:
    return lambda: files


def workflow_events(workflow: Any, base_ref: str, files: Callable[[], list[str] | None] | list[str] | None,
                    head_ref: str | None = None,
                    push_files: Callable[[], list[str] | None] | list[str] | None = None,
                    actions: set[str] | frozenset[str] = frozenset(HEAD_ACTIONS)) -> set[str]:
    """The events this parsed workflow file runs on for a new head of a PR into `base_ref`.

    `files`: the PR's changed files; `push_files`: the head commit's (None: unknown). `head_ref`: the
    head branch, when its pushes run in this repository (None for a fork), so `push` is considered."""
    files = files if callable(files) else _known(files)
    push_files = push_files if callable(push_files) else _known(push_files)
    if not isinstance(workflow, dict):
        return set()  # not a workflow GitHub would run
    on = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on:` key as True
    candidates = set(PR_EVENTS) | ({"push"} if head_ref else set())
    if isinstance(on, str):
        return {on} & candidates
    if isinstance(on, list):
        return {str(e) for e in on} & candidates
    if not isinstance(on, dict):
        return set()
    events = {e for e in PR_EVENTS if e in on and _filters_match(on[e], base_ref, files, actions=actions)}
    if head_ref and "push" in on and _filters_match(on["push"], head_ref, push_files, push=True):
        events.add("push")
    return events


def triggers_on_pr(workflow: Any, base_ref: str, files: list[str] | None, head_ref: str | None = None,
                   push_files: list[str] | None = None) -> bool:
    """True if this parsed workflow file runs for a new head of the PR (see `workflow_events`)."""
    return bool(workflow_events(workflow, base_ref, files, head_ref, push_files))


def pr_expects_ci(reader: GitHubReader, *, head_sha: str, base_ref: str, files: list[str] | None,
                  head_ref: str | None = None, ran: Mapping[int, set[str]] | None = None,
                  head_message: str = "", head_actions: set[str] | None = None) -> bool:
    """Whether an active workflow will still run for this PR head: it triggers on an event it has no
    run for on the head yet. `ran`: workflow ID -> events of its runs on the head. `head_message`: the
    head commit's message. `head_actions`: the `pull_request` actions delivered for this head, so a
    workflow limited to `types: [opened]` isn't waited for after a push. Errs towards True."""
    ran = ran or {}
    seen = head_actions or set()
    # Narrow only when every action seen starts CI itself. Otherwise (nothing seen, or a draft made
    # ready, whose pushes were ignored) any of them may still apply.
    actions = seen if seen and seen <= HEAD_ACTIONS else HEAD_ACTIONS | seen
    skipped = {"push", "pull_request"} if any(t in head_message.lower() for t in SKIP_TOKENS) else set()
    commit_files: dict[str, list[str] | None] = {}

    def head_commit_files() -> list[str] | None:
        if "files" not in commit_files:
            listed = [f["filename"] for f in reader.get_commit(head_sha).get("files") or []]
            commit_files["files"] = None if len(listed) >= COMMIT_FILES_CAP else listed
        return commit_files["files"]

    try:
        workflows = [w for w in reader.list_workflows() if isinstance(w, dict) and w.get("state") == "active"
                     and str(w.get("path", "")).startswith(".github/workflows/")]
        for workflow in workflows:
            done = ran.get(workflow.get("id"), set()) | skipped
            if ANY_EVENT in done:
                continue
            events = workflow_events(_read(reader, workflow["path"], head_sha), base_ref, files, head_ref,
                                     head_commit_files, actions) - {"pull_request_target"}
            if "pull_request_target" not in done:  # GitHub runs the base branch's copy for this event
                events |= workflow_events(_read(reader, workflow["path"], base_ref), base_ref, files,
                                          actions=actions) & {
                    "pull_request_target"}
            if events - done:
                return True
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, waiting for CI is the safe answer
        log.warning("could not tell whether more CI will run (%s): assuming it will", type(exc).__name__)
        return True
    return False


def _read(reader: GitHubReader, path: str, ref: str) -> Any:
    """A workflow file at `ref`, or None if it is missing or not valid YAML (GitHub wouldn't run it)."""
    try:
        return reader.get_yaml(path, ref=ref)
    except GitHubError as exc:
        if exc.status is not None:  # GitHub could not serve it: can't rule it out
            raise
        return None
