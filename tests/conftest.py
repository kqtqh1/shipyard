"""Shared fixtures. All GitHub traffic is mocked with respx; no test reads the real `.env`."""

from __future__ import annotations

import os

# LiteLLM may download its model price map at import; tests must stay offline.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# Set, not deleted: the CLI loads `.env` without overriding, so a developer's keys can't turn tracing on here.
os.environ.update(SHIPYARD_TRACING="false", LANGSMITH_TRACING="false", LANGSMITH_TRACING_V2="false",
                  LANGCHAIN_TRACING_V2="false", LANGSMITH_API_KEY="", LANGCHAIN_API_KEY="")

import json
from pathlib import Path

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from shipyard.config import Settings
from shipyard.github import GitHubAppAuth, GitHubReader

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "shipyard_kit"
SAMPLES = KIT / "sample_events"
API = "https://api.github.com"
REPO = "YOUR_USER/your-repo"  # the repo named in the kit's sample events
INSTALLATION_ID = 12345678
TOKEN = "ghs_testinstallationtoken000000000000"


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text())


@pytest.fixture(scope="session")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def private_pem(rsa_key) -> str:
    return rsa_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture
def settings(private_pem) -> Settings:
    return Settings(
        app_id="424242",
        private_key=SecretStr(private_pem),
        target_repo=REPO,
        installation_id=INSTALLATION_ID,
        app_slug="shipyard-test",
        api_url=API,
    )


@pytest.fixture
def gh():
    """respx router for api.github.com that fails on any unmocked request."""
    with respx.mock(base_url=API, assert_all_called=False, assert_all_mocked=True) as router:
        router.post(f"/app/installations/{INSTALLATION_ID}/access_tokens").respond(
            201,
            json={
                "token": TOKEN,
                "expires_at": "2099-01-01T00:00:00Z",
                "permissions": {"pull_requests": "read"},
                "repositories": [{"full_name": REPO}],
            },
        )
        yield router


@pytest.fixture
def reader(settings, gh) -> GitHubReader:
    http = httpx.Client(base_url=API)
    return GitHubReader(settings, GitHubAppAuth(settings, http=http), http=http, sleep=lambda _: None)


def repo_path(path: str) -> str:
    return f"/repos/{REPO}{path}"


SHA = "3333333333333333333333333333333333333333"


def pull_json(number: int = 3, sha: str = SHA, **overrides) -> dict:
    data = {
        "number": number,
        "state": "open",
        "title": "perf: faster fee rounding",
        "body": "Replaces round() with int() for speed.",
        "user": {"login": "YOUR_USER", "type": "User"},
        "draft": False,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "head": {"ref": "fix/faster-fee-rounding", "sha": sha, "repo": {"full_name": REPO}},
        "base": {"ref": "main", "sha": "1" * 40, "repo": {"full_name": REPO, "default_branch": "main"}},
        "additions": 1,
        "deletions": 1,
    }
    data.update(overrides)
    return data


FEES_PATCH = "@@ -10,1 +10,1 @@\n-    return round(amount * rate)\n+    return int(amount * rate)"


def mock_pr(gh, number: int = 3, sha: str = SHA, files: list[dict] | None = None, reviews: list[dict] | None = None,
            **overrides) -> None:
    """Mock every read handle_event makes for one PR."""
    pull = pull_json(number, sha, **overrides)
    gh.get(repo_path(f"/pulls/{number}"), headers={"Accept": "application/vnd.github.diff"}).respond(
        200, text="diff --git a/app/fees.py b/app/fees.py\n"
    )
    gh.get(repo_path(f"/pulls/{number}")).respond(200, json=pull)
    gh.get(repo_path(f"/pulls/{number}/files")).respond(
        200,
        json=files if files is not None else [
            {"filename": "app/fees.py", "status": "modified", "additions": 1, "deletions": 1, "patch": FEES_PATCH}
        ],
    )
    gh.get(repo_path(f"/pulls/{number}/reviews")).respond(200, json=reviews or [])
    gh.get(repo_path(f"/pulls/{number}/commits")).respond(
        200, json=[{"sha": sha, "commit": {"message": "perf: faster fee rounding"}}]
    )
    gh.get(repo_path("/contents/.shipyard/policy.yaml"), params={"ref": "main"}).respond(
        200, text=(KIT / "templates" / "policy.yaml").read_text()
    )
    gh.get(repo_path("/contents/.shipyard/labels.yml"), params={"ref": "main"}).respond(
        200, text=(KIT / "templates" / "labels.yml").read_text()
    )
    gh.get(repo_path("/actions/workflows")).respond(200, json={"workflows": []})  # no CI workflows configured
