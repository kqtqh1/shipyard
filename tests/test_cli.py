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
    assert cli.main(["run", "--pr", "3", "--dry-run", "--no-review"], reader=reader, completion=llm) == 0
    out = capsys.readouterr().out
    model = load_models_config().model_for("ci_triage")
    assert f"triage of job 'lint': lint (0.90) via {model}, 0 tool calls, 1350 tokens" in out
    assert "lint rules: F401, E711 (fix: ruff check --fix .)" in out
    assert "proposed add_labels [ci_triage]: ci:lint" in out and "proposed post_comment [ci_triage]: comment" in out
    assert "supervisor: record -> triage -> decide -> gate -> policy -> summarize -> execute" in out
    assert "summary comment:\n    | <!-- shipyard:summary -->" in out
    assert "proposed update_summary_comment [supervisor]" in out
    assert "requests above were logged, not sent" in out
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
    llm = ScriptedLLM(submit(**LINT_ANSWER))
    assert cli.main(["run", "--pr", "3", "--json", "--no-review"], reader=reader, completion=llm) == 0
    result = json.loads(capsys.readouterr().out)
    (triage,) = result["context"]["outcome"]["triage"]
    assert triage["category"] == "lint" and triage["trace"][0]["total_tokens"] == 1350
    assert result["status"] == "processed"
    assert result["context"]["dry_run"] is True
    assert result["delivery_id"].startswith(f"cli-pr3-{SHA[:12]}-")
    assert result["context"]["outcome"]["summary"].startswith("<!-- shipyard:summary -->")
    assert result["context"]["event"]["kind"] == "pull_request"


def test_no_triage_makes_no_llm_calls(env, reader, gh, pr_with_failed_ci, capsys):
    llm = ScriptedLLM()
    assert cli.main(["run", "--pr", "3", "--no-triage", "--no-review"], reader=reader, completion=llm) == 0
    assert llm.requests == [] and "triage of job" not in capsys.readouterr().out


def test_llm_failure_is_reported_not_fatal(env, reader, gh, pr_with_failed_ci, capsys):
    llm = ScriptedLLM(ConnectionError("down"), ConnectionError("down"))
    assert cli.main(["run", "--pr", "3"], reader=reader, completion=llm) == 0
    out = capsys.readouterr().out
    assert "unknown (0.00, not acted on)" in out and "LLM call failed: ConnectionError: down" in out
    assert "review of 333333333333: comment" in out and "not reviewed: app/fees.py (failed" in out


# --- PR review ------------------------------------------------------------------------------

def test_review_runs_after_triage_and_gets_the_code_bug_handoff(env, reader, gh, capsys):
    from review_scenarios import review_submit

    mock_pr(gh)
    gh.get(repo_path("/actions/runs"), params={"head_sha": SHA}).respond(
        200, json={"workflow_runs": [{"id": 8, "name": "CI", "status": "completed", "conclusion": "failure",
                                      "run_attempt": 1}]})
    gh.get(repo_path("/actions/runs/8/attempts/1/jobs")).respond(
        200, json={"jobs": [{"id": 80, "name": "test", "conclusion": "failure",
                             "steps": [{"number": 4, "name": "Run tests", "conclusion": "failure"}]}]})
    gh.get(repo_path("/actions/jobs/80/logs")).respond(
        200, text="FAILED tests/test_fees.py::test_fee - assert 235 == 236\n1 failed, 9 passed\n")

    bug = {"file": "app/fees.py", "line": 10, "code": "    return int(amount * rate)", "severity": "high",
           "category": "correctness", "title": "int() truncates fees", "explanation": "int() drops the fraction."}
    triage = submit(category="code_bug", confidence=0.9, root_cause="fee truncated", evidence=["assert 235 == 236"],
                    suspected_file="app/fees.py", suspected_line=10, suggested_fix="round half up")
    llm = ScriptedLLM(triage, review_submit([bug]))
    assert cli.main(["run", "--pr", "3"], reader=reader, completion=llm) == 0
    out = capsys.readouterr().out
    model = load_models_config().model_for("pr_review")
    assert llm.requests[1]["model"] == model
    assert "<untrusted_ci_handoff>" in llm.requests[1]["messages"][1]["content"]
    assert f"review of 333333333333: request_changes via {model}" in out
    assert "[high/correctness] app/fees.py:10 int() truncates fees (inline)" in out
    assert "proposed submit_review [pr_review]: REQUEST_CHANGES on 333333333333 with 1 inline comment(s)" in out
    assert [c.request.method for c in gh.calls if c.request.method != "GET"] == ["POST"]  # token mint only


