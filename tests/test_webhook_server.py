"""The webhook server end to end: signed delivery -> record -> worker -> handle_event -> supervisor -> executor.

GitHub is test_supervisor's mocked PR 9 (World), which remembers the comments and reviews Shipyard posts,
so "one sticky summary" and "one review per commit" are checked against what GitHub would show. Models are
scripted. Most cases run the executor live against that mock: `World.writes` is what reached "GitHub".
"""

from __future__ import annotations

import json
import os
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from review_scenarios import review_submit
from test_supervisor import BUG, CODE_BUG, OLD, World
from triage_scenarios import ScriptedLLM, submit

import shipyard.graph.supervisor as supervisor_module
from conftest import API, sample
from shipyard.actions import build_executor
from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.api.app import create_app
from shipyard.api.worker import Worker, WorkerConfig
from shipyard.events.normalize import normalize
from shipyard.events.recorder import EventRecorder, load_recording
from shipyard.github.webhook import sign
from shipyard.graph.store import Store
from shipyard.graph.summary import SUMMARY_MARKER
from shipyard.llm import ReviewLimits, TriageLimits

SECRET = "whsec-test-6f1c2a9e04b7d3"
REPO = "YOUR_USER/your-repo"
BOT = "shipyard-test[bot]"
FLAKY = dict(category="flaky_test", confidence=0.9, root_cause="timing-dependent assert",
             evidence=["FAILED tests/test_fees.py::test_fee - assert 235 == 236"], suspected_file="tests/test_fees.py",
             suspected_line=3, failing_test="tests/test_fees.py::test_fee", suggested_fix="mock the clock")


@dataclass
class Server:
    client: TestClient
    world: World
    worker: Worker
    db: str
    tmp: Path
    triage_llm: ScriptedLLM
    review_llm: ScriptedLLM

    def post(self, event: str, payload: dict, delivery: str | None = None, body: bytes | None = None):
        body = body if body is not None else json.dumps(payload).encode()
        return self.client.post("/webhooks/github", content=body, headers={
            "X-GitHub-Event": event, "X-GitHub-Delivery": delivery or str(uuid.uuid4()),
            "X-Hub-Signature-256": sign(SECRET.encode(), body), "Content-Type": "application/json"})

    def send(self, event: str, payload: dict, delivery: str | None = None):
        response = self.post(event, payload, delivery)
        assert self.worker.wait_idle(30), "the worker did not finish"
        return response

    def opened(self, delivery: str | None = None):
        return self.send("pull_request", sample("pull_request.opened.json"), delivery)

    def ci(self, conclusion: str | None, attempt: int = 1, sender: str | None = None, delivery: str | None = None):
        payload = self.world.ci(OLD, conclusion, attempt=attempt)
        if sender:
            payload["sender"] = {"login": sender, "type": "Bot"}
        return self.send("workflow_run", payload, delivery)

    def delivery(self, delivery_id: str) -> dict:
        store = Store(self.db)
        try:
            return store.delivery(delivery_id)
        finally:
            store.close()

    def writes(self, suffix: str) -> list[dict]:
        return [json.loads(r.content) if r.content else {} for r in self.world.writes if r.url.path.endswith(suffix)]

    def summaries(self) -> list[dict]:
        return [c for c in self.world.comments if SUMMARY_MARKER in c["body"]]


@pytest.fixture
def make_server(settings, reader, gh, tmp_path):
    world = World(gh, remember_writes=True)
    opened: list[TestClient] = []

    def build(mode: str = "live", *, worker: object = None, start: bool = True) -> Server:
        cfg_settings = settings.model_copy(update={"webhook_secret": SecretStr(SECRET)})
        triage_llm, review_llm = ScriptedLLM(), ScriptedLLM()
        agents = (CITriageAgent(TriageDeps(completion=triage_llm, model="test/triage", limits=TriageLimits(),
                                           reader=reader)),
                  PRReviewAgent(ReviewDeps(completion=review_llm, model="test/review", limits=ReviewLimits())))
        recorder = EventRecorder(tmp_path / "recorded", tmp_path / "raw")
        db = str(tmp_path / f"{mode}.db")
        real = Worker(WorkerConfig(settings=cfg_settings, mode=mode, db=db, recorder=recorder,
                                   outputs_dir=tmp_path / "outputs", make_reader=lambda: reader,
                                   make_agents=lambda _r: agents, retry_delays=(0, 0),
                                   http=httpx.Client(base_url=API), sleep=lambda _s: None))
        app = create_app(cfg_settings, worker=worker or real, db=db, recorder=recorder, mode=mode)
        client = TestClient(app)
        if start:
            client.__enter__()
            opened.append(client)
        return Server(client=client, world=world, worker=worker or real, db=db, tmp=tmp_path,
                      triage_llm=triage_llm, review_llm=review_llm)

    build.world = world
    yield build
    for client in opened:
        client.__exit__(None, None, None)


