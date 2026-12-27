"""Settings and logging.

Settings come from environment variables (optionally loaded from `.env` by the CLI).
Secrets are held as `SecretStr` and registered with the log filter so they are never printed.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Mapping

from pydantic import BaseModel, SecretStr, field_validator

from shipyard.redact import mask_secrets

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ConfigError(RuntimeError):
    """Missing or invalid configuration."""


class Settings(BaseModel):
    app_id: str
    private_key: SecretStr
    target_repo: str
    installation_id: int | None = None
    app_slug: str | None = None
    webhook_secret: SecretStr | None = None  # GITHUB_WEBHOOK_SECRET: required by `shipyard serve`
    api_url: str = "https://api.github.com"
    default_branch: str = "main"
    log_level: str = "INFO"

    @field_validator("target_repo")
    @classmethod
    def _repo_format(cls, value: str) -> str:
        if not REPO_RE.match(value):
            raise ValueError("SHIPYARD_TARGET_REPO must look like 'owner/name'")
        return value

    @property
    def bot_login(self) -> str | None:
        """The login GitHub uses for this App's own events, e.g. `shipyard-bot[bot]`."""
        return f"{self.app_slug}[bot]" if self.app_slug else None


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    missing = [k for k in ("GITHUB_APP_ID", "SHIPYARD_TARGET_REPO") if not env.get(k)]
    key_path = env.get("GITHUB_APP_PRIVATE_KEY_PATH")
    if not key_path:
        missing.append("GITHUB_APP_PRIVATE_KEY_PATH")
    if missing:
        raise ConfigError(f"missing environment variables: {', '.join(missing)} (see .env.example)")
    try:
        private_key = Path(key_path).expanduser().read_text()
    except OSError as exc:
        raise ConfigError(f"cannot read GITHUB_APP_PRIVATE_KEY_PATH: {exc.strerror}") from None
    installation = env.get("GITHUB_APP_INSTALLATION_ID")
    try:
        settings = Settings(
            app_id=env["GITHUB_APP_ID"],
            private_key=SecretStr(private_key),
            target_repo=env["SHIPYARD_TARGET_REPO"],
            installation_id=int(installation) if installation else None,
            app_slug=env.get("GITHUB_APP_SLUG") or None,
            webhook_secret=SecretStr(env["GITHUB_WEBHOOK_SECRET"]) if env.get("GITHUB_WEBHOOK_SECRET") else None,
            api_url=env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
            default_branch=env.get("SHIPYARD_DEFAULT_BRANCH", "main"),
            log_level=env.get("SHIPYARD_LOG_LEVEL", "INFO"),
        )
    except ValueError as exc:  # pydantic ValidationError and int() both subclass ValueError
        raise ConfigError(str(exc)) from None
    SecretMaskingFilter.register(settings.private_key.get_secret_value())
    if settings.webhook_secret is not None:
        SecretMaskingFilter.register(settings.webhook_secret.get_secret_value())
    # LLM provider keys (read by LiteLLM from the environment) must never reach a log line either.
    for name, value in env.items():
        if name.endswith(("_API_KEY", "_TOKEN", "_SECRET")):
            SecretMaskingFilter.register(value)
    return settings


class SecretMaskingFilter(logging.Filter):
    """Masks registered secret values (tokens, keys) and secret-looking patterns in every log record."""

    _secrets: set[str] = set()

    @classmethod
    def register(cls, secret: str) -> None:
        if secret and len(secret) >= 8:
            cls._secrets.add(secret)

    @classmethod
    def known(cls) -> frozenset[str]:
        return frozenset(cls._secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = mask_secrets(record.getMessage(), self._secrets), None
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(SecretMaskingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # httpx logs full request lines at INFO; keep transport libraries quiet.
    for noisy in ("httpx", "httpcore", "LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
