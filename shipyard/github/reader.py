"""Read-only GitHub REST client for the configured target repository.

Every request goes through `_get`, which only issues GET requests and only for paths under
`/repos/<target repo>/`. Write calls (reviews, labels, merges) belong to `GitHubWriter`
(shipyard/github/writer.py), which only the action executor imports.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from shipyard.config import Settings
from shipyard.github.auth import GitHubAppAuth, base_headers
from shipyard.github.errors import GitHubError, GitHubRateLimited, error_from_response

log = logging.getLogger(__name__)

DIFF_MEDIA = "application/vnd.github.diff"
RAW_MEDIA = "application/vnd.github.raw+json"
MAX_RETRIES = 2
MAX_RATE_LIMIT_WAIT = 60.0  # seconds; longer waits raise GitHubRateLimited instead of blocking
MAX_PAGES = 30  # 3,000 items at per_page=100; GitHub caps PR files at 3,000 anyway


class GitHubReader:
    def __init__(
        self,
        settings: Settings,
        auth: GitHubAppAuth,
        http: httpx.Client | None = None,
        sleep=time.sleep,
    ):
        self.repo = settings.target_repo
        self.default_branch = settings.default_branch
        self._auth = auth
        self._http = http or httpx.Client(base_url=settings.api_url, timeout=30)
        self._sleep = sleep
        self._prefix = f"/repos/{self.repo}"
        self._api_url = settings.api_url.rstrip("/")

    # -- transport ----------------------------------------------------------------------------

    def _get(self, path: str, *, params: dict | None = None, accept: str | None = None) -> httpx.Response:
        """GET a repo-relative path ('/pulls/1') or an absolute pagination URL from a Link header.

        Relative paths are always prefixed with the target repo. Absolute URLs (Link headers, which
        GitHub may write as /repositories/<id>/...) must point at the configured API host.
        """
        if path.startswith(("http://", "https://")):
            if not path.startswith(f"{self._api_url}/"):
                raise GitHubError(f"refusing request to another host: {httpx.URL(path).host}")
            url = path
        else:
            url = f"{self._api_url}{self._prefix}{path}"

        refreshed = False
        for attempt in range(MAX_RETRIES + 1):
            headers = base_headers() | {"Authorization": f"Bearer {self._auth.token()}"}
            if accept:
                headers["Accept"] = accept
            response = self._http.request("GET", url, params=params, headers=headers)

            if response.status_code == 401 and not refreshed:
                refreshed = True
                self._auth.token(force_refresh=True)
                continue
            wait = self._retry_wait(response)
            if wait is not None and attempt < MAX_RETRIES:
                log.warning("GitHub %s on %s, retrying in %.0fs", response.status_code, url, wait)
                self._sleep(wait)
                continue
            if wait is not None and response.status_code in (403, 429):
                raise GitHubRateLimited(f"rate limited on {httpx.URL(url).path}", response.status_code)
            return response
        return response

    @staticmethod
    def _retry_wait(response: httpx.Response) -> float | None:
        """Seconds to wait before retrying, or None if the response must not be retried."""
        status = response.status_code
        if status in (403, 429):
            # Only real rate limits are retried; a plain 403 is a permission error.
            if "retry-after" in response.headers:
                return min(float(response.headers["retry-after"]), MAX_RATE_LIMIT_WAIT)
            if response.headers.get("x-ratelimit-remaining") == "0":
                reset = float(response.headers.get("x-ratelimit-reset", time.time()))
                wait = max(reset - time.time(), 1.0)
                if wait > MAX_RATE_LIMIT_WAIT:
                    raise GitHubRateLimited(f"rate limit resets in {wait:.0f}s", status)
                return wait
            return None
        if status in (500, 502, 503, 504):
            return 2.0
        return None

    def _json(self, path: str, **kwargs) -> Any:
        response = self._get(path, **kwargs)
        if response.is_error:
            raise error_from_response(response)
        return response.json()

    def _paginate(self, path: str, *, params: dict | None = None, key: str | None = None) -> list[dict]:
        """Follow `Link: rel=next`. `key` names the list inside object responses (e.g. 'jobs')."""
        items: list[dict] = []
        url: str | None = path
        params = {"per_page": 100, **(params or {})}
        for _ in range(MAX_PAGES):
            response = self._get(url, params=params)
            if response.is_error:
                raise error_from_response(response)
            data = response.json()
            items.extend(data[key] if key else data)
            url = response.links.get("next", {}).get("url")
            params = None  # the next URL already carries the query string
            if not url:
                return items
        log.warning("stopped paginating %s after %d pages", path, MAX_PAGES)
        return items

    # -- pull requests ------------------------------------------------------------------------

    def get_pull(self, number: int) -> dict:
        return self._json(f"/pulls/{number}")

    def list_pull_files(self, number: int) -> list[dict]:
        """Changed files. `patch` is absent for binary or very large files."""
        return self._paginate(f"/pulls/{number}/files")

    def get_pull_diff(self, number: int) -> str | None:
        """Unified diff of the whole PR, or None when GitHub refuses (diff too large)."""
        response = self._get(f"/pulls/{number}", accept=DIFF_MEDIA)
        if response.status_code in (406, 422):
            log.warning("diff for PR #%s too large; use per-file patches", number)
            return None
        if response.is_error:
            raise error_from_response(response)
        return response.text

    def list_pull_commits(self, number: int) -> list[dict]:
        return self._paginate(f"/pulls/{number}/commits")

    def get_commit(self, sha: str) -> dict:
        """One commit with its changed files (GitHub lists at most 300 here)."""
        return self._json(f"/commits/{sha}")

    def list_pull_reviews(self, number: int) -> list[dict]:
        return self._paginate(f"/pulls/{number}/reviews")

    def list_issue_comments(self, number: int) -> list[dict]:
        """Conversation comments of a PR (the executor finds its summary and triage comments here)."""
        return self._paginate(f"/issues/{number}/comments")

    def find_pulls_for_sha(self, sha: str) -> list[dict]:
        """Open PRs whose head is `sha` (workflow_run payloads from forks have no PR reference)."""
        pulls = self._paginate(f"/commits/{sha}/pulls")
        matches = [p for p in pulls if p.get("state") == "open" and p["head"]["sha"] == sha]
        if matches:
            return matches
        # The commit->pulls index can lag behind a fresh push; fall back to scanning open PRs.
        return [p for p in self._paginate("/pulls", params={"state": "open"}) if p["head"]["sha"] == sha]

    # -- GitHub Actions -----------------------------------------------------------------------

    def list_workflows(self) -> list[dict]:
        """The repository's workflows (id, name, path, state)."""
        return self._paginate("/actions/workflows", key="workflows")

    def list_workflow_runs(self, head_sha: str) -> list[dict]:
        return self._paginate("/actions/runs", params={"head_sha": head_sha}, key="workflow_runs")

    def get_workflow_run(self, run_id: int, attempt: int | None = None) -> dict:
        return self._json(f"/actions/runs/{run_id}/attempts/{attempt}" if attempt else f"/actions/runs/{run_id}")

    def list_run_jobs(self, run_id: int, attempt: int | None = None) -> list[dict]:
        """Jobs with their steps, for one attempt (default: the latest)."""
        path = f"/actions/runs/{run_id}/attempts/{attempt}/jobs" if attempt else f"/actions/runs/{run_id}/jobs"
        return self._paginate(path, key="jobs")

    def get_job_log(self, job_id: int) -> str | None:
        """Plain-text job log, or None if it is not available (job running, or log expired)."""
        response = self._get(f"/actions/jobs/{job_id}/logs")
        if response.status_code in (404, 410):
            return None
        if response.is_redirect:
            # The log lives on a pre-signed blob URL: fetch it without our Authorization header.
            blob = self._http.get(response.headers["location"], headers={"User-Agent": "shipyard"})
            if blob.is_error:
                raise error_from_response(blob)
            return blob.text
        if response.is_error:
            raise error_from_response(response)
        return response.text

    # -- repository files (policy, labels) ----------------------------------------------------

    def get_file(self, path: str, ref: str | None = None) -> str | None:
        """Text of `path` at `ref` (default branch by default), or None if it does not exist."""
        response = self._get(
            f"/contents/{quote(path, safe='/')}", params={"ref": ref or self.default_branch}, accept=RAW_MEDIA
        )
        if response.status_code == 404:
            return None
        if response.is_error:
            raise error_from_response(response)
        return response.text

    def get_yaml(self, path: str, ref: str | None = None) -> Any:
        """Parsed YAML from the default branch. Raises GitHubError if it is not valid YAML."""
        text = self.get_file(path, ref)
        if text is None:
            return None
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise GitHubError(f"{path} on {ref or self.default_branch} is not valid YAML: {exc}") from None