# --- delivery handling --------------------------------------------------------------------------------

def test_a_delivery_is_processed_in_the_background_and_recorded(make_server):
    s = make_server()
    s.review_llm.responses = [review_submit()]
    delivery = str(uuid.uuid4())
    assert s.opened(delivery).status_code == 202
    row = s.delivery(delivery)
    assert row["status"] == "done" and row["pr"] == 9 and row["attempts"] == 1
    assert len(s.summaries()) == 1  # live: the one summary comment
    recorded = load_recording(s.tmp / "recorded" / f"{delivery}.json")
    assert recorded.event == "pull_request" and recorded.delivery_id == delivery
    raw = s.tmp / "raw" / f"{delivery}.json"
    assert stat.S_IMODE(os.stat(raw).st_mode) == 0o600 and stat.S_IMODE(os.stat(raw.parent).st_mode) == 0o700
    output = s.tmp / "outputs" / f"{delivery}.json"
    assert stat.S_IMODE(os.stat(output).st_mode) == 0o600
    assert json.loads(output.read_text())["context"]["outcome"]["route"][0] == "record"


def test_a_redelivered_webhook_writes_nothing_twice(make_server):
    s = make_server()
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    writes = len(s.world.writes)
    assert writes and len(s.writes("/reviews")) == 1
    again = s.opened(delivery)  # GitHub's "Redeliver" keeps the delivery GUID
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert len(s.world.writes) == writes
    s.opened()  # the same event under a new delivery ID: the idempotency keys hold
    assert len(s.writes("/reviews")) == 1 and len(s.summaries()) == 1 and len(s.writes("/comments")) == 1
    assert s.review_llm.requests and len(s.review_llm.requests) == 1  # the stored review was reused


def test_a_failed_delivery_is_processed_again_when_redelivered(make_server):
    s = make_server()
    s.world.gh.get(f"/repos/{REPO}/pulls/9/commits").respond(500, json={"message": "boom"})  # replaces World's route
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    assert s.delivery(delivery)["status"] == "failed"
    s.world.gh.get(f"/repos/{REPO}/pulls/9/commits").respond(200, json=[
        {"sha": OLD, "commit": {"message": "perf: faster fee rounding"}}])
    s.review_llm.responses = [review_submit()]
    response = s.opened(delivery)
    assert response.status_code == 202 and response.json()["redelivery"] is True
    assert s.delivery(delivery)["status"] == "done"


def test_a_closed_event_that_crashed_updates_the_summary_when_redelivered(make_server, settings, reader, monkeypatch):
    """PR #10 on groundwork: merged after an approval, then its `closed` delivery failed after it was recorded."""
    s = make_server()
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    s.opened()
    assert "Approve or reject the merge" in s.summaries()[0]["body"]
    store = Store(s.db)
    executor = build_executor(settings, store, reader, dry_run=False, http=httpx.Client(base_url=API))
    assert executor.approve(store.approvals(REPO)[0]["id"], "lead").status == "merged"
    s.world.state = "closed"
    payload = sample("pull_request.opened.json")
    payload["action"] = "closed"
    payload["pull_request"].update(state="closed", merged=True)

    delivery = str(uuid.uuid4())
    with monkeypatch.context() as m:
        m.setattr(supervisor_module, "render_summary", lambda **_: 1 / 0)
        s.send("pull_request", payload, delivery)
    assert s.delivery(delivery)["status"] == "failed"
    writes, decisions = len(s.world.writes), store.decisions(REPO, 9)

    assert s.send("pull_request", payload, delivery).json()["redelivery"] is True
    assert s.delivery(delivery)["status"] == "done"
    (summary,) = s.summaries()  # the same comment, edited
    assert "| Merge | **merged** |" in summary["body"] and "Nothing: this PR is merged." in summary["body"]
    assert "merge rule `MERGE-T1-DEFAULT`" in summary["body"] and "Approve or reject" not in summary["body"]
    assert len(s.world.writes) == writes + 1 and len(s.review_llm.requests) == 1
    assert [d for d in store.decisions(REPO, 9) if d["action"] == "merge"] == [d for d in decisions if d["action"] == "merge"]

    again = s.send("pull_request", payload, delivery)
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert len(s.world.writes) == writes + 1
    store.close()


