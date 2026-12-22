"""Live integration tests against the real GitHub API. Read-only.

Skipped unless run explicitly with a configured GitHub App:

    SHIPYARD_LIVE_PR=12 pytest -m live

Uses the variables in `.env` (GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY_PATH, SHIPYARD_TARGET_REPO, ...).
"""

import os

import pytest
from dotenv import load_dotenv

from shipyard.cli import build_reader, cmd_run
from shipyard.config import ConfigError, load_settings

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def live():
    load_dotenv(override=False)
    if not os.environ.get("SHIPYARD_LIVE_PR"):
        pytest.skip("set SHIPYARD_LIVE_PR to an open PR number in the target repo")
    try:
        settings = load_settings()
    except ConfigError as exc:
        pytest.skip(f"GitHub App not configured: {exc}")
    return settings, build_reader(settings), int(os.environ["SHIPYARD_LIVE_PR"])


def test_live_token_is_read_only_and_scoped_to_target_repo(live):
    settings, reader, _ = live
    auth = reader._auth
    auth.token(force_refresh=True)
    assert auth.granted_permissions and set(auth.granted_permissions.values()) == {"read"}
    assert auth.granted_repositories == [settings.target_repo.lower()]


def test_live_policy_and_labels_on_main(live):
    _, reader, _ = live
    policy = reader.get_yaml(".shipyard/policy.yaml")
    labels = reader.get_yaml(".shipyard/labels.yml")
    assert policy and len(policy["merge"]["protected_paths"]) >= 4
    assert {"prompt-injection-suspected", "protected-path"} <= {label["name"] for label in labels}


def test_live_run_pr_dry_run(live):
    settings, reader, pr = live

    class Args:
        pass

    args = Args()
    args.pr = pr
    result = cmd_run(args, settings, reader)
    assert result.status == "processed"
    ctx = result.context
    assert ctx.pr.files and ctx.pr.commits
    assert ctx.pr.head_sha == ctx.event.head_sha
    for run in ctx.ci_runs:
        for job in run.failed_jobs:
            assert job.failed_step is not None
