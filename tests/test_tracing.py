"""LangSmith tracing, checked on the bytes the real SDK client would send (its HTTP session is a fake)."""

from __future__ import annotations

import json
import logging
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from review_scenarios import FAKE_KEY, review_submit
from test_supervisor import BUG, CODE_BUG, FEES_FILE, OLD, World
from triage_scenarios import ScriptedLLM, submit

from conftest import sample
from shipyard import tracing
from shipyard.agents.ci_triage import CITriageAgent, TriageDeps
from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.graph.store import Store
from shipyard.graph.supervisor import Supervisor, SupervisorDeps
from shipyard.handler import handle_event
from shipyard.llm import LLMCall, ReviewLimits, TriageLimits

HAIKU = "anthropic/claude-haiku-5-5"
CONTEXT_ONLY = "hunter2-Zx81-plain"  # no known key format: only `password = "..."` in the diff gives it away


class FakeSession:
    """Stands in for the SDK's requests.Session and keeps every body."""

    def __init__(self):
        self.headers: dict[str, str] = {}
        self.sent: list[tuple[str, str, bytes]] = []

    def request(self, method, url, **kwargs):
        import requests

        body = kwargs.get("data") or b""
        self.sent.append((method, url, body if isinstance(body, bytes) else str(body).encode()))
        response = requests.Response()
        response.status_code, response._content, response.url = 200, b"{}", url
        return response

    def mount(self, *_):
        pass

    def close(self):
        pass

    @property
    def bytes(self) -> bytes:
        return b"\n".join(body for _, _, body in self.sent)

    def runs(self) -> list[dict]:
        """Each run with its later update merged in, in the order they started."""
        merged: dict[str, dict] = {}
        for method, url, body in self.sent:
            if "/runs" not in url or not body:
                continue
            data = json.loads(body)
            key = data.get("id") or url.rsplit("/", 1)[1]
            merged.setdefault(key, {"id": key}).update({k: v for k, v in data.items() if v is not None})
        return list(merged.values())


@pytest.fixture
def session(monkeypatch):
    """Tracing on, with a real Client that sends each run at once to a fake session."""
    from langsmith import Client

    fake = FakeSession()
    client = Client(api_url="https://langsmith.invalid", api_key="ls-test", session=fake, auto_batch_tracing=False,
                    omit_traced_runtime_info=True, info={})
    monkeypatch.setattr(tracing, "_tracer", tracing.Tracer(client))
    return fake


@pytest.fixture
def langsmith_env_on(monkeypatch):
    """LangSmith's own switch is on, as its setup page says. Its TRACING_V2 name wins over TRACING (conftest sets
    both to false), and the SDK caches what it reads."""
    from langsmith import utils

    for name in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2"):
        monkeypatch.setenv(name, "true")
    utils.get_env_var.cache_clear()
    assert utils.tracing_is_enabled() is True
    yield
    monkeypatch.undo()
    utils.get_env_var.cache_clear()


@pytest.fixture
def run(settings, reader, gh, tmp_path):
    world = World(gh)

    def handle(event="pull_request", payload=None, *, review=(), triage=(), db="t.db", delivery="d-1", model=HAIKU):
        store = Store(str(tmp_path / db))
        agents = dict(
            triage=CITriageAgent(TriageDeps(completion=ScriptedLLM(*triage), model=model, limits=TriageLimits(),
                                            reader=reader)),
            review=PRReviewAgent(ReviewDeps(completion=ScriptedLLM(*review), model=model, limits=ReviewLimits())))
        try:
            return handle_event(event, payload or sample("pull_request.opened.json"), delivery, settings=settings,
                                reader=reader, supervisor=Supervisor(SupervisorDeps(
                                    store=store, reader=reader, settings=settings, **agents)))
        finally:
            store.close()

    handle.world = world
    return handle


def secret_file() -> dict:
    return {**FEES_FILE, "additions": 3, "patch": "@@ -10,1 +10,3 @@\n-    return round(amount * rate)\n"
            f'+    return int(amount * rate)\n+KEY = "{FAKE_KEY}"\n+password = "{CONTEXT_ONLY}"'}


# --- on and off ---------------------------------------------------------------------------------------