def test_unfinished_deliveries_are_picked_up_after_a_restart(make_server):
    class Down:  # the server stopped before its worker got to the delivery
        submitted: list = []

        def start(self):
            pass

        def stop(self):
            pass

        def submit(self, delivery_id):
            self.submitted.append(delivery_id)

    down = make_server(worker=Down())
    delivery = str(uuid.uuid4())
    assert down.post("pull_request", sample("pull_request.opened.json"), delivery).status_code == 202
    assert down.delivery(delivery)["status"] == "received"
    down.client.__exit__(None, None, None)

    s = make_server()  # same state file and raw folder: the new worker resumes it at startup
    s.review_llm.responses = [review_submit()]
    assert s.worker.wait_idle(30)
    assert s.delivery(delivery)["status"] == "done" and len(s.summaries()) == 1


def test_drafts_and_shipyards_own_pull_request_events_are_ignored(make_server):
    s = make_server()
    draft = sample("pull_request.opened.json")
    draft["pull_request"]["draft"] = True
    own = sample("pull_request.opened.json")
    own["sender"] = {"login": BOT, "type": "Bot"}
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    s.send("pull_request", draft, ids[0])
    s.send("pull_request", own, ids[1])
    assert [s.delivery(i)["detail"] for i in ids] == ["draft pull request", "event caused by Shipyard itself"]
    assert all(s.delivery(i)["status"] == "ignored" for i in ids)
    assert not s.world.writes and not s.review_llm.requests


def test_a_write_that_fails_is_retried_by_the_worker(make_server):
    s = make_server()
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    failures = {"left": 1}

    def flaky_github(request):
        if request.url.path.endswith("/reviews") and failures["left"]:
            failures["left"] -= 1
            return httpx.Response(502, json={"message": "Bad Gateway"})
        return None

    s.world.write_hook = flaky_github
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    assert len(s.writes("/reviews")) == 1
    assert s.delivery(delivery)["status"] == "done" and s.delivery(delivery)["detail"] is None


