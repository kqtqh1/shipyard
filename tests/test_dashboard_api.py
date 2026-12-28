"""The dashboard API (shipyard/api/dashboard.py) end to end: sign-in, reads, and approving or rejecting
a queued merge through the same server, worker and executor as the webhook, against mocked GitHub.

Merges reach the mocked GitHub only through `World.writes`, so "nothing was merged" is checked there.
"""

from __future__ import annotations

import json
import sqlite3
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from review_scenarios import FAKE_KEY, review_submit
from test_supervisor import BUG, NEW, OLD, World
from test_webhook_server import SECRET, Server
from triage_scenarios import ScriptedLLM

from conftest import API, sample
from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.api.app import create_app
from shipyard.api.auth import COOKIE, Auth, hash_password, parse_users, verify_password
from shipyard.api.dashboard import DashboardConfig
from shipyard.api.worker import Worker, WorkerConfig
from shipyard.events.recorder import EventRecorder
from shipyard.llm import ReviewLimits, TriageLimits
from shipyard.runtime import state_lock

PASSWORD = "correct horse battery"
WRITE = {"X-Shipyard-Request": "1"}
HASHED = hash_password(PASSWORD)


@pytest.fixture
def dash(settings, reader, gh, tmp_path):
    world = World(gh, remember_writes=True)
    opened: list[TestClient] = []

    def build(mode: str = "live", users: dict | None = None) -> Server:
        cfg = settings.model_copy(update={"webhook_secret": SecretStr(SECRET)})
        triage_llm, review_llm = ScriptedLLM(), ScriptedLLM()
        agents = (CITriageAgent(TriageDeps(completion=triage_llm, model="test/triage", limits=TriageLimits(),
                                           reader=reader)),
                  PRReviewAgent(ReviewDeps(completion=review_llm, model="test/review", limits=ReviewLimits())))
        recorder = EventRecorder(tmp_path / "recorded", tmp_path / "raw")
        db = str(tmp_path / f"{mode}.db")
        http = httpx.Client(base_url=API)
        worker = Worker(WorkerConfig(settings=cfg, mode=mode, db=db, recorder=recorder, outputs_dir=None,
                                     make_reader=lambda: reader, make_agents=lambda _r: agents, retry_delays=(0, 0),
                                     http=http, sleep=lambda _s: None))
        auth = Auth(users={"lead": HASHED, "dev": HASHED} if users is None else users)
        app = create_app(cfg, worker=worker, db=db, recorder=recorder, mode=mode,
                         dashboard=DashboardConfig(auth=auth, make_reader=lambda: reader, http=http))
        client = TestClient(app)
        client.__enter__()
        opened.append(client)
        return Server(client=client, world=world, worker=worker, db=db, tmp=tmp_path,
                      triage_llm=triage_llm, review_llm=review_llm)

    build.world = world
    yield build
    for client in opened:
        client.__exit__(None, None, None)


def sign_in(s: Server, user: str = "lead") -> None:
    response = s.client.post("/api/auth/login", json={"username": user, "password": PASSWORD}, headers=WRITE)
    assert response.status_code == 200, response.text


def queued(s: Server) -> dict:
    """R5: an approved review and green CI on PR 9 queue a Tier 1 merge for a human."""
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    s.opened()
    (pending,) = s.client.get("/api/approvals").json()["pending"]
    return pending


def merges(s: Server) -> list[dict]:
    return s.writes("/merge")


# --- sign-in ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("method, path", [
    ("GET", "/api/auth/me"), ("GET", "/api/overview"), ("GET", "/api/prs"), ("GET", "/api/prs/9"),
    ("GET", "/api/approvals"), ("GET", "/api/activity"), ("GET", "/api/policy"),
    ("POST", "/api/approvals/1/approve"), ("POST", "/api/approvals/1/reject"),
])
def test_every_route_needs_a_session(dash, method, path):
    s = dash()
    response = s.client.request(method, path, headers=WRITE, json={"reason": "x"})
    assert response.status_code == 401
    s.client.cookies.set(COOKIE, "forged-token")
    assert s.client.request(method, path, headers=WRITE, json={"reason": "x"}).status_code == 401


def test_sign_in_sets_a_strict_http_only_cookie_and_sign_out_ends_the_session(dash):
    s = dash()
    response = s.client.post("/api/auth/login", json={"username": "lead", "password": PASSWORD}, headers=WRITE)
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert s.client.get("/api/auth/me").json() == {"user": "lead", "repo": "YOUR_USER/your-repo", "mode": "live",
                                                    "default_branch": "main"}
    token = s.client.cookies.get(COOKIE)
    s.client.post("/api/auth/logout")
    s.client.cookies.set(COOKIE, token)
    assert s.client.get("/api/auth/me").status_code == 401


