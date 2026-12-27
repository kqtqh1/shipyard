"""`shipyard check-app`: is the GitHub App set up the way Shipyard needs, and no wider?

Read-only App-level calls (with the App JWT):

- `GET /app`: the permissions and webhook events the App asks for;
- `GET /repos/{repo}/installation`: what the installation on the target repo actually granted
  (permission changes count only once the owner accepts them there) and which repos it covers;
- `GET /app/hook/config`: the webhook delivers JSON and has a secret.

Shipyard needs `pull_request` and `workflow_run` events, read & write on Pull requests, Contents
(merge), Issues (labels and comments) and Actions (re-runs), read on Checks and Metadata, and nothing
on Workflows or Administration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from shipyard.github.auth import GitHubAppAuth
from shipyard.github.errors import GitHubError

REQUIRED_EVENTS = ("pull_request", "workflow_run")
REQUIRED_PERMISSIONS = {"pull_requests": "write", "contents": "write", "issues": "write", "actions": "write",
                        "checks": "read", "metadata": "read"}
FORBIDDEN_PERMISSIONS = ("workflows", "administration")
LEVEL = {"read": 1, "write": 2, "admin": 3}


@dataclass
class AppCheck:
    problems: list[str] = field(default_factory=list)  # Shipyard can't work, or has more access than allowed
    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _permissions(where: str, granted: dict[str, str], check: AppCheck) -> None:
    for name, level in REQUIRED_PERMISSIONS.items():
        have = granted.get(name)
        if LEVEL.get(have or "", 0) < LEVEL[level]:
            check.problems.append(f"{where}: {name} is {have or 'not granted'}, needs {level}")
        elif LEVEL[have] > LEVEL[level]:
            check.problems.append(f"{where}: {name} is {have}, but {level} is enough")
    for name in FORBIDDEN_PERMISSIONS:
        if name in granted:
            check.problems.append(f"{where}: {name} must have no access (it has {granted[name]})")
    extra = sorted(set(granted) - set(REQUIRED_PERMISSIONS) - set(FORBIDDEN_PERMISSIONS))
    if extra:
        check.warnings.append(f"{where}: permissions Shipyard does not use: {', '.join(extra)}")


def _events(where: str, events: list[str], check: AppCheck) -> None:
    missing = [e for e in REQUIRED_EVENTS if e not in events]
    if missing:
        check.problems.append(f"{where}: not subscribed to {', '.join(missing)} events")
    extra = sorted(set(events) - set(REQUIRED_EVENTS))
    if extra:
        check.warnings.append(f"{where}: subscribed to events Shipyard ignores: {', '.join(extra)}")


def check_app(auth: GitHubAppAuth, target_repo: str) -> AppCheck:
    check = AppCheck()
    app = auth.app_get("/app")
    check.info.append(f"App {app.get('slug')!r} (id {app.get('id')})")
    _permissions("App", app.get("permissions") or {}, check)
    _events("App", app.get("events") or [], check)

    installation = auth.app_get(f"/repos/{target_repo}/installation")
    check.info.append(f"installed on {target_repo} (installation {installation.get('id')})")
    _permissions("installation", installation.get("permissions") or {}, check)
    _events("installation", installation.get("events") or [], check)
    if installation.get("repository_selection") != "selected":
        check.problems.append("installation: covers all repositories; install it on the target repo only")

    try:
        hook = auth.app_get("/app/hook/config")
    except GitHubError as exc:
        check.warnings.append(f"webhook config could not be read ({exc})")
    else:
        url = hook.get("url") or ""
        check.info.append(f"webhook delivers to host {urlsplit(url).hostname or '(none)'}")  # not the full URL
        if hook.get("content_type") != "json":
            check.problems.append(f"webhook content type is {hook.get('content_type')!r}; set it to application/json")
        if not hook.get("secret"):
            check.problems.append("webhook has no secret: set one, and the same value as GITHUB_WEBHOOK_SECRET")
        if str(hook.get("insecure_ssl", "0")) != "0":
            check.problems.append("webhook SSL verification is disabled")
    return check
