"""Regressions from the code review of the webhook and dashboard phases: PR statuses, closed PRs, the
trace, workflow `types`, the sign-in throttle and the request body limit."""

from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest
import yaml
from review_scenarios import review_submit
import test_dashboard_api
from test_dashboard_api import WRITE, merges, queued, sign_in
from test_supervisor import OLD
from triage_scenarios import submit

import shipyard.api.auth as auth_module
from conftest import repo_path, sample
from shipyard.api.auth import MAX_FAILURES, Auth, LockedOut, hash_password
from shipyard.api.limits import BodyLimit
from shipyard.audit import reader as reader_module
from shipyard.github.workflows import pr_expects_ci
from shipyard.graph.store import Store

dash = test_dashboard_api.dash  # the fixture


def closed_event() -> dict:
    payload = sample("pull_request.opened.json")
    payload["action"] = "closed"
    return payload


def statuses(s) -> list[str]:
    return [p["status"] for p in s.client.get("/api/prs").json()]


# --- not ready yet is not "Blocked" -----------------------------------------------------------------

def test_a_pr_waiting_for_ci_is_not_counted_as_blocked(dash):
    s = dash()
    sign_in(s)
    s.world.ci(OLD, None)  # still running
    s.review_llm.responses = [review_submit()]
    s.opened()
    assert statuses(s) == ["Waiting"]
    assert s.client.get("/api/overview").json()["counts"]["blocked"] == 0


def test_failed_ci_is_still_blocked(dash):
    s = dash()
    sign_in(s)
    s.review_llm.responses = [review_submit(), review_submit()]
    s.triage_llm.responses = [submit(category="code_bug", confidence=0.9, root_cause="x", evidence=["y"])]
    s.opened()
    s.ci("failure")
    assert statuses(s) == ["Blocked"]


# --- closed pull requests ---------------------------------------------------------------------------

