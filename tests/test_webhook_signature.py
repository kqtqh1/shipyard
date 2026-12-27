"""Webhook authentication: `X-Hub-Signature-256` over the raw body, checked before anything is parsed or stored.

Unit tests of the check itself, then the HTTP endpoint: a forged, missing or mismatched signature gets
`401` and leaves nothing behind (no recording, no raw body, no delivery row, nothing queued).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from conftest import sample
from shipyard.api.app import create_app
from shipyard.events.recorder import EventRecorder
from shipyard.github.webhook import sign, valid_delivery_id, verify_signature
from shipyard.graph.store import Store

SECRET = "whsec-test-6f1c2a9e04b7d3"
BODY = json.dumps(sample("pull_request.opened.json")).encode()


# --- the check ---------------------------------------------------------------------------------------

def test_a_correct_signature_verifies():
    assert verify_signature(SECRET.encode(), BODY, sign(SECRET.encode(), BODY))


@pytest.mark.parametrize("header", [
    None, "", "sha256=", "sha1=" + "0" * 40, "sha256=" + "0" * 64, "sha256=" + "0" * 63, "sha256=xyz",
    "sha256=" + "é" * 64, sign(b"another-secret", BODY), sign(SECRET.encode(), BODY + b" "),
])
def test_anything_else_fails(header):
    assert not verify_signature(SECRET.encode(), BODY, header)


def test_tampered_body_fails():
    header = sign(SECRET.encode(), BODY)
    assert not verify_signature(SECRET.encode(), BODY.replace(b"opened", b"closed"), header)


def test_no_secret_configured_never_verifies():
    assert not verify_signature(b"", BODY, sign(b"", BODY))


@pytest.mark.parametrize("value, ok", [
    ("72d3162e-cc78-11e3-81ab-4c9367dc0958", True), (None, False), ("", False),
    ("../../etc/passwd", False), ("72d3162e-cc78-11e3-81ab-4c9367dc0958.json", False), ("x" * 36, False),
])
def test_delivery_id_must_be_a_guid(value, ok):
    assert valid_delivery_id(value) is ok


# --- the endpoint ------------------------------------------------------------------------------------

class QueueOnly:
    """Stands in for the worker: records what was queued, processes nothing."""

    def __init__(self):
        self.submitted: list[str] = []

    def start(self):
        pass

    def stop(self):
        pass

    def submit(self, delivery_id: str):
        self.submitted.append(delivery_id)


@pytest.fixture
def endpoint(settings, tmp_path):
    worker = QueueOnly()
    db = str(tmp_path / "state.db")
    recorder = EventRecorder(tmp_path / "recorded", tmp_path / "raw")
    app = create_app(settings.model_copy(update={"webhook_secret": SecretStr(SECRET)}), worker=worker, db=db,
                     recorder=recorder, mode="dry_run")
    with TestClient(app) as client:
        client.worker, client.tmp, client.db = worker, tmp_path, db
        yield client


def post(client, body: bytes = BODY, *, signature: str | None = "valid", event: str = "pull_request",
         delivery: str | None = None):
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery or str(uuid.uuid4()),
               "Content-Type": "application/json"}
    if signature == "valid":
        headers["X-Hub-Signature-256"] = sign(SECRET.encode(), body)
    elif signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/webhooks/github", content=body, headers=headers)


def nothing_stored(client) -> bool:
    files = [p for p in Path(client.tmp).rglob("*") if p.is_file() and p.suffix == ".json"]
    store = Store(client.db)
    try:
        rows = store.db.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"]
    finally:
        store.close()
    return not files and rows == 0 and not client.worker.submitted


@pytest.mark.parametrize("signature", [None, "sha256=" + "0" * 64, sign(b"guessed-secret", BODY), "garbage"])
def test_forged_or_missing_signature_gets_401_and_nothing_is_stored(endpoint, signature):
    response = post(endpoint, signature=signature)
    assert response.status_code == 401
    assert nothing_stored(endpoint)


def test_signature_of_another_body_gets_401(endpoint):
    other = json.dumps({"zen": "Keep it logically awesome."}).encode()
    response = endpoint.post("/webhooks/github", content=BODY, headers={
        "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid.uuid4()),
        "X-Hub-Signature-256": sign(SECRET.encode(), other)})
    assert response.status_code == 401 and nothing_stored(endpoint)


def test_signature_is_checked_before_the_body_is_parsed(endpoint):
    assert post(endpoint, b"{not json", signature="sha256=" + "1" * 64).status_code == 401
    assert post(endpoint, b"{not json").status_code == 400  # signed garbage: authenticated, then refused
    assert nothing_stored(endpoint)


@pytest.mark.parametrize("delivery", ["../../outside", "not-a-guid"])
def test_a_delivery_id_that_is_not_a_guid_is_refused(endpoint, delivery):
    assert post(endpoint, delivery=delivery).status_code == 400
    assert nothing_stored(endpoint)


def test_ping_is_answered_and_not_recorded(endpoint):
    body = json.dumps({"zen": "Design for failure.", "hook": {"config": {"url": "https://smee.io/private"}}}).encode()
    response = post(endpoint, body, event="ping")
    assert response.status_code == 200 and response.json()["status"] == "pong"
    assert nothing_stored(endpoint)


def test_a_signed_delivery_is_recorded_queued_and_answered_202(endpoint):
    delivery = str(uuid.uuid4())
    response = post(endpoint, delivery=delivery)
    assert response.status_code == 202 and response.json() == {
        "status": "accepted", "delivery_id": delivery, "redelivery": False}
    assert endpoint.worker.submitted == [delivery]
    assert (endpoint.tmp / "recorded" / f"{delivery}.json").exists()
    assert (endpoint.tmp / "raw" / f"{delivery}.json").read_bytes() == BODY


def test_the_server_refuses_to_start_without_a_secret(settings, tmp_path):
    with pytest.raises(ValueError, match="GITHUB_WEBHOOK_SECRET"):
        create_app(settings, worker=QueueOnly(), db=str(tmp_path / "s.db"),
                   recorder=EventRecorder(tmp_path / "r", tmp_path / "w"), mode="dry_run")
