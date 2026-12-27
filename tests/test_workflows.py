"""Does a PR get CI? Parsing workflow triggers (shipyard/github/workflows.py)."""

from __future__ import annotations

import httpx
import pytest
import yaml

from conftest import repo_path
from shipyard.github.workflows import pr_expects_ci, triggers_on_pr

FILES = ["app/fees.py", "tests/test_fees.py"]


def wf(text: str):
    return yaml.safe_load(text)  # like reader.get_yaml: a bare `on:` key becomes True


@pytest.mark.parametrize("text, expected", [
    ("on: pull_request", True),
    ("on: [push, pull_request]", True),
    ("on: push", False),  # head branch in a fork: its pushes don't run here
    ("on:\n  pull_request_target:", True),
    ("on:\n  pull_request:\n    branches: [main]", True),
    ("on:\n  pull_request:\n    branches: ['release/**']", False),
    ("on:\n  pull_request:\n    branches-ignore: [main]", False),
    ("on:\n  pull_request:\n    branches: ['*', '!main']", False),
    ("on:\n  pull_request:\n    paths: ['app/**']", True),
    ("on:\n  pull_request:\n    paths: ['docs/**']", False),
    ("on:\n  pull_request:\n    paths: ['*.py']", False),  # `*` does not cross `/`
    ("on:\n  pull_request:\n    paths-ignore: ['**.md']", True),
    ("on:\n  pull_request:\n    paths-ignore: ['app/**', 'tests/**']", False),
    ("on:\n  pull_request:\n    types: [labeled]", False),
    ("on:\n  pull_request:\n    types: [opened, synchronize]", True),
    ("on:\n  workflow_dispatch:", False),
    ("just: text", False),
])
def test_triggers_on_pr(text, expected):
    assert triggers_on_pr(wf(text), "main", FILES) is expected


@pytest.mark.parametrize("text, expected", [
    ("on: push", True),
    ("on: [push]", True),
    ("on:\n  push:", True),
    ("on:\n  push:\n    branches: [main]", False),
    ("on:\n  push:\n    branches: ['fix/**']", True),
    ("on:\n  push:\n    branches-ignore: ['fix/**']", False),
    ("on:\n  push:\n    tags: ['v*']", False),
    ("on:\n  push:\n    paths: ['docs/**']", False),
    ("on:\n  push:\n    paths: ['app/**']", True),
])
def test_push_triggers_count_for_a_head_branch_in_this_repository(text, expected):
    assert triggers_on_pr(wf(text), "main", FILES, head_ref="fix/fees", push_files=FILES) is expected


def test_push_paths_use_the_head_commits_files_not_the_whole_pr():
    on_app = wf("on:\n  push:\n    paths: ['app/**']")
    # the PR touched app/ in an earlier push; the head commit only touches the README
    assert not triggers_on_pr(on_app, "main", FILES, head_ref="fix/fees", push_files=["README.md"])
    assert triggers_on_pr(on_app, "main", FILES, head_ref="fix/fees", push_files=None)  # unknown: counts


@pytest.mark.parametrize("pattern, path, expected", [
    ("**/*.py", "setup.py", True),  # `**/` also matches no directory
    ("**/*.py", "app/fees.py", True),
    ("app/**/x.py", "app/x.py", True),
    ("app/**/x.py", "app/a/b/x.py", True),
    ("app/**", "app/a/b.py", True),
    ("app/*", "app/a/b.py", False),
])
def test_glob(pattern, path, expected):
    assert triggers_on_pr(wf(f"on:\n  pull_request:\n    paths: ['{pattern}']"), "main", [path]) is expected


@pytest.mark.parametrize("pattern", ["app/[abc].py", "app/{a,b}.py", "app/a+.py"])
def test_patterns_shipyard_cannot_evaluate_count_as_running(pattern):
    assert triggers_on_pr(wf(f"on:\n  pull_request:\n    paths: ['{pattern}']"), "main", FILES)
    assert triggers_on_pr(wf(f"on:\n  pull_request:\n    paths-ignore: ['{pattern}']"), "main", FILES)


def test_an_incomplete_file_list_never_rules_a_paths_filter_out():
    assert triggers_on_pr(wf("on:\n  pull_request:\n    paths: ['docs/**']"), "main", None)


def test_only_active_workflows_count_and_github_errors_assume_ci(reader, gh):
    workflows = gh.get(repo_path("/actions/workflows")).respond(200, json={"workflows": [
        {"path": ".github/workflows/off.yml", "state": "disabled_manually"},
        {"path": ".github/workflows/ci.yml", "state": "active"}]})
    gh.get(repo_path("/contents/.github/workflows/ci.yml"), params={"ref": "abc"}).respond(
        200, text="on: pull_request\n")
    gh.get(repo_path("/contents/.github/workflows/off.yml"), params={"ref": "abc"}).respond(
        200, text="on: pull_request\n")
    gh.get(repo_path("/contents/.github/workflows/ci.yml"), params={"ref": "main"}).respond(
        200, text="on: pull_request\n")
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES) is True
    workflows.mock(return_value=httpx.Response(200, json={"workflows": [
        {"id": 1, "path": ".github/workflows/off.yml", "state": "disabled_manually"},
        {"id": 2, "path": ".github/workflows/ci.yml", "state": "active"}]}))
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES,
                         ran={2: {"pull_request"}}) is False  # already ran for that event
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES,
                         ran={2: {"push"}}) is True  # its pull_request run is still coming
    workflows.mock(return_value=httpx.Response(500, json={"message": "boom"}))
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES) is True


@pytest.mark.parametrize("pattern, path, expected", [
    ("**/*.ya?ml", "ci/a.yaml", True),  # `?`: zero or one of the preceding character
    ("**/*.ya?ml", "ci/a.yml", True),
    ("**/*.ya?ml", "ci/a.yaXml", False),
])
def test_question_mark(pattern, path, expected):
    assert triggers_on_pr(wf(f"on:\n  pull_request:\n    paths: ['{pattern}']"), "main", [path]) is expected


def test_a_backslash_pattern_counts_as_running():
    assert triggers_on_pr(wf("on:\n  pull_request:\n    paths: ['docs/\\\\*.md']"), "main", ["docs/a.md"])


def active(gh, *texts_by_ref):
    gh.get(repo_path("/actions/workflows")).respond(200, json={"workflows": [
        {"id": 1, "path": ".github/workflows/ci.yml", "state": "active"}]})
    for ref, text in texts_by_ref:
        gh.get(repo_path("/contents/.github/workflows/ci.yml"), params={"ref": ref}).respond(200, text=text)


def test_a_skip_token_in_the_head_commit_starts_no_push_or_pull_request_run(reader, gh):
    active(gh, ("abc", "on: [push, pull_request]\n"), ("main", "on: [push, pull_request]\n"))
    assert not pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES, head_ref="fix/fees",
                             head_message="docs: typo [skip ci]")
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES, head_ref="fix/fees",
                         head_message="docs: typo")


def test_pull_request_target_is_decided_by_the_base_branchs_copy(reader, gh):
    active(gh, ("abc", "on: pull_request_target\n"), ("main", "on: push\n"))  # the PR adds the trigger
    assert not pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES)
    active(gh, ("abc", "on: push\n"), ("main", "on: pull_request_target\n"))
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES)


def test_any_error_assumes_ci(reader, gh):
    gh.get(repo_path("/actions/workflows")).respond(200, text="<html>proxy</html>")  # not JSON
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=FILES)
