import pytest
from pydantic import ValidationError

from conftest import REPO, SAMPLES, sample
from shipyard.events import Ignored, NormalizedEvent, infer_event_name, load_event_file, normalize


def norm(event_name, payload, **kwargs):
    kwargs.setdefault("target_repo", REPO)
    return normalize(event_name, payload, "delivery-1", **kwargs)


def test_pull_request_opened_fixture():
    event = norm("pull_request", sample("pull_request.opened.json"))
    assert event == NormalizedEvent(
        delivery_id="delivery-1",
        kind="pull_request",
        action="opened",
        repo=REPO,
        pr_number=9,
        head_sha="0" * 40,
        sender="YOUR_USER",
        installation_id=12345678,
    )


def test_pull_request_synchronize_fixture_records_stale_sha():
    event = norm("pull_request", sample("pull_request.synchronize.json"))
    assert event.action == "synchronize"
    assert event.head_sha == "2" * 40
    assert event.before_sha == "0" * 40


def test_workflow_run_failure_fixture():
    event = norm("workflow_run", sample("workflow_run.completed.failure.json"))
    assert (event.kind, event.pr_number, event.head_sha) == ("workflow_run", 3, "3" * 40)
    assert (event.run_id, event.run_attempt, event.conclusion) == (9876543210, 1, "failure")


def test_workflow_run_without_pr_reference_leaves_pr_unresolved():
    payload = sample("workflow_run.completed.failure.json")
    payload["workflow_run"]["pull_requests"] = []
    assert norm("workflow_run", payload).pr_number is None


@pytest.mark.parametrize("name", sorted(p.name for p in SAMPLES.glob("*.json")))
def test_every_kit_sample_loads_and_normalizes(name):
    event_name, payload = load_event_file(SAMPLES / name)
    assert isinstance(norm(event_name, payload), NormalizedEvent)


def test_ignores_draft_pull_request():
    payload = sample("pull_request.opened.json")
    payload["pull_request"]["draft"] = True
    assert norm("pull_request", payload) == Ignored("draft pull request")


def test_ignores_unhandled_actions():
    payload = sample("pull_request.opened.json") | {"action": "labeled"}
    assert isinstance(norm("pull_request", payload), Ignored)
    run = sample("workflow_run.completed.failure.json") | {"action": "requested"}
    assert isinstance(norm("workflow_run", run), Ignored)


def test_ignores_own_bot_but_not_other_bots():
    payload = sample("pull_request.opened.json")
    payload["sender"] = {"login": "shipyard-test[bot]", "type": "Bot"}
    assert norm("pull_request", payload, bot_login="shipyard-test[bot]") == Ignored("event caused by Shipyard itself")
    payload["sender"] = {"login": "dependabot[bot]", "type": "Bot"}
    assert isinstance(norm("pull_request", payload, bot_login="shipyard-test[bot]"), NormalizedEvent)


def test_ignores_other_repositories():
    result = norm("pull_request", sample("pull_request.opened.json"), target_repo="someone/else")
    assert isinstance(result, Ignored) and "not the configured target" in result.reason


def test_unsupported_event_type():
    assert isinstance(norm("push", {}), Ignored)


def test_malformed_sha_is_rejected():
    payload = sample("workflow_run.completed.failure.json")
    payload["workflow_run"]["head_sha"] = "../../etc/passwd"
    with pytest.raises(ValidationError):
        norm("workflow_run", payload)


def test_infer_event_name():
    assert infer_event_name(sample("workflow_run.completed.failure.json")) == "workflow_run"
    assert infer_event_name(sample("pull_request.opened.json")) == "pull_request"
    assert infer_event_name({"zen": "hi"}) is None


def test_workflow_run_pr_from_another_repository_is_not_trusted():
    payload = sample("workflow_run.completed.failure.json")
    fork_pr = {"number": 3, "base": {"ref": "main", "repo": {"url": "https://api.github.com/repos/fork/your-repo"}}}
    own_pr = {"number": 8, "base": {"ref": "main", "repo": {"url": f"https://api.github.com/repos/{REPO}"}}}
    payload["workflow_run"]["pull_requests"] = [fork_pr]
    assert norm("workflow_run", payload).pr_number is None  # falls back to the head-SHA lookup
    payload["workflow_run"]["pull_requests"] = [fork_pr, own_pr]
    assert norm("workflow_run", payload).pr_number == 8