def test_wrong_passwords_are_refused_then_throttled(dash):
    s = dash()
    for _ in range(5):
        bad = s.client.post("/api/auth/login", json={"username": "lead", "password": "nope"}, headers=WRITE)
        assert bad.status_code == 401
    right = s.client.post("/api/auth/login", json={"username": "lead", "password": PASSWORD}, headers=WRITE)
    assert right.status_code == 429


def test_sign_in_needs_the_request_header_and_configured_users(dash):
    s = dash()
    assert s.client.post("/api/auth/login", json={"username": "lead", "password": PASSWORD}).status_code == 403
    nobody = dash(users={})
    response = nobody.client.post("/api/auth/login", json={"username": "lead", "password": PASSWORD}, headers=WRITE)
    assert response.status_code == 503


def test_password_hashes():
    assert verify_password(PASSWORD, HASHED) and not verify_password("other", HASHED)
    assert hash_password(PASSWORD) != HASHED  # salted
    assert parse_users(f"lead:{HASHED}, bad name:{HASHED},nohash:plain") == {"lead": HASHED}
    assert not verify_password(PASSWORD, "garbage")


def test_hash_password_command_prints_only_the_hash(capsys):
    from argparse import Namespace

    from shipyard.cli import cmd_hash_password

    answers = iter([PASSWORD, PASSWORD])
    assert cmd_hash_password(Namespace(name="lead"), prompt=lambda _p: next(answers)) == 0
    out = capsys.readouterr().out
    assert PASSWORD not in out
    users = parse_users(out.strip().split("=", 1)[1])
    assert verify_password(PASSWORD, users["lead"])
    short = iter(["short", "short"])
    assert cmd_hash_password(Namespace(name="lead"), prompt=lambda _p: next(short)) == 2


# --- approving and rejecting -------------------------------------------------------------------------

def test_approve_merges_the_reviewed_sha_as_the_signed_in_user(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    assert pending["head_sha"] == OLD and pending["rule_id"] == "MERGE-T1-DEFAULT"
    response = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE, json={"by": "mallory"})
    assert response.json()["status"] == "merged"
    assert merges(s) == [{"sha": OLD, "merge_method": "squash"}]
    (done,) = s.client.get("/api/approvals").json()["resolved"]
    assert (done["state"], done["decided_by"]) == ("executed", "lead")  # the session's user, not the body's
    human = s.client.get("/api/activity?kind=human").json()
    assert [(a["action"], a["outcome"], a["actor"], a["head_sha"]) for a in human] == [("approve", "merged", "lead", OLD)]
    again = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE)
    assert again.json()["status"] == "refused" and len(merges(s)) == 1


def test_approve_needs_the_request_header(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    assert s.client.post(f"/api/approvals/{pending['id']}/approve").status_code == 403
    assert merges(s) == []


def test_an_approval_is_refused_when_the_pr_moved(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    s.world.head = NEW  # pushed after the merge was queued
    result = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE).json()
    assert result["status"] == "refused" and "moved" in result["reason"]
    assert merges(s) == []


def test_an_approval_is_refused_when_ci_changed(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    s.world.ci(OLD, "failure", attempt=2)  # someone re-ran CI and it failed
    result = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE).json()
    assert result["status"] == "refused" and merges(s) == []


def test_an_approval_never_overrides_a_protected_path(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    s.world.policy_text = s.world.policy_text.replace("protected_paths:", "protected_paths:\n    - app/**", 1)
    result = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE).json()
    assert (result["status"], result["rule_id"]) == ("refused", "MERGE-T2-PROTECTED-PATH")
    assert merges(s) == []
    (refused,) = s.client.get("/api/approvals").json()["resolved"]
    assert refused["state"] == "refused"


def test_reject_needs_a_reason_and_records_who_and_why(dash):
    s = dash()
    sign_in(s, "dev")
    pending = queued(s)
    assert s.client.post(f"/api/approvals/{pending['id']}/reject", headers=WRITE, json={"reason": "  "}).status_code == 400
    result = s.client.post(f"/api/approvals/{pending['id']}/reject", headers=WRITE,
                           json={"reason": "wait for QA", "by": "mallory"}).json()
    assert result["status"] == "rejected"
    (done,) = s.client.get("/api/approvals").json()["resolved"]
    assert (done["state"], done["decided_by"], done["decision_reason"]) == ("rejected", "dev", "wait for QA")
    assert s.client.get("/api/prs/9").json()["status"] == "Rejected"
    assert merges(s) == []


def test_a_busy_state_file_answers_409_and_does_nothing(dash):
    s = dash()
    sign_in(s)
    pending = queued(s)
    held, release = threading.Event(), threading.Event()

    def worker_busy():
        with state_lock(s.db):
            held.set()
            release.wait(30)

    thread = threading.Thread(target=worker_busy)
    thread.start()
    held.wait(5)
    try:
        import shipyard.api.dashboard as dashboard

        old, dashboard.APPROVE_WAIT = dashboard.APPROVE_WAIT, 0.2
        try:
            response = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE)
        finally:
            dashboard.APPROVE_WAIT = old
    finally:
        release.set()
        thread.join()
    assert response.status_code == 409
    assert s.client.get("/api/approvals").json()["pending"][0]["id"] == pending["id"] and merges(s) == []


