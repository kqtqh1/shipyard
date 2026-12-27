"""GitHub App authentication: App JWT -> installation access token, cached and renewed.

Installation tokens are always minted with:
  * `repositories=[<target repo>]`, so the token cannot touch any other repository the App
    might be installed on, and
  * `READ_ONLY_PERMISSIONS`, a read-only subset of the App's permissions. GitHub refuses any write
    made with such a token, even if the App itself was granted write access.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

import httpx
import jwt

from shipyard.config import SecretMaskingFilter, Settings
from shipyard.github.errors import GitHubError, error_from_response

log = logging.getLogger(__name__)

USER_AGENT = "shipyard"
API_VERSION = "2022-11-28"
JWT_LIFETIME = 9 * 60  # GitHub allows at most 10 minutes
CLOCK_SKEW = 60
RENEW_MARGIN = 5 * 60  # renew installation tokens this long before they expire

READ_ONLY_PERMISSIONS = {
    "pull_requests": "read",
    "contents": "read",
    "actions": "read",
    "checks": "read",
    "metadata": "read",
}


def base_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }


class GitHubAppAuth:
    def __init__(
        self,
        settings: Settings,
        http: httpx.Client | None = None,
        permissions: dict[str, str] | None = None,
        clock=time.time,
    ):
        self._settings = settings
        self._http = http or httpx.Client(base_url=settings.api_url, timeout=30)
        self._permissions = permissions or READ_ONLY_PERMISSIONS
        self._clock = clock
        self._installation_id = settings.installation_id
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()
        self.granted_permissions: dict[str, str] = {}
        self.granted_repositories: list[str] = []

    @property
    def repo_owner(self) -> str:
        return self._settings.target_repo.split("/")[0]

    @property
    def repo_name(self) -> str:
        return self._settings.target_repo.split("/")[1]

    def app_jwt(self) -> str:
        now = int(self._clock())
        payload = {"iat": now - CLOCK_SKEW, "exp": now + JWT_LIFETIME, "iss": self._settings.app_id}
        try:
            return jwt.encode(payload, self._settings.private_key.get_secret_value(), algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError) as exc:
            raise GitHubError(f"invalid GitHub App private key: {type(exc).__name__}") from None

    def _app_request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = base_headers() | {"Authorization": f"Bearer {self.app_jwt()}"}
        response = self._http.request(method, path, headers=headers, **kwargs)
        if response.is_error:
            raise error_from_response(response)
        return response

    def app_get(self, path: str) -> dict:
        """GET an App-level endpoint (/app, /app/hook/config, ...) with the App JWT. Read-only."""
        return self._app_request("GET", path).json()

    def installation_id(self) -> int:
        """Configured ID, or the App's installation on the target repo."""
        if self._installation_id is None:
            data = self._app_request("GET", f"/repos/{self._settings.target_repo}/installation").json()
            self._installation_id = int(data["id"])
            log.info("resolved installation id %s for %s", self._installation_id, self._settings.target_repo)
        return self._installation_id

    def token(self, force_refresh: bool = False) -> str:
        with self._lock:
            if force_refresh or not self._token or self._clock() >= self._expires_at - RENEW_MARGIN:
                self._mint()
            return self._token  # type: ignore[return-value]

    def _mint(self) -> None:
        body = {"repositories": [self.repo_name], "permissions": self._permissions}
        data = self._app_request(
            "POST", f"/app/installations/{self.installation_id()}/access_tokens", json=body
        ).json()
        repos = {r["full_name"].lower() for r in data.get("repositories", [])}
        if repos and repos != {self._settings.target_repo.lower()}:
            raise GitHubError(f"installation token scoped to unexpected repositories: {sorted(repos)}")
        self.granted_permissions = data.get("permissions", {})
        self.granted_repositories = sorted(repos)
        self._token = data["token"]
        SecretMaskingFilter.register(self._token)
        self._expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
        log.info("minted installation token (permissions=%s)", self.granted_permissions)