def test_json_and_summary_mask_secrets_found_in_the_pr(env, reader, gh, capsys):
    from review_scenarios import review_submit

    secret = "Zq81mWk2Lp0Rt7Vx"  # no provider pattern: only the scanner's quoted-assignment rule finds it
    patch = f'@@ -0,0 +1,2 @@\n+import os\n+DB_PASSWORD = "{secret}"'
    mock_pr(gh, files=[{"filename": "app/db.py", "status": "added", "additions": 2, "deletions": 0, "patch": patch}])
    gh.get(repo_path("/actions/runs"), params={"head_sha": SHA}).respond(200, json={"workflow_runs": []})
    for flag in ("--json", "--fresh"):  # --fresh: the second run reviews again instead of reusing the result
        llm = ScriptedLLM(review_submit())
        assert cli.main(["run", "--pr", "3", "--no-triage", flag], reader=reader, completion=llm) == 0
        out = capsys.readouterr().out
        assert secret not in out and secret not in json.dumps(llm.requests)
        if flag == "--json":
            assert 'DB_PASSWORD = \\"Zq81…Vx\\"' in out  # the patch inside the JSON output
    assert "[critical/security] app/db.py:2" in out and "[secret scanner]" in out


def test_second_run_reuses_stored_results_and_db_is_local(env, reader, gh, pr_with_failed_ci, capsys, tmp_path):
    from review_scenarios import review_submit

    llm = ScriptedLLM(submit(**LINT_ANSWER), review_submit())
    assert cli.main(["run", "--pr", "3"], reader=reader, completion=llm) == 0
    capsys.readouterr()
    assert cli.main(["run", "--pr", "3"], reader=reader, completion=llm) == 0
    out = capsys.readouterr().out
    assert len(llm.requests) == 2  # the second run made no model call
    assert "review of 333333333333: approve (stored revision 1, not re-run; use --fresh to re-run)" in out
    assert (tmp_path / "data" / "shipyard.db").exists()  # cwd is the temp dir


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


def test_run_shows_policy_decisions_and_the_logged_requests(env, reader, gh, pr_with_failed_ci, capsys):
    llm = ScriptedLLM(submit(**LINT_ANSWER))
    assert cli.main(["run", "--pr", "3", "--dry-run", "--no-review"], reader=reader, completion=llm) == 0
    out = capsys.readouterr().out
    assert "policy, merge of 333333333333: BLOCK (MERGE-STALE-SHA)" in out  # no review yet
    assert f"executor: add_labels ALLOW/LABELS-KNOWN -> dry_run: would POST /repos/{REPO}/issues/3/labels" in out
    assert f"executor: update_summary_comment ALLOW/COMMENT-FILTERED -> dry_run: would POST /repos/{REPO}/issues/3/comments" in out
    assert "| Policy | `policy.yaml` from main; merge rule `MERGE-STALE-SHA` (BLOCK) |" in out


def _queued(db, sha: str) -> int:
    from shipyard.graph.store import Store

    store = Store(db)
    key = f"{REPO}#3@{sha}:merge:r1"
    store.add_proposal(key, REPO, 3, sha, "supervisor", "merge", {"sha": sha})
    approval, _ = store.queue_approval(key, REPO, 3, sha, rule_id="MERGE-T1-DEFAULT", reasons=["outside allowed_paths"])
    store.close()
    return approval


def test_approvals_lists_the_queue_and_reject_records_who_and_why(env, reader, tmp_path, capsys):
    db = str(tmp_path / "s.db")
    approval = _queued(db, "a" * 40)
    assert cli.main(["approvals", "--db", db], reader=reader) == 0
    assert f"#{approval} PR #3 merge of aaaaaaaaaaaa [dry_run] pending (MERGE-T1-DEFAULT" in capsys.readouterr().out
    assert cli.main(["reject", str(approval), "--by", "lead", "--reason", "wait for QA", "--db", db],
                    reader=reader) == 0
    assert "rejected by lead: wait for QA" in capsys.readouterr().out
    assert cli.main(["approvals", "--all", "--db", db], reader=reader) == 0
    out = capsys.readouterr().out
    assert "rejected" in out and "decided by lead" in out and "reason: wait for QA" in out


def test_approve_refuses_a_stale_approval_and_sends_nothing(env, reader, gh, pr_with_failed_ci, tmp_path, capsys):
    db = str(tmp_path / "s.db")
    approval = _queued(db, "a" * 40)  # queued for an older commit; the PR head is now SHA
    assert cli.main(["approve", str(approval), "--by", "lead", "--db", db], reader=reader) == 1
    assert "refused" in capsys.readouterr().out
    assert not [c for c in gh.calls if c.request.method in ("PUT", "PATCH")]
