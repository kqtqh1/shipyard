import json
import logging

import httpx
import jwt
import pytest
from pydantic import SecretStr

from conftest import API, INSTALLATION_ID, REPO, TOKEN
from shipyard.config import ConfigError, SecretMaskingFilter, load_settings
from shipyard.github import GitHubAppAuth, GitHubError, GitHubPermissionError
from shipyard.github.auth import READ_ONLY_PERMISSIONS


def make_auth(settings, clock=lambda: 1_700_000_000.0):
    return GitHubAppAuth(settings, http=httpx.Client(base_url=API), clock=clock)


def test_app_jwt_claims_and_signature(settings, rsa_key):
    token = make_auth(settings).app_jwt()
    claims = jwt.decode(
        token, rsa_key.public_key(), algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False}
    )
    assert claims["iss"] == "424242"
    assert claims["iat"] == 1_700_000_000 - 60  # backdated for clock skew
    assert claims["exp"] - 1_700_000_000 <= 600  # GitHub's 10-minute maximum


def test_installation_token_is_read_only_and_scoped_to_target_repo(settings, gh):
    auth = make_auth(settings)
    assert auth.token() == TOKEN
    request = gh.calls.last.request
    assert request.url.path == f"/app/installations/{INSTALLATION_ID}/access_tokens"
    assert request.headers["Authorization"].startswith("Bearer ey")  # App JWT, not a token
    body = json.loads(request.content)
    assert body["repositories"] == ["your-repo"]
    assert body["permissions"] == READ_ONLY_PERMISSIONS
    assert set(body["permissions"].values()) == {"read"}
    assert auth.granted_repositories == [REPO.lower()]


def test_token_is_cached_then_renewed_before_expiry(settings, gh):
    now = [1_700_000_000.0]
    gh.routes[0].respond(
        201, json={"token": TOKEN, "expires_at": "2023-11-14T23:13:20Z", "repositories": [{"full_name": REPO}]}
    )  # expires at 1_700_003_600, i.e. one hour from `now`
    auth = make_auth(settings, clock=lambda: now[0])
    auth.token()
    auth.token()
    assert gh.routes[0].call_count == 1
    now[0] += 3600 - 299  # inside the 5-minute renewal margin
    auth.token()
    assert gh.routes[0].call_count == 2


def test_installation_id_is_resolved_when_not_configured(settings, gh):
    settings = settings.model_copy(update={"installation_id": None})
    lookup = gh.get(f"/repos/{REPO}/installation").respond(200, json={"id": INSTALLATION_ID})
    assert make_auth(settings).token() == TOKEN
    assert lookup.called


def test_token_scoped_to_other_repo_is_rejected(settings, gh):
    gh.routes[0].respond(
        201,
        json={"token": TOKEN, "expires_at": "2099-01-01T00:00:00Z", "repositories": [{"full_name": "x/other"}]},
    )
    with pytest.raises(GitHubError, match="unexpected repositories"):
        make_auth(settings).token()


def test_permission_error_does_not_leak_key(settings, gh, private_pem):
    gh.routes[0].respond(403, json={"message": "Resource not accessible by integration"})
    with pytest.raises(GitHubPermissionError) as info:
        make_auth(settings).token()
    assert "BEGIN PRIVATE KEY" not in str(info.value)


def test_invalid_private_key_is_reported_without_echoing_it(settings):
    bad = settings.model_copy(update={"private_key": SecretStr("not-a-key-but-secret")})
    with pytest.raises(GitHubError) as info:
        make_auth(bad).app_jwt()
    assert "not-a-key" not in str(info.value)


def test_secret_masking_filter_masks_registered_token(caplog):
    SecretMaskingFilter.register(TOKEN)
    logger = logging.getLogger("test.mask")
    logger.addFilter(SecretMaskingFilter())
    with caplog.at_level(logging.INFO):
        logger.info("token is %s", TOKEN)
    assert TOKEN not in caplog.text
    assert "ghs_te…00" in caplog.text


def test_load_settings_requires_variables_and_validates_repo(tmp_path, private_pem):
    with pytest.raises(ConfigError, match="GITHUB_APP_ID"):
        load_settings({})
    key = tmp_path / "app.pem"
    key.write_text(private_pem)
    env = {"GITHUB_APP_ID": "1", "GITHUB_APP_PRIVATE_KEY_PATH": str(key), "SHIPYARD_TARGET_REPO": "bad"}
    with pytest.raises(ConfigError, match="owner/name"):
        load_settings(env)
    settings = load_settings(env | {"SHIPYARD_TARGET_REPO": "me/repo", "GITHUB_APP_SLUG": "shipyard-bot"})
    assert settings.bot_login == "shipyard-bot[bot]"
    assert settings.installation_id is None