def test_off_by_default_and_without_a_key(caplog):
    assert tracing.configure({}) is False and tracing._tracer is None
    assert tracing.configure({"LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "k" * 20}) is False
    with caplog.at_level(logging.WARNING):
        assert tracing.configure({"SHIPYARD_TRACING": "true"}) is False
    assert "LANGSMITH_API_KEY is not set" in caplog.text


def test_configure_reads_project_region_and_content(monkeypatch):
    monkeypatch.setattr(tracing, "_tracer", None)
    env = {"SHIPYARD_TRACING": "true", "LANGSMITH_API_KEY": "ls-key-0123456789", "LANGSMITH_PROJECT": "demo",
           "LANGSMITH_ENDPOINT": "https://eu.langsmith.invalid"}
    assert tracing.configure(env)
    assert tracing._tracer.project == "demo" and tracing._tracer.content is False
    assert tracing._tracer.client.api_url == "https://eu.langsmith.invalid"
    assert tracing.configure({**env, "SHIPYARD_TRACE_CONTENT": "true"}) and tracing._tracer.content is True


# --- structure ----------------------------------------------------------------------------------------

def test_a_review_is_one_trace_with_agent_and_model_spans(run, session):
    run(review=[review_submit([BUG])])
    root, agent, llm = session.runs()
    assert [r["name"] for r in (root, agent, llm)] == ["pull_request.opened", "pr_review", "llm pr_review"]
    assert agent["parent_run_id"] == root["id"] and llm["parent_run_id"] == agent["id"]
    assert {r["trace_id"] for r in (root, agent, llm)} == {root["id"]}
    assert all(r["end_time"] for r in (root, agent, llm)) and llm["run_type"] == "llm"
    assert root["inputs"]["mode"] == "dry_run" and root["inputs"]["delivery_id"] == "d-1"
    assert root["outputs"]["route"][0] == "record" and root["outputs"]["merge"]["rule_id"]
    assert root["extra"]["metadata"]["pr"] == 9
    assert agent["outputs"] == {"verdict": "request_changes", "complete": True, "findings": ["high/correctness"]}


def test_a_triage_and_its_handoff_are_in_the_same_trace(run, session):
    payload = run.world.ci(OLD, "failure")
    run("workflow_run", payload, triage=[submit(**CODE_BUG)], review=[review_submit([BUG])])
    names = [r["name"] for r in session.runs()]
    assert names == ["workflow_run.completed", "ci_triage", "llm ci_triage", "pr_review", "llm pr_review"]
    assert session.runs()[1]["outputs"]["category"] == "code_bug"


def test_usage_and_cost_are_on_the_model_span_only(run, session):
    response = review_submit()
    response["usage"] = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
    run(review=[response])
    root, agent, llm = session.runs()
    usage = llm["extra"]["metadata"]["usage_metadata"]
    assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (1000, 200, 1200)
    assert usage["total_cost"] == pytest.approx(usage["input_cost"] + usage["output_cost"]) and usage["total_cost"] > 0
    assert llm["extra"]["metadata"]["ls_model_name"] == "claude-haiku-5-5"
    assert all("usage_metadata" not in r["extra"]["metadata"] for r in (root, agent))


def test_an_unknown_model_has_no_cost():
    call = LLMCall(role="pr_review", model="test/review", latency_ms=1, prompt_tokens=10, completion_tokens=5)
    assert tracing.cost_of(call) == {}


def test_ignored_events_are_traced_too(run, session):
    payload = sample("pull_request.opened.json")
    payload["sender"] = {"login": "shipyard-test[bot]", "type": "Bot"}
    assert run(payload=payload).status == "ignored"
    (root,) = session.runs()
    assert root["outputs"]["status"] == "ignored" and root["outputs"]["reason"]


# --- errors -------------------------------------------------------------------------------------------

def test_a_failed_model_call_is_an_error_span_and_the_agent_still_degrades(run, session):
    result = run(review=[RuntimeError(f"401 for key {FAKE_KEY}")])
    assert result.context.outcome.review.complete is False
    root, _, llm = session.runs()
    assert llm["error"].startswith("RuntimeError: 401") and FAKE_KEY.encode() not in session.bytes
    assert not root.get("error")


def test_an_exception_in_the_event_is_recorded_and_still_raised(run, session, monkeypatch):
    monkeypatch.setattr("shipyard.handler.fetch_pr_snapshot", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        run()
    (root,) = session.runs()
    assert root["error"].startswith("ZeroDivisionError") and root["end_time"]
    assert tracing._current.get() is None


@pytest.mark.parametrize("broken", ["create_run", "update_run"])
def test_a_broken_sdk_never_changes_the_result(run, session, monkeypatch, broken):
    def boom(*_a, **_k):
        raise RuntimeError("langsmith is down")

    monkeypatch.setattr(type(tracing._tracer.client), broken, boom)
    traced = run(review=[review_submit([BUG])], db="a.db").context.outcome
    monkeypatch.setattr(tracing, "_tracer", None)
    plain = run(review=[review_submit([BUG])], db="b.db").context.outcome
    assert traced.summary == plain.summary and traced.route == plain.route
    assert traced.review.verdict == plain.review.verdict == "request_changes"


# --- what leaves the machine --------------------------------------------------------------------------

def test_prompts_answers_and_pr_text_are_left_out_by_default(run, session):
    run(review=[review_submit([BUG])])
    for text in (b"int(amount", b"Replaces round()", b"faster fee rounding", b"int() drops", b"untrusted"):
        assert text not in session.bytes
    assert session.runs()[2]["inputs"]["message_count"] == 2


def test_content_can_be_included_and_is_masked(run, session):
    tracing._tracer.content = True
    run.world.files = [secret_file()]
    echo = {**BUG, "explanation": f"uses {FAKE_KEY} and {CONTEXT_ONLY}"}
    run(review=[review_submit([echo])])
    assert b"int(amount" in session.bytes and b"int() truncates" in session.bytes
    assert FAKE_KEY.encode() not in session.bytes and CONTEXT_ONLY.encode() not in session.bytes


@pytest.mark.parametrize("guarded", [True, False])
def test_langgraph_never_traces_itself(run, session, monkeypatch, langsmith_env_on, guarded):
    """LangSmith's setup page says to set LANGSMITH_TRACING=true. The unguarded case proves that this would
    upload the graph state, so the guarded one can't pass by accident."""
    from contextlib import nullcontext

    from langchain_core.tracers import langchain as lc

    monkeypatch.setattr(lc, "get_client", lambda: tracing._tracer.client)
    if not guarded:
        monkeypatch.setattr("langsmith.tracing_context", lambda **_: nullcontext())
    run.world.files = [secret_file()]
    run(review=[review_submit([BUG])])
    lc.wait_for_all_tracers()
    leaked = "LangGraph" in {r.get("name") for r in session.runs()}
    assert leaked is not guarded
    assert (FAKE_KEY.encode() in session.bytes) is not guarded


def test_langgraph_never_traces_itself_when_shipyard_tracing_is_off(run, session, monkeypatch, langsmith_env_on):
    from langchain_core.tracers import langchain as lc

    client = tracing._tracer.client
    monkeypatch.setattr(tracing, "_tracer", None)
    monkeypatch.setattr(lc, "get_client", lambda: client)
    run(review=[review_submit([BUG])])
    lc.wait_for_all_tracers()
    assert session.sent == []


# --- exit ---------------------------------------------------------------------------------------------

def short_run(port: int) -> subprocess.CompletedProcess:
    """A process that traces one event, flushes and exits, as `shipyard run` does."""
    code = ("from shipyard import tracing\nassert tracing.configure()\n"
            "with tracing.event_trace('short-run', {}):\n    pass\ntracing.flush(3)\n")
    return subprocess.run([sys.executable, "-c", code], timeout=40, capture_output=True, text=True, env={
        "PATH": "/usr/bin", "SHIPYARD_TRACING": "true", "LANGSMITH_API_KEY": "ls-key-0123456789",
        "LANGSMITH_ENDPOINT": f"http://127.0.0.1:{port}"})


def test_an_endpoint_that_never_answers_does_not_hang_the_exit():
    with socket.socket() as server:  # accepts connections, never replies
        server.bind(("127.0.0.1", 0))
        server.listen()
        started = time.monotonic()
        done = short_run(server.getsockname()[1])
    assert done.returncode == 0, done.stderr
    assert time.monotonic() - started < 20


def test_a_short_run_delivers_its_trace_before_it_exits():
    bodies: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # the SDK asks for /info first
            self.answer(b"{}")

        def do_POST(self):
            bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.answer(b"{}")

        do_PATCH = do_POST

        def answer(self, body: bytes):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = short_run(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr
    assert b"short-run" in b"".join(bodies)
