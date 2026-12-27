import pytest

from conftest import SAMPLES, SHA, mock_pr, pull_json, repo_path, sample
from shipyard.handler import handle_event

RUN_ID = 9876543210


def mock_failed_run(gh):
    gh.get(repo_path(f"/actions/runs/{RUN_ID}/attempts/1")).respond(
        200,
        json={"id": RUN_ID, "name": "CI", "event": "pull_request", "status": "completed",
              "conclusion": "failure", "run_attempt": 1, "head_sha": SHA},
    )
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


def test_live_mode_is_refused(settings, reader, gh):
    with pytest.raises(ValueError, match="dry_run"):
        run(sample("pull_request.opened.json"), "pull_request", settings, reader, dry_run=False)
    assert gh.calls.call_count == 0


# --- CI triage integration ------------------------------------------------------------------

def scripted_triage(*responses):
    from triage_scenarios import ScriptedLLM

    from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
    from shipyard.llm import TriageLimits

    llm = ScriptedLLM(*responses)
    return llm, lambda reader: CITriageAgent(TriageDeps(completion=llm, model="test/model",
                                                        limits=TriageLimits(), reader=reader))


def test_failed_job_is_triaged_and_only_reads_github(settings, reader, gh):
    from triage_scenarios import submit

    mock_pr(gh)
    mock_failed_run(gh)
    llm, make = scripted_triage(submit(
        category="code_bug", confidence=0.9, root_cause="rounding truncates", suggested_fix="round half up",
        evidence=["E       assert 235 == 236"], suspected_file="app/fees.py", suspected_line=10))
    ctx = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader,
              triage=make(reader)).context
    (result,) = ctx.triage
    assert (result.failing_job, result.failing_step, result.category) == ("test", "Run tests", "code_bug")
    assert result.handoff.file == "app/fees.py"
    assert [a.action for a in result.proposed_actions] == ["add_labels", "post_comment"]
    assert [c.request.method for c in gh.calls if c.request.method != "GET"] == ["POST"]  # token mint only


def test_draft_pr_reached_through_workflow_run_is_ignored(settings, reader, gh):
    mock_pr(gh, draft=True)
    result = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader)
    assert result.status == "ignored" and result.reason == "draft pull request"


def test_run_that_failed_before_any_job_is_triaged_without_llm(settings, reader, gh):
    mock_pr(gh)
    gh.get(repo_path(f"/actions/runs/{RUN_ID}/attempts/1")).respond(
        200, json={"id": RUN_ID, "name": "CI", "status": "completed", "conclusion": "startup_failure",
                   "run_attempt": 1})
    gh.get(repo_path(f"/actions/runs/{RUN_ID}/attempts/1/jobs")).respond(200, json={"jobs": []})
    llm, make = scripted_triage()
    ctx = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader,
              triage=make(reader)).context
    (result,) = ctx.triage
    assert result.category == "unknown" and llm.requests == []
    assert [a.labels for a in result.proposed_actions] == [["needs-human-triage"]]


def test_stale_workflow_run_is_not_triaged(settings, reader, gh):
    mock_pr(gh, sha="4" * 40)  # the PR moved past the commit the failed run tested
    mock_failed_run(gh)
    llm, make = scripted_triage()
    ctx = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader,
              triage=make(reader)).context
    assert ctx.stale is True and ctx.triage == [] and llm.requests == []


# --- PR review integration ------------------------------------------------------------------

def scripted_review(*responses):
    from review_scenarios import ScriptedLLM

    from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
    from shipyard.llm import ReviewLimits

    llm = ScriptedLLM(*responses)
    return llm, PRReviewAgent(ReviewDeps(completion=llm, model="test/model", limits=ReviewLimits()))


OPENED_SHA = "0" * 40  # head of the kit's pull_request.opened.json (PR 9)


def mock_opened_pr(gh, **kwargs):
    mock_pr(gh, number=9, sha=kwargs.pop("sha", OPENED_SHA), **kwargs)
    gh.get(repo_path("/actions/runs"), params={"head_sha": OPENED_SHA}).respond(200, json={"workflow_runs": []})


def bot_review(sha=OPENED_SHA, login="shipyard-test[bot]"):
    return {"id": 1, "user": {"login": login}, "commit_id": sha, "state": "COMMENTED",
            "body": f"<!-- shipyard:review sha={sha} -->\n### Shipyard review: comment"}


def test_pull_request_event_is_reviewed_once_with_only_reads(settings, reader, gh):
    from review_scenarios import review_submit

    mock_opened_pr(gh)
    llm, agent = scripted_review(review_submit())
    ctx = run(sample("pull_request.opened.json"), "pull_request", settings, reader, review=agent).context
    assert ctx.review.head_sha == OPENED_SHA and ctx.review.payload.commit_id == OPENED_SHA and len(llm.requests) == 1
    assert [c.request.method for c in gh.calls if c.request.method != "GET"] == ["POST"]  # token mint only


def test_commit_this_app_already_reviewed_is_skipped(settings, reader, gh):
    mock_opened_pr(gh, reviews=[bot_review()])
    llm, agent = scripted_review()
    ctx = run(sample("pull_request.opened.json"), "pull_request", settings, reader, review=agent).context
    assert ctx.review is None and ctx.review_skipped == "this App already reviewed 0000000" and llm.requests == []


@pytest.mark.parametrize("existing", [
    bot_review(login="someone"),  # a marker in another user's review must not suppress ours
    bot_review(sha="4" * 40),  # an older commit was reviewed, not this one
])
def test_other_reviews_do_not_count(settings, reader, gh, existing):
    from review_scenarios import review_submit

    mock_opened_pr(gh, reviews=[existing])
    llm, agent = scripted_review(review_submit())
    ctx = run(sample("pull_request.opened.json"), "pull_request", settings, reader, review=agent).context
    assert ctx.review is not None and ctx.review_skipped is None


def test_ci_events_and_stale_events_are_not_reviewed(settings, reader, gh):
    mock_pr(gh)
    mock_failed_run(gh)
    llm, agent = scripted_review()
    ctx = run(sample("workflow_run.completed.failure.json"), "workflow_run", settings, reader, review=agent).context
    assert ctx.review is None and ctx.review_skipped.startswith("reviews run on pull_request events")
    assert llm.requests == []


def test_stale_pull_request_event_is_not_reviewed(settings, reader, gh):
    mock_opened_pr(gh, sha="4" * 40)
    llm, agent = scripted_review()
    ctx = run(sample("pull_request.opened.json"), "pull_request", settings, reader, review=agent).context
    assert ctx.review is None and "no longer the PR head" in ctx.review_skipped and llm.requests == []
