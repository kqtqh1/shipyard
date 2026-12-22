"""Errors raised by the GitHub client. Messages never include tokens or headers."""

from __future__ import annotations

import httpx


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class GitHubNotFound(GitHubError):
    pass


class GitHubPermissionError(GitHubError):
    """401/403 that is not a rate limit, e.g. 'Resource not accessible by integration'."""


class GitHubRateLimited(GitHubError):
    pass


def error_from_response(response: httpx.Response) -> GitHubError:
    try:
        detail = response.json().get("message", "")
    except ValueError:
        detail = response.text[:200]
    message = f"GitHub {response.request.method} {response.request.url.path} -> {response.status_code}: {detail}"
    if response.status_code == 404:
        return GitHubNotFound(message, response.status_code)
    if response.status_code in (401, 403):
        return GitHubPermissionError(message, response.status_code)
    return GitHubError(message, response.status_code)