def lock_is_free(db: str) -> bool:
    """Whether another process could take the state-file lock right now."""
    import fcntl

    with open(f"{db}.lock", "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
        return True


def test_the_state_lock_is_let_go_while_the_worker_waits_to_retry(make_server):
    s = make_server()
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    seen = {"writing": [], "waiting": []}

    def failing_once(request):
        if request.url.path.endswith("/reviews") and not seen["writing"]:
            seen["writing"].append(lock_is_free(s.db))
            return httpx.Response(500, json={"message": "boom"})  # in doubt: retried after a wait
        return None

    s.world.write_hook = failing_once
    s.worker.config.sleep = lambda _delay: seen["waiting"].append(lock_is_free(s.db))
    s.opened(str(uuid.uuid4()))
    assert seen == {"writing": [False], "waiting": [True]}  # held while writing, free while waiting
    assert len(s.writes("/reviews")) == 1


def test_dry_run_server_sends_no_writes(make_server):
    s = make_server("dry_run")
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    assert s.delivery(delivery)["status"] == "done" and not s.world.writes


# --- one review per commit, one summary per PR -----------------------------------------------------------

def test_one_review_per_commit_carries_the_final_verdict(make_server):
    """Opened while CI runs: the first review (approve) waits. CI then fails on a code bug, triage hands the
    changed line to the reviewer, whose second revision requests changes. Only that one is posted."""
    s = make_server()
    s.world.ci(OLD, None)  # CI is running
    s.review_llm.responses = [review_submit(), review_submit([BUG])]
    s.triage_llm.responses = [submit(**CODE_BUG)]
    s.opened()
    assert s.writes("/reviews") == []
    s.ci("failure")
    reviews = s.writes("/reviews")
    assert [r["event"] for r in reviews] == ["REQUEST_CHANGES"] and reviews[0]["commit_id"] == OLD
    s.ci("failure", delivery=None)  # any later event: still one review
    assert len(s.writes("/reviews")) == 1


def test_the_summary_is_one_comment_edited_in_place(make_server):
    s = make_server()
    s.world.ci(OLD, None)
    s.review_llm.responses = [review_submit()]
    s.opened()
    s.ci("success")
    assert len(s.summaries()) == 1 and len(s.writes("/comments")) == 1  # posted once ...
    assert any(r.method == "PATCH" and "/issues/comments/" in r.url.path for r in s.world.writes)  # ... then edited


# --- flaky re-run outcome --------------------------------------------------------------------------------

def test_flaky_job_rerun_once_then_confirmed_flaky_when_it_passes(make_server):
    s = make_server()
    s.triage_llm.responses = [submit(**FLAKY)]
    s.ci("failure")
    assert len(s.writes("/rerun-failed-jobs")) == 1
    # GitHub sends the re-run's completion with Shipyard's bot as sender: it is processed, not ignored.
    delivery = str(uuid.uuid4())
    s.ci("success", attempt=2, sender=BOT, delivery=delivery)
    assert s.delivery(delivery)["status"] == "done"
    summary = s.summaries()[0]["body"]
    assert "**confirmed flaky**: passed on attempt 2" in summary and "mock the clock" in summary
    assert len(s.writes("/rerun-failed-jobs")) == 1
    store = Store(s.db)
    try:
        assert [r["outcome"] for r in store.reruns_for(REPO, 9, OLD)] == ["passed"]
    finally:
        store.close()


def test_flaky_job_that_fails_again_is_reported_and_never_rerun_twice(make_server):
    s = make_server()
    s.triage_llm.responses = [submit(**FLAKY), submit(**FLAKY)]
    s.ci("failure")
    s.ci("failure", attempt=2, sender=BOT)
    assert len(s.writes("/rerun-failed-jobs")) == 1
    summary = s.summaries()[0]["body"]
    assert "**failed again** on attempt 2" in summary and "does not re-run it again" in summary


# --- recordings ------------------------------------------------------------------------------------------

def test_a_recording_replays_exactly_like_the_raw_delivery(make_server):
    s = make_server(worker=type("Q", (), {"start": lambda self: None, "stop": lambda self: None,
                                          "submit": lambda self, _id: None})())
    payload = sample("workflow_run.completed.failure.json")
    payload["workflow_run"]["head_commit"] = {"id": OLD, "message": "fix\n\nCo-authored-by: Dev <dev@pravah.example>",
                                              "author": {"name": "Dev", "email": "dev@pravah.example"}}
    payload["workflow_run"]["display_title"] = "uses pvh_live_7Qf3kD92mLx0aD3s for the sandbox"
    delivery = str(uuid.uuid4())
    s.post("workflow_run", payload, delivery)
    text = (s.tmp / "recorded" / f"{delivery}.json").read_text()
    assert "dev@pravah.example" not in text and "pvh_live_7Qf3kD92mLx0aD3s" not in text
    recorded = load_recording(s.tmp / "recorded" / f"{delivery}.json")
    raw = json.loads((s.tmp / "raw" / f"{delivery}.json").read_bytes())
    assert "dev@pravah.example" in json.dumps(raw)  # the private copy is exact
    assert normalize("workflow_run", recorded.payload, delivery, target_repo=REPO) == normalize(
        "workflow_run", raw, delivery, target_repo=REPO)


# --- retries and recovery --------------------------------------------------------------------------------

def test_a_502_after_github_applied_the_review_does_not_post_it_twice(make_server):
    s = make_server()
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    applied = {"once": True}

    def applied_then_502(request):
        if request.url.path.endswith("/reviews") and applied["once"]:
            applied["once"] = False
            s.world._remember(request)  # GitHub stored it, then the gateway failed
            return httpx.Response(502, json={"message": "Bad Gateway"})
        return None

    s.world.write_hook = applied_then_502
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    assert len(s.world.reviews) == 1 and s.writes("/reviews") == []  # reconciled, never resent
    assert s.delivery(delivery)["status"] == "done"


def test_rate_limits_do_not_use_up_the_attempts(make_server):
    s = make_server()
    s.worker.config.retry_delays = (0, 0, 0, 0)
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    limited = {"left": 3}

    def rate_limited(request):
        if request.url.path.endswith("/reviews") and limited["left"]:
            limited["left"] -= 1
            return httpx.Response(429, headers={"retry-after": "1"}, json={"message": "rate limited"})
        return None

    s.world.write_hook = rate_limited
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    assert len(s.writes("/reviews")) == 1 and s.delivery(delivery)["status"] == "done"
    output = json.loads((s.tmp / "outputs" / f"{delivery}.json").read_text())
    statuses = {e["action"]: e["status"] for e in output["context"]["outcome"]["executions"]}
    assert statuses["submit_review"] == "executed" and statuses["update_summary_comment"] == "executed"


def test_writes_lost_to_a_failed_retry_are_sent_when_the_delivery_comes_again(make_server):
    """The first write fails, the worker's retry can't even read the PR: the delivery is `failed`, not `done`,
    so GitHub's Redeliver works. The redelivery finishes the writes, once."""
    s = make_server()
    s.world.ci(OLD, "success")
    s.review_llm.responses = [review_submit()]
    commits = f"/repos/{REPO}/pulls/9/commits"

    def refuse_then_break_reads(request):
        if request.url.path.endswith("/reviews") and not s.world.reviews:
            s.world.gh.get(commits).respond(500, json={"message": "boom"})  # the retry's snapshot fails
            return httpx.Response(422, json={"message": "Validation Failed"})
        return None

    s.world.write_hook = refuse_then_break_reads
    delivery = str(uuid.uuid4())
    s.opened(delivery)
    assert s.delivery(delivery)["status"] == "failed" and s.writes("/reviews") == []
    s.world.write_hook = None
    s.world.gh.get(commits).respond(200, json=[{"sha": OLD, "commit": {"message": "perf: faster fee rounding"}}])
    assert s.opened(delivery).json()["redelivery"] is True
    assert len(s.writes("/reviews")) == 1 and s.delivery(delivery)["status"] == "done"
    assert len(s.review_llm.requests) == 1  # the stored review is reused


def test_a_restart_finishes_the_writes_of_an_event_that_was_already_recorded(make_server, settings, reader):
    """Crash after the supervisor recorded the event, before the executor wrote: the event is "seen", but
    the delivery is still `processing`. The restarted worker sends the writes instead of skipping them."""
    from shipyard.graph.supervisor import Supervisor, SupervisorDeps
    from shipyard.handler import handle_event

    class Down:
        def start(self):
            pass

        def stop(self):
            pass

        def submit(self, delivery_id):
            pass

    down = make_server(worker=Down())
    down.world.ci(OLD, "success")
    delivery = str(uuid.uuid4())
    down.post("pull_request", sample("pull_request.opened.json"), delivery)
    down.client.__exit__(None, None, None)
    store = Store(down.db)  # the supervisor ran to the end, but no executor ran
    llm = ScriptedLLM(review_submit())
    handle_event("pull_request", sample("pull_request.opened.json"), delivery, settings=settings, reader=reader,
                 dry_run=False, supervisor=Supervisor(SupervisorDeps(
                     store=store, reader=reader, settings=settings, triage=None,
                     review=PRReviewAgent(ReviewDeps(completion=llm, model="test/review", limits=ReviewLimits())))))
    store.set_delivery(delivery, "processing")
    store.close()
    assert down.world.writes == []

    s = make_server()
    assert s.worker.wait_idle(30)
    assert len(s.writes("/reviews")) == 1 and len(s.summaries()) == 1
    assert s.delivery(delivery)["status"] == "done" and s.review_llm.requests == []


def test_a_busy_state_file_does_not_stall_the_server(make_server):
    """The delivery waits for SQLite in a thread; the event loop keeps answering other requests."""
    import sqlite3
    import threading

    s = make_server()
    holder = sqlite3.connect(s.db, isolation_level=None, timeout=30)
    holder.execute("BEGIN IMMEDIATE")  # another writer holds the state file
    answer: dict = {}
    poster = threading.Thread(target=lambda: answer.update(
        response=s.post("pull_request", sample("pull_request.opened.json"))))
    poster.start()
    try:
        poster.join(0.5)
        assert poster.is_alive()  # the delivery is waiting for the lock...
        assert s.client.get("/healthz").status_code == 200  # ...and the server still answers
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    poster.join(30)
    assert answer["response"].status_code == 202
    assert s.worker.wait_idle(30)
