"""The only GitHub client that can write. Imported by `shipyard.actions` and nothing else.

It has exactly one public method per allowed write action and nothing more:

| Method | Request | Token permissions |
|---|---|---|
| `post_comment` | `POST /issues/{pr}/comments` | pull_requests: write |
| `update_summary_comment` | `PATCH /issues/comments/{id}` (or `POST` when there is none yet) | pull_requests: write |
| `add_labels` | `POST /issues/{pr}/labels` | pull_requests: write |
| `submit_review` | `POST /pulls/{pr}/reviews` | pull_requests: write |
| `rerun_failed_jobs` | `POST /actions/runs/{id}/rerun-failed-jobs` | actions: write |
| `merge` | `PUT /pulls/{pr}/merge` with the reviewed `sha` | contents: write, pull_requests: write |

Every request goes through `_send`, which only accepts those (method, path) pairs under
`/repos/<target repo>`, refuses a body that still contains a secret, and asks for a token minted
with just that action's permissions (`contents: write`, which also allows pushes, only for merge).
There is no method that pushes, deletes, closes, edits workflows or changes settings, and the
installation tokens never carry `workflows` or `administration`.

Dry run: `_send` logs and records the exact (masked) request instead of sending it, and mints no token.
Writes are not retried on errors or timeouts (a timed-out write may have happened); only a 401 is
retried once with a fresh token, because GitHub did not act on it.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from shipyard.config import Settings
from shipyard.github.auth import GitHubAppAuth, base_headers
from shipyard.github.errors import GitHubError, GitHubRateLimited, error_from_response
from shipyard.redact import find_secrets, mask_strings

log = logging.getLogger(__name__)

_RW = "write"
PERMISSIONS: dict[str, dict[str, str]] = {
    "post_comment": {"pull_requests": _RW, "metadata": "read"},
    "update_summary_comment": {"pull_requests": _RW, "metadata": "read"},
    "add_labels": {"pull_requests": _RW, "metadata": "read"},
    "submit_review": {"pull_requests": _RW, "metadata": "read"},
    "rerun_failed_jobs": {"actions": _RW, "metadata": "read"},
    "merge": {"contents": _RW, "pull_requests": _RW, "metadata": "read"},
}
ROUTES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "post_comment": [("POST", re.compile(r"/issues/\d+/comments"))],
    "update_summary_comment": [("PATCH", re.compile(r"/issues/comments/\d+")),
                               ("POST", re.compile(r"/issues/\d+/comments"))],
    "add_labels": [("POST", re.compile(r"/issues/\d+/labels"))],
    "submit_review": [("POST", re.compile(r"/pulls/\d+/reviews"))],
    "rerun_failed_jobs": [("POST", re.compile(r"/actions/runs/\d+/rerun-failed-jobs"))],
    "merge": [("PUT", re.compile(r"/pulls/\d+/merge"))],
}
SHA = re.compile(r"^[0-9a-f]{40}$")


class WriteRefused(GitHubError):
    """The writer refused to build a request (not an allowed route, or a secret in the body)."""


def _strings(data: Any):
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for v in data.values():
            yield from _strings(v)
    elif isinstance(data, list):
        for v in data:
            yield from _strings(v)


class GitHubWriter:
    def __init__(self, settings: Settings, http: httpx.Client | None = None, *, dry_run: bool = True):
        self.repo = settings.target_repo
        self.dry_run = dry_run
        self._settings = settings
        self._http = http or httpx.Client(base_url=settings.api_url, timeout=30)
        self._api_url = settings.api_url.rstrip("/")
        self._auth: dict[str, GitHubAppAuth] = {}
        self.requests: list[dict[str, Any]] = []  # every request built (sent or, in dry run, only logged)

    # -- the six actions ---------------------------------------------------------------------------

    def post_comment(self, pr: int, body: str) -> dict:
        return self._send("post_comment", "POST", f"/issues/{int(pr)}/comments", {"body": body})

    def update_summary_comment(self, pr: int, body: str, comment_id: int | None) -> dict:
        """Edit the summary comment `comment_id`, or create it when there is none yet."""
        if comment_id is None:
            return self._send("update_summary_comment", "POST", f"/issues/{int(pr)}/comments", {"body": body})
        return self._send("update_summary_comment", "PATCH", f"/issues/comments/{int(comment_id)}", {"body": body})

    def add_labels(self, pr: int, labels: list[str]) -> dict:
        return self._send("add_labels", "POST", f"/issues/{int(pr)}/labels", {"labels": list(labels)})

    def submit_review(self, pr: int, commit_id: str, event: str, body: str, comments: list[dict]) -> dict:
        if event not in ("APPROVE", "COMMENT", "REQUEST_CHANGES") or not SHA.match(commit_id):
            raise WriteRefused(f"invalid review: event {event!r}, commit {commit_id[:12]!r}")
        return self._send("submit_review", "POST", f"/pulls/{int(pr)}/reviews",
                          {"commit_id": commit_id, "event": event, "body": body, "comments": comments})

    def rerun_failed_jobs(self, run_id: int) -> dict:
        return self._send("rerun_failed_jobs", "POST", f"/actions/runs/{int(run_id)}/rerun-failed-jobs", None)

    def merge(self, pr: int, sha: str, method: str) -> dict:
        """GitHub refuses the merge (409) if the head is no longer `sha`: the reviewed commit or nothing."""
        if not SHA.match(sha) or method not in ("merge", "squash", "rebase"):
            raise WriteRefused(f"invalid merge: sha {sha[:12]!r}, method {method!r}")
        return self._send("merge", "PUT", f"/pulls/{int(pr)}/merge", {"sha": sha, "merge_method": method})

    # -- transport ---------------------------------------------------------------------------------

    def _token(self, action: str, force_refresh: bool = False) -> str:
        if action not in self._auth:
            self._auth[action] = GitHubAppAuth(self._settings, http=self._http, permissions=PERMISSIONS[action])
        return self._auth[action].token(force_refresh=force_refresh)

    def _send(self, action: str, method: str, path: str, body: dict | None) -> dict:
        if not any(method == m and pattern.fullmatch(path) for m, pattern in ROUTES.get(action, [])):
            raise WriteRefused(f"{action}: {method} {path} is not an allowed write")
        if any(find_secrets(s) for s in _strings(body)):
            raise WriteRefused(f"{action}: the request body contains a secret; nothing was sent")
        url = f"{self._api_url}/repos/{self.repo}{path}"
        record = {"action": action, "method": method, "path": f"/repos/{self.repo}{path}",
                  "json": mask_strings(body), "dry_run": self.dry_run}
        self.requests.append(record)
        if self.dry_run:
            log.info("dry-run: would %s %s %s", method, record["path"], json.dumps(record["json"], ensure_ascii=False)[:500])
            return {"dry_run": True}
        for attempt in range(2):
            headers = base_headers() | {"Authorization": f"Bearer {self._token(action, force_refresh=attempt > 0)}"}
            response = self._http.request(method, url, json=body, headers=headers)
            if response.status_code == 401 and attempt == 0:
                continue
            if response.status_code in (403, 429) and (response.headers.get("retry-after")
                                                      or response.headers.get("x-ratelimit-remaining") == "0"):
                raise GitHubRateLimited(f"rate limited on {method} {record['path']}", response.status_code)
            if response.is_error:
                raise error_from_response(response)
            log.info("%s %s -> %s", method, record["path"], response.status_code)
            return response.json() if response.content else {}
        raise GitHubError(f"{method} {record['path']}: unauthorized after a token refresh")
