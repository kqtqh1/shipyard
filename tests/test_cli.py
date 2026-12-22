import json

import pytest

from conftest import REPO, SHA, mock_pr, repo_path
from shipyard import cli


@pytest.fixture
def env(monkeypatch, tmp_path, private_pem):
    """Isolated environment: no real .env is read (cwd is a temp dir) and no real key is used."""
    key = tmp_path / "app.pem"
    key.write_text(private_pem)
    monkeypatch.chdir(tmp_path)
    for name in ("GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_SLUG", "GITHUB_API_URL", "SHIPYARD_DEFAULT_BRANCH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_APP_ID", "424242")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(key))
    monkeypatch.setenv("SHIPYARD_TARGET_REPO", REPO)


@pytest.fixture
def pr_with_failed_ci(gh):
    mock_pr(gh)
    gh.get(repo_path("/actions/runs"), params={"head_sha": SHA}).respond(
        200,
        json={"workflow_runs": [
            {"id": 7, "name": "CI", "status": "completed", "conclusion": "failure", "run_attempt": 2},
        ]},
    )
    gh.get(repo_path("/actions/runs/7/attempts/2/jobs")).respond(
        200,
        json={"jobs": [{"id": 70, "name": "lint", "conclusion": "failure",
                        "steps": [{"number": 3, "name": "Ruff", "conclusion": "failure"}]}]},
    )
    gh.get(repo_path("/actions/jobs/70/logs")).respond(200, text="F401 unused import\nE711 comparison\n")


def test_run_pr_dry_run_prints_summary_and_only_reads(env, reader, gh, pr_with_failed_ci, capsys):
    assert cli.main(["run", "--pr", "3", "--dry-run"], reader=reader) == 0
    out = capsys.readouterr().out
    assert "[dry-run] PR #3 'perf: faster fee rounding'" in out
    assert "modified  app/fees.py (+1/-1)" in out
    assert "failed job 'lint', first failed step 'Ruff' (2 log lines)" in out
    assert "policy.yaml on default branch: loaded" in out
    assert "no GitHub writes were made" in out
    assert {c.request.method for c in gh.calls} == {"GET", "POST"}
    assert [c.request.url.path for c in gh.calls if c.request.method == "POST"] == [
        "/app/installations/12345678/access_tokens"
    ]


def test_dry_run_is_the_default(env, reader, gh, pr_with_failed_ci, capsys):
    assert cli.main(["run", "--pr", "3", "--json"], reader=reader) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "processed"
    assert result["context"]["dry_run"] is True
    assert result["delivery_id"] == f"cli-pr3-{SHA[:12]}"
    assert result["context"]["event"]["kind"] == "pull_request"


def test_missing_configuration_exits_2(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY_PATH", "SHIPYARD_TARGET_REPO"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["run", "--pr", "3"]) == 2
    assert "GITHUB_APP_ID" in capsys.readouterr().err


def test_github_error_exits_1(env, reader, gh):
    gh.get(repo_path("/pulls/99")).respond(404, json={"message": "Not Found"})
    assert cli.main(["run", "--pr", "99", "--dry-run"], reader=reader) == 1


def test_pr_flag_is_required():
    with pytest.raises(SystemExit):
        cli.main(["run"])
