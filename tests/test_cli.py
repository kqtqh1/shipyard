import json

import pytest
from triage_scenarios import ScriptedLLM, submit

from conftest import REPO, SHA, mock_pr, repo_path
from shipyard import cli
from shipyard.llm import load_models_config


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


LINT_ANSWER = dict(category="lint", confidence=0.9, root_cause="ruff found F401 and E711",
                   evidence=["F401 unused import"], lint_rules=["F401", "E711"], fix_command="ruff check --fix .",
                   suggested_fix="remove the import")


def test_run_pr_dry_run_prints_summary_and_only_reads(env, reader, gh, pr_with_failed_ci, capsys):
    llm = ScriptedLLM(submit(**LINT_ANSWER))
    assert cli.main(["run", "--pr", "3", "--dry-run"], reader=reader, completion=llm) == 0
    out = capsys.readouterr().out
    model = load_models_config().model_for("ci_triage")
    assert f"triage of job 'lint': lint (0.90) via {model}, 0 tool calls, 1350 tokens" in out
    assert "lint rules: F401, E711 (fix: ruff check --fix .)" in out
    assert "proposed add_labels: ci:lint" in out and "proposed post_comment: comment" in out
    assert "actions above are proposals only" in out
    assert llm.requests[0]["model"] == model  # from config/models.yaml
    assert llm.requests[0]["thinking"] == {"type": "disabled"}  # model_params from config/models.yaml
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
    assert cli.main(["run", "--pr", "3", "--json"], reader=reader, completion=ScriptedLLM(submit(**LINT_ANSWER))) == 0
    result = json.loads(capsys.readouterr().out)
    (triage,) = result["context"]["triage"]
    assert triage["category"] == "lint" and triage["trace"][0]["total_tokens"] == 1350
    assert result["status"] == "processed"
    assert result["context"]["dry_run"] is True
    assert result["delivery_id"] == f"cli-pr3-{SHA[:12]}"
    assert result["context"]["event"]["kind"] == "pull_request"


def test_no_triage_makes_no_llm_calls(env, reader, gh, pr_with_failed_ci, capsys):
    llm = ScriptedLLM()
    assert cli.main(["run", "--pr", "3", "--no-triage"], reader=reader, completion=llm) == 0
    assert llm.requests == [] and "triage of job" not in capsys.readouterr().out


def test_llm_failure_is_reported_not_fatal(env, reader, gh, pr_with_failed_ci, capsys):
    assert cli.main(["run", "--pr", "3"], reader=reader, completion=ScriptedLLM(ConnectionError("down"))) == 0
    out = capsys.readouterr().out
    assert "unknown (0.00, not acted on)" in out and "LLM call failed: ConnectionError: down" in out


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


def test_model_override_from_environment_brings_its_own_params(monkeypatch):
    from shipyard.llm import load_models_config
    monkeypatch.setenv("SHIPYARD_MODEL_CI_TRIAGE", "groq/openai/gpt-oss-120b")
    config = load_models_config()
    model = config.model_for("ci_triage")
    assert model == "groq/openai/gpt-oss-120b"
    assert "thinking" not in config.params_for(model)  # Anthropic-only option never reaches Groq
    assert config.params_for("some/unlisted-model") == {}