def test_a_dry_run_server_approves_in_dry_run(dash):
    s = dash(mode="dry_run")
    sign_in(s)
    pending = queued(s)
    result = s.client.post(f"/api/approvals/{pending['id']}/approve", headers=WRITE).json()
    assert result["status"] == "dry_run" and s.world.writes == []
    assert s.client.get("/api/prs/9").json()["status"] == "Would merge"


# --- reads ------------------------------------------------------------------------------------------

def test_overview_prs_and_trace(dash):
    s = dash()
    sign_in(s)
    queued(s)
    overview = s.client.get("/api/overview").json()
    assert overview["counts"] == {"pull_requests": 1, "awaiting_approval": 1, "ci_failures": 0, "blocked": 0}
    (pr,) = s.client.get("/api/prs").json()
    assert (pr["number"], pr["title"], pr["head_sha"], pr["ci"], pr["review"], pr["status"]) == (
        9, "perf: faster fee rounding", OLD, "success", "approve", "Needs approval")
    trace = s.client.get("/api/prs/9").json()
    assert trace["review_detail"]["verdict"] == "approve"
    assert any(r["role"] == "pr_review" and r["output"] for r in trace["agent_runs"])
    kinds = {e["kind"] for e in trace["timeline"]}
    assert {"webhook", "agent", "policy", "execution"} <= kinds
    assert all(e["pr"] in (9, None) for e in trace["timeline"])
    assert s.client.get("/api/prs/404").status_code == 404


def test_activity_filters_by_kind(dash):
    s = dash()
    sign_in(s)
    queued(s)
    everything = s.client.get("/api/activity").json()
    assert [e["id"] for e in everything] == sorted((e["id"] for e in everything), reverse=True)
    policy = s.client.get("/api/activity?kind=policy").json()
    assert policy and {e["kind"] for e in policy} == {"policy"}
    assert s.client.get("/api/activity?kind=nope").status_code == 400
    older = s.client.get(f"/api/activity?before={everything[0]['id']}&limit=2").json()
    assert len(older) == 2 and older[0]["id"] < everything[0]["id"]


def test_policy_view_is_read_from_the_default_branch(dash):
    s = dash()
    sign_in(s)
    policy = s.client.get("/api/policy").json()
    assert policy["source"] == "main:.shipyard/policy.yaml" and policy["problem"] is None
    assert policy["text"] == s.world.policy_text
    assert [r["rule_id"] for r in policy["merge_rules"]][:2] == ["MERGE-STALE-SHA", "MERGE-CI-NOT-GREEN"]
    s.world.policy_found = False
    assert s.client.get("/api/policy").json()["problem"]


def test_no_response_carries_a_secret(dash):
    """R2: a key in the diff, in the review's finding, and planted raw in the audit log."""
    s = dash()
    sign_in(s)
    patch = f'@@ -0,0 +1,2 @@\n+import httpx\n+API_KEY = "{FAKE_KEY}"'
    s.world.files = [{"filename": "app/partner.py", "status": "added", "additions": 2, "deletions": 0, "patch": patch}]
    finding = {**BUG, "file": "app/partner.py", "line": 2, "code": f'API_KEY = "{FAKE_KEY}"', "severity": "critical",
               "category": "security", "title": "hardcoded key", "explanation": f"{FAKE_KEY} is committed"}
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit([finding])]
    s.opened()
    conn = sqlite3.connect(s.db)  # a row that skipped the store's masking: the API masks it anyway
    conn.execute("INSERT INTO audit_log (at, kind, action, pr, detail) VALUES ('t', 'agent', 'x', 9, ?)",
                 (json.dumps({"leak": FAKE_KEY}),))
    conn.commit()
    conn.close()
    for path in ("/api/overview", "/api/prs", "/api/prs/9", "/api/approvals", "/api/activity"):
        body = s.client.get(path).text
        assert FAKE_KEY not in body, path
    assert "critical" in s.client.get("/api/prs/9").text


def test_the_webhook_still_needs_its_signature_not_a_session(dash):
    s = dash()
    response = s.client.post("/webhooks/github", content=b"{}", headers={"X-GitHub-Event": "ping"})
    assert response.status_code == 401
    ok = s.post("pull_request", sample("pull_request.opened.json"))
    assert ok.status_code == 202
    assert s.worker.wait_idle(30)