def test_closing_a_pr_withdraws_its_approval_and_reopening_queues_a_new_one(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    calls = len(s.review_llm.requests) + len(s.triage_llm.requests)
    writes = len(s.world.writes)

    s.world.state = "closed"
    assert s.send("pull_request", closed_event()).status_code == 202
    approvals = s.client.get("/api/approvals").json()
    assert approvals["pending"] == []
    assert [(a["id"], a["state"]) for a in approvals["resolved"]] == [(pending["id"], "withdrawn")]
    assert "closed" in approvals["resolved"][0]["decision_reason"]
    assert statuses(s) == ["Closed"]
    # no model call, and one write: the summary no longer asks for an approval
    assert len(s.review_llm.requests) + len(s.triage_llm.requests) == calls
    (write,) = s.world.writes[writes:]
    assert "/comments" in write.url.path and "closed without merging" in json.loads(write.content)["body"]

    s.world.state = "open"
    reopened = sample("pull_request.opened.json")
    reopened["action"] = "reopened"
    s.send("pull_request", reopened)
    (again,) = s.client.get("/api/approvals").json()["pending"]
    assert again["id"] != pending["id"] and merges(s) == []


# --- the trace --------------------------------------------------------------------------------------

def test_the_trace_keeps_the_newest_rows(dash, monkeypatch):
    s = dash()
    sign_in(s)
    queued(s)
    everything = [e["id"] for e in s.client.get("/api/prs/9").json()["timeline"]]
    monkeypatch.setattr(reader_module, "ACTIVITY_LIMIT", 3)
    assert [e["id"] for e in s.client.get("/api/prs/9").json()["timeline"]] == everything[-3:]


@pytest.mark.parametrize("decision_sha, review, expected", [
    ("a", None, False),  # flagged commit a, clean head b
    ("b", None, True),
    ("a", {"result": {"injection": {"suspected": True}}}, True),  # red CI: no MERGE-INJECTION decision
])
def test_injection_is_reported_for_the_current_head_only(decision_sha, review, expected):
    decisions = [{"head_sha": decision_sha, "rule_id": "MERGE-INJECTION", "labels": []}]
    assert reader_module.AuditReader._injection("b", decisions, review) is expected


# --- workflow types ---------------------------------------------------------------------------------

@pytest.mark.parametrize("actions, expected", [
    (None, True),  # nothing known about the head
    ({"opened"}, True),
    ({"synchronize"}, False),  # a push never starts an `opened`-only workflow
    ({"synchronize", "ready_for_review"}, True),  # the draft's pushes were ignored: can't narrow
])
def test_an_opened_only_workflow_is_not_waited_for_after_a_push(reader, gh, actions, expected):
    gh.get(repo_path("/actions/workflows")).mock(return_value=httpx.Response(200, json={"workflows": [
        {"id": 1, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active"}]}))
    text = "on:\n  pull_request:\n    types: [opened]\njobs: {}\n"
    assert yaml.safe_load(text)
    gh.get(repo_path("/contents/.github/workflows/ci.yml")).mock(return_value=httpx.Response(200, text=text))
    assert pr_expects_ci(reader, head_sha="abc", base_ref="main", files=["a.py"], head_actions=actions) is expected


def test_cli_runs_do_not_count_as_head_actions(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.record_event("cli-pr9-abc-1", "o/r", 9, "pull_request", "opened", "abc")
    store.record_event("d2", "o/r", 9, "pull_request", "synchronize", "abc")
    assert store.head_actions("o/r", 9, "abc") == {"synchronize"}
    store.close()


# --- sign-in throttle -------------------------------------------------------------------------------

def test_parallel_sign_ins_cannot_exceed_the_limit(monkeypatch):
    checked = []
    release = threading.Event()

    def slow_verify(password, stored):
        checked.append(password)
        release.wait(5)
        return False

    monkeypatch.setattr(auth_module, "verify_password", slow_verify)
    auth = Auth(users={"lead": "unused"})
    refused = []

    def attempt():
        try:
            auth.sign_in("lead", "guess", "127.0.0.1")
        except LockedOut:
            refused.append(1)

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for t in threads:
        t.start()
    release.set()
    for t in threads:
        t.join(10)
    assert len(checked) == MAX_FAILURES and len(refused) == 20 - MAX_FAILURES


def test_the_limit_across_all_names_and_no_shared_lockout_for_loopback():
    now = [0.0]
    auth = Auth(users={"lead": hash_password("correct horse battery")}, clock=lambda: now[0])
    for i in range(5):
        assert auth.sign_in(f"name{i}", "guess", "127.0.0.1") is None
    assert auth.sign_in("lead", "correct horse battery", "127.0.0.1")  # other users aren't locked out
    for i in range(5, auth_module.MAX_FAILURES_TOTAL):
        assert auth.sign_in(f"name{i}", "guess", "127.0.0.1") is None
    with pytest.raises(LockedOut):
        auth.sign_in("lead", "correct horse battery", "127.0.0.1")
    now[0] += auth_module.LOCKOUT + 1
    assert auth.sign_in("lead", "correct horse battery", "127.0.0.1")
    assert list(auth.failures) in ([], ["user:lead", "all"])


# --- request bodies ---------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/webhooks/github", "/api/auth/login"])
def test_a_chunked_body_is_cut_off_at_the_limit(path):
    received, sent, reached = [], [], []

    async def app(scope, receive, send):
        reached.append(True)

    async def receive():
        received.append(1)
        return {"type": "http.request", "body": b"x" * 40, "more_body": True}  # never ends

    async def send(message):
        sent.append(message)

    limited = BodyLimit(app, max_bytes=100, prefixes={"/api/": 50})
    asyncio.run(limited({"type": "http", "path": path, "headers": []}, receive, send))
    assert sent[0]["status"] == 413 and not reached
    assert len(received) == (2 if path.startswith("/api/") else 3)


def test_an_oversized_sign_in_body_is_refused(dash):
    s = dash()
    response = s.client.post("/api/auth/login", content=iter([b"x" * 40_000, b"x" * 40_000]), headers=WRITE)
    assert response.status_code == 413
