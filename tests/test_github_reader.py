import httpx
import pytest

from conftest import API, REPO, SHA, TOKEN, pull_json, repo_path
from shipyard.github import GitHubError, GitHubNotFound, GitHubPermissionError, GitHubRateLimited


def test_requests_use_installation_token_and_only_get(reader, gh):
    gh.get(repo_path("/pulls/3")).respond(200, json=pull_json())
    assert reader.get_pull(3)["head"]["sha"] == SHA
    request = gh.calls.last.request
    assert request.method == "GET"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["User-Agent"] == "shipyard"


def test_pagination_follows_link_header(reader, gh):
    page2 = f"{API}/repositories/99/pulls/3/files?per_page=100&page=2"
    gh.get(repo_path("/pulls/3/files")).respond(
        200, json=[{"filename": "a.py"}], headers={"Link": f'<{page2}>; rel="next"'}
    )
    gh.get(page2).respond(200, json=[{"filename": "b.py"}])
    assert [f["filename"] for f in reader.list_pull_files(3)] == ["a.py", "b.py"]


def test_pagination_into_object_key(reader, gh):
    gh.get(repo_path("/actions/runs"), params={"head_sha": SHA}).respond(
        200, json={"total_count": 1, "workflow_runs": [{"id": 1}]}
    )
    assert reader.list_workflow_runs(SHA) == [{"id": 1}]


def test_link_to_another_host_is_refused(reader, gh):
    gh.get(repo_path("/pulls/3/files")).respond(
        200, json=[], headers={"Link": '<https://evil.example/x?page=2>; rel="next"'}
    )
    with pytest.raises(GitHubError, match="another host"):
        reader.list_pull_files(3)


def test_large_diff_returns_none(reader, gh):
    gh.get(repo_path("/pulls/3")).respond(406, json={"message": "diff too large"})
    assert reader.get_pull_diff(3) is None


def test_rate_limit_is_retried_after_wait(reader, gh):
    route = gh.get(repo_path("/pulls/3"))
    route.side_effect = [
        httpx.Response(429, headers={"retry-after": "1"}, json={"message": "secondary rate limit"}),
        httpx.Response(200, json=pull_json()),
    ]
    assert reader.get_pull(3)["number"] == 3
    assert route.call_count == 2


def test_rate_limit_that_persists_raises(reader, gh):
    gh.get(repo_path("/pulls/3")).respond(403, headers={"retry-after": "1"}, json={"message": "rate limit"})
    with pytest.raises(GitHubRateLimited):
        reader.get_pull(3)


def test_plain_403_is_a_permission_error_and_not_retried(reader, gh):
    route = gh.get(repo_path("/pulls/3")).respond(403, json={"message": "Resource not accessible by integration"})
    with pytest.raises(GitHubPermissionError, match="not accessible"):
        reader.get_pull(3)
    assert route.call_count == 1


def test_401_refreshes_token_once(reader, gh):
    route = gh.get(repo_path("/pulls/3"))
    route.side_effect = [httpx.Response(401, json={"message": "Bad credentials"}), httpx.Response(200, json=pull_json())]
    assert reader.get_pull(3)["number"] == 3
    assert gh.routes[0].call_count == 2  # token minted, then minted again after the 401


def test_missing_pr_raises_not_found(reader, gh):
    gh.get(repo_path("/pulls/404")).respond(404, json={"message": "Not Found"})
    with pytest.raises(GitHubNotFound):
        reader.get_pull(404)


def test_find_pulls_for_sha_filters_to_open_matching_head(reader, gh):
    gh.get(repo_path(f"/commits/{SHA}/pulls")).respond(
        200, json=[pull_json(3), pull_json(4, state="closed"), pull_json(5, sha="4" * 40)]
    )
    assert [p["number"] for p in reader.find_pulls_for_sha(SHA)] == [3]


def test_find_pulls_for_sha_falls_back_to_open_pulls(reader, gh):
    gh.get(repo_path(f"/commits/{SHA}/pulls")).respond(200, json=[])
    gh.get(repo_path("/pulls"), params={"state": "open"}).respond(200, json=[pull_json(7)])
    assert [p["number"] for p in reader.find_pulls_for_sha(SHA)] == [7]


def test_jobs_steps_and_log_redirect_without_auth(reader, gh):
    gh.get(repo_path("/actions/runs/9/attempts/1/jobs")).respond(
        200, json={"jobs": [{"id": 5, "name": "test", "steps": [{"number": 4, "conclusion": "failure"}]}]}
    )
    gh.get(repo_path("/actions/jobs/5/logs")).respond(302, headers={"location": "https://blob.example/log"})
    blob = gh.get("https://blob.example/log").respond(200, text="##[error]boom\n")
    assert reader.list_run_jobs(9, 1)[0]["steps"][0]["conclusion"] == "failure"
    assert reader.get_job_log(5) == "##[error]boom\n"
    assert "Authorization" not in blob.calls.last.request.headers


def test_expired_log_returns_none(reader, gh):
    gh.get(repo_path("/actions/jobs/5/logs")).respond(410, json={"message": "Gone"})
    assert reader.get_job_log(5) is None


def test_policy_and_missing_file_from_default_branch(reader, gh):
    gh.get(repo_path("/contents/.shipyard/policy.yaml"), params={"ref": "main"}).respond(
        200, text="version: 1\nmerge: {large_pr_lines: 400}\n"
    )
    gh.get(repo_path("/contents/.shipyard/labels.yml"), params={"ref": "main"}).respond(404, json={})
    assert reader.get_yaml(".shipyard/policy.yaml")["merge"]["large_pr_lines"] == 400
    assert reader.get_yaml(".shipyard/labels.yml") is None


def test_invalid_yaml_raises(reader, gh):
    gh.get(repo_path("/contents/.shipyard/policy.yaml"), params={"ref": "main"}).respond(200, text="a: [")
    with pytest.raises(GitHubError, match="not valid YAML"):
        reader.get_yaml(".shipyard/policy.yaml")


def test_reader_is_bound_to_target_repo(reader):
    assert reader.repo == REPO
