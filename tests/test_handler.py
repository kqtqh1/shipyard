
from conftest import SAMPLES, SHA, mock_pr, pull_json, repo_path, sample
from shipyard.handler import handle_event

RUN_ID = 9876543210


def mock_failed_run(gh, others=()):
    run = {"id": RUN_ID, "name": "CI", "workflow_id": 1, "event": "pull_request", "status": "completed",
           "conclusion": "failure", "run_attempt": 1, "head_sha": SHA}
    gh.get(repo_path(f"/actions/runs/{RUN_ID}/attempts/1")).respond(200, json=run)
    gh.get(repo_path("/actions/runs"), params={"head_sha": SHA}).respond(
        200, json={"workflow_runs": [run, *others]})
    gh.get(repo_path(f"/actions/runs/{RUN_ID}/attempts/1/jobs")).respond(
        200,
        json={"jobs": [
            {"id": 11, "name": "lint", "conclusion": "success", "steps": []},
            {"id": 12, "name": "test", "conclusion": "failure", "html_url": "https://github.com/x/job/12",
             "steps": [
                 {"number": 1, "name": "Set up job", "conclusion": "success"},
                 {"number": 5, "name": "Post job cleanup", "conclusion": "failure"},
                 {"number": 4, "name": "Run tests", "conclusion": "failure"},
             ]},
        ]},
    )
    gh.get(repo_path("/actions/jobs/12/logs")).respond(200, text=(SAMPLES / "job_log.code_bug.txt").read_text())


def run(payload, event_name, settings, reader, **kwargs):
    return handle_event(event_name, payload, "delivery-1", settings=settings, reader=reader, **kwargs)


def test_workflow_run_failure_gathers_failed_job_step_and_log(settings, reader, gh):
    mock_pr(gh)
    mock_failed_run(gh)
    result = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader)

    assert result.status == "processed"
    ctx = result.context
    assert (ctx.pr.number, ctx.pr.head_sha, ctx.stale) == (3, SHA, False)
    assert ctx.pr.files[0].filename == "app/fees.py"
    assert ctx.pr.commits[0].message == "perf: faster fee rounding"
    assert ctx.pr.diff.startswith("diff --git")
    (ci_run,) = ctx.ci_runs
    (job,) = ci_run.failed_jobs
    assert (job.name, job.failed_step, job.failed_step_number) == ("test", "Run tests", 4)
    assert "FAILED tests/test_fees.py::test_credit_card_mdr_rounds_half_up" in job.log
    assert ctx.policy["merge"]["large_pr_lines"] == 400
    assert any(label["name"] == "prompt-injection-suspected" for label in ctx.labels)
    assert ctx.dry_run is True


def test_only_get_requests_besides_token_mint(settings, reader, gh):
    mock_pr(gh)
    mock_failed_run(gh)
    run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader)
    writes = [c.request for c in gh.calls if c.request.method != "GET"]
    assert [w.url.path for w in writes] == ["/app/installations/12345678/access_tokens"]


def test_workflow_run_without_pr_is_resolved_by_head_sha(settings, reader, gh):
    payload = sample("workflow_run.completed.failure.json")
    payload["workflow_run"]["pull_requests"] = []
    gh.get(repo_path(f"/commits/{SHA}/pulls")).respond(200, json=[pull_json(3)])
    mock_pr(gh)
    mock_failed_run(gh)
    result = run(payload, "workflow_run", settings, reader)
    assert result.context.event.pr_number == 3


def test_workflow_run_without_any_open_pr_is_ignored(settings, reader, gh):
    payload = sample("workflow_run.completed.failure.json")
    payload["workflow_run"]["pull_requests"] = []
    gh.get(repo_path(f"/commits/{SHA}/pulls")).respond(200, json=[])
    gh.get(repo_path("/pulls"), params={"state": "open"}).respond(200, json=[])
    result = run(payload, "workflow_run", settings, reader)
    assert result.status == "ignored" and "no open pull request" in result.reason


def test_pull_request_event_for_old_commit_is_marked_stale(settings, reader, gh):
    payload = sample("pull_request.synchronize.json")  # head 2222..., PR number 9
    mock_pr(gh, number=9, sha="4" * 40)
    gh.get(repo_path("/actions/runs"), params={"head_sha": "2" * 40}).respond(
        200, json={"workflow_runs": [{"id": 1, "name": "CI", "status": "completed", "conclusion": "success"}]}
    )
    ctx = run(payload, "pull_request", settings, reader).context
    assert ctx.stale is True
    assert ctx.event.before_sha == "0" * 40
    assert ctx.ci_runs[0].failed_jobs == []


def test_missing_policy_on_main_is_reported_as_none(settings, reader, gh):
    mock_pr(gh, number=9, sha="0" * 40)
    gh.get(repo_path("/contents/.shipyard/policy.yaml"), params={"ref": "main"}).respond(404, json={})
    gh.get(repo_path("/actions/runs"), params={"head_sha": "0" * 40}).respond(200, json={"workflow_runs": []})
    ctx = run(sample("pull_request.opened.json"), "pull_request", settings, reader).context
    assert ctx.policy is None


def test_ignored_event_makes_no_github_calls(settings, reader, gh):
    payload = sample("pull_request.opened.json")
    payload["pull_request"]["draft"] = True
    assert run(payload, "pull_request", settings, reader).status == "ignored"
    assert gh.calls.call_count == 0


def test_live_mode_gathers_context_without_writing(settings, reader, gh):
    """handle_event itself never writes: in live mode too, writes belong to the supervisor's executor."""
    mock_pr(gh, number=9, sha="0" * 40)
    gh.get(repo_path("/actions/runs"), params={"head_sha": "0" * 40}).respond(200, json={"workflow_runs": []})
    result = run(sample("pull_request.opened.json"), "pull_request", settings, reader, dry_run=False)
    assert result.status == "processed" and result.context.dry_run is False
    assert all(call.request.method == "GET" or call.request.url.path.endswith("/access_tokens")
               for call in gh.calls)


def test_draft_pr_reached_through_workflow_run_is_ignored(settings, reader, gh):
    mock_pr(gh, draft=True)
    result = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader)
    assert result.status == "ignored" and result.reason == "draft pull request"


def test_ci_event_lists_every_run_on_the_sha_but_fetches_jobs_only_for_its_own(settings, reader, gh):
    mock_pr(gh)
    mock_failed_run(gh, others=[{"id": 55, "name": "Docker", "workflow_id": 2, "status": "completed",
                                 "conclusion": "failure", "run_attempt": 1, "head_sha": SHA}])
    ctx = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader).context
    assert [(r.id, r.name, len(r.failed_jobs)) for r in ctx.ci_runs] == [(RUN_ID, "CI", 1), (55, "Docker", 0)]
    assert not any("/actions/runs/55/" in str(c.request.url) for c in gh.calls)
