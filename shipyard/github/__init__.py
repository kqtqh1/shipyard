"""GitHub App authentication and the read-only REST client."""

from shipyard.github.auth import GitHubAppAuth
from shipyard.github.errors import GitHubError, GitHubNotFound, GitHubPermissionError, GitHubRateLimited
from shipyard.github.reader import GitHubReader

__all__ = [
    "GitHubAppAuth",
    "GitHubError",
    "GitHubNotFound",
    "GitHubPermissionError",
    "GitHubRateLimited",
    "GitHubReader",
]
