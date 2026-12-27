"""Recording, replay and pre-publication checks, plus the CLI's mode guards and `check-app`.

`shipyard replay` runs a recording through exactly the webhook's path (handle_event + supervisor +
executor), dry run only, under a new delivery ID each time.
"""

from __future__ import annotations

import json
import os
import stat
import uuid

import pytest
from test_cli import env  # noqa: F401 - fixture: isolated environment in a temp folder
from test_supervisor import World

from conftest import ROOT, SAMPLES, sample
from shipyard import cli
from shipyard.events.recorder import EventRecorder, load_recording, problems_in, recordings_in, sanitize_payload
from shipyard.github.app_check import check_app
from shipyard.github.auth import GitHubAppAuth

REPO = "YOUR_USER/your-repo"
SECRET_VALUE = "pvh_live_7Qf3kD92mLx0aD3s"


def record(directory, event: str, payload: dict, received_at: str, delivery: str | None = None) -> str:
    delivery = delivery or str(uuid.uuid4())
    EventRecorder(directory / "recorded", directory / "raw").record(
        delivery, event, json.dumps(payload).encode(), payload, received_at)
    return delivery


# --- recordings ------------------------------------------------------------------------------------

def test_sanitizing_masks_secrets_and_emails_and_keeps_what_normalize_reads():
    payload = sample("pull_request.opened.json")
    payload["pull_request"]["body"] = f"key {SECRET_VALUE}, ask dev@pravah.example"
    clean = sanitize_payload(payload)
    text = json.dumps(clean)
    assert SECRET_VALUE not in text and "dev@pravah.example" not in text
    assert problems_in(payload) and not problems_in(clean)
    stripped = {k: v for k, v in clean.items() if k != "pull_request"}
    assert stripped == {k: v for k, v in payload.items() if k != "pull_request"}
    assert clean["pull_request"]["head"] == payload["pull_request"]["head"]


def test_a_recording_is_an_envelope_and_the_raw_body_is_private(tmp_path):
    delivery = record(tmp_path, "pull_request", sample("pull_request.opened.json"), "2026-12-27T10:00:00+00:00")
    envelope = json.loads((tmp_path / "recorded" / f"{delivery}.json").read_text())
    assert {k: envelope[k] for k in ("format", "delivery_id", "event", "action", "sanitized")} == {
        "format": 1, "delivery_id": delivery, "event": "pull_request", "action": "opened", "sanitized": True}
    raw = tmp_path / "raw" / f"{delivery}.json"
    assert stat.S_IMODE(os.stat(raw).st_mode) == 0o600


def test_a_recording_that_still_looks_unsafe_is_not_published(tmp_path, monkeypatch):
    """Belt and braces: if masking ever missed something, the public copy is skipped (the raw one is kept)."""
    monkeypatch.setattr("shipyard.events.recorder.sanitize_payload", lambda payload, secrets=(): payload)
    payload = {"action": "opened", "pull_request": {"body": f"key {SECRET_VALUE}"}}
    recorder = EventRecorder(tmp_path / "recorded", tmp_path / "raw")
    assert recorder.record("d1", "pull_request", json.dumps(payload).encode(), payload, "t") is None
    assert not (tmp_path / "recorded" / "d1.json").exists() and (tmp_path / "raw" / "d1.json").exists()


def test_bare_kit_samples_still_load():
    recording = load_recording(SAMPLES / "workflow_run.completed.failure.json")
    assert recording.event == "workflow_run" and recording.delivery_id is None


def test_recordings_are_ordered_by_time_received_not_by_file_name(tmp_path):
    late = record(tmp_path, "pull_request", sample("pull_request.synchronize.json"), "2026-12-27T10:05:00+00:00",
                  "00000000-0000-4000-8000-000000000001")
    early = record(tmp_path, "pull_request", sample("pull_request.opened.json"), "2026-12-27T10:00:00+00:00",
                   "ffffffff-ffff-4fff-8fff-ffffffffffff")
    assert [r.delivery_id for _, r in recordings_in(tmp_path / "recorded")] == [early, late]


def test_committed_recordings_contain_no_secrets_or_emails():
    """What is published in events/recorded/ (kept for Assignment 4) must be safe to publish."""
    assert cli.main(["check-fixtures", str(ROOT / "events" / "recorded")]) == 0


def test_check_fixtures_flags_an_unsanitized_file(tmp_path, capsys):
    (tmp_path / "leak.json").write_text(json.dumps({"payload": {"body": f"{SECRET_VALUE} by a@b.example"}}))
    (tmp_path / "ok.json").write_text(json.dumps({"payload": {"body": "fine"}}))
    assert cli.main(["check-fixtures", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "leak.json" in out and "e-mail address" in out and "ok.json" not in out
    assert SECRET_VALUE not in out


# --- replay ----------------------------------------------------------------------------------------

def test_replay_runs_the_webhook_path_in_dry_run_each_time(env, reader, gh, tmp_path, capsys):  # noqa: F811
    World(gh)
    delivery = record(tmp_path, "pull_request", sample("pull_request.opened.json"), "2026-12-27T10:00:00+00:00")
    path = str(tmp_path / "recorded" / f"{delivery}.json")
    args = ["replay", path, "--dry-run", "--no-triage", "--no-review"]
    assert cli.main(args, reader=reader) == 0
    first = capsys.readouterr().out
    assert "[dry-run] PR #9" in first and "supervisor: record" in first and "would POST" in first
    assert cli.main(args, reader=reader) == 0  # a new delivery ID: processed again, not a duplicate
    assert "duplicate delivery" not in capsys.readouterr().out


def test_replay_dir_handles_every_recording_in_order(env, reader, gh, tmp_path, capsys):  # noqa: F811
    world = World(gh)
    world.ci("0" * 40, "success")
    record(tmp_path, "workflow_run", world.ci("0" * 40, "success"), "2026-12-27T10:05:00+00:00",
           "00000000-0000-4000-8000-000000000001")
    record(tmp_path, "pull_request", sample("pull_request.opened.json"), "2026-12-27T10:00:00+00:00",
           "ffffffff-ffff-4fff-8fff-ffffffffffff")
    out_dir = tmp_path / "out"
    assert cli.main(["replay-dir", str(tmp_path / "recorded"), "--dry-run", "--no-triage", "--no-review",
                     "--out", str(out_dir)], reader=reader) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.endswith(")") or "->" in line]
    assert lines[0].startswith("ffffffff") and "pull_request/opened" in lines[0]
    assert lines[1].startswith("00000000") and "workflow_run/completed" in lines[1]
    assert len(list(out_dir.glob("*.json"))) == 2


def test_replay_is_dry_run_only():
    with pytest.raises(SystemExit):
        cli.main(["replay", "x.json", "--live"])


# --- mode guards -----------------------------------------------------------------------------------

def test_live_mode_needs_the_app_slug(env, capsys):  # noqa: F811
    assert cli.main(["run", "--pr", "9", "--live"]) == 2
    assert "GITHUB_APP_SLUG" in capsys.readouterr().err


def test_a_dry_run_can_not_use_the_live_state_file(env, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("GITHUB_APP_SLUG", "shipyard-test")
    assert cli.main(["run", "--pr", "9", "--db", "data/shipyard-live.db"]) == 2
    assert cli.main(["approve", "1", "--by", "me", "--live", "--db", "data/shipyard.db"]) == 2
    assert "must not be the" in capsys.readouterr().err


def test_serve_needs_a_webhook_secret(env, monkeypatch, capsys):  # noqa: F811
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    assert cli.main(["serve", "--no-triage", "--no-review"]) == 2
    assert "GITHUB_WEBHOOK_SECRET" in capsys.readouterr().err


def test_serve_live_refuses_to_start_when_the_app_check_fails(env, monkeypatch, gh, capsys):  # noqa: F811
    monkeypatch.setenv("GITHUB_APP_SLUG", "shipyard-test")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "whsec-test-6f1c2a9e04b7d3")
    mock_app(gh, permissions={**GOOD_PERMISSIONS, "workflows": "write"})
    started = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: started.append(1))
    assert cli.main(["serve", "--live", "--no-triage", "--no-review"]) == 2
    assert not started and "workflows must have no access" in capsys.readouterr().out


# --- check-app -------------------------------------------------------------------------------------

GOOD_PERMISSIONS = {"pull_requests": "write", "contents": "write", "issues": "write", "actions": "write",
                    "checks": "read", "metadata": "read"}


def mock_app(gh, permissions=GOOD_PERMISSIONS, events=("pull_request", "workflow_run"), selection="selected",
             hook=None):
    gh.get("/app").respond(200, json={"id": 1, "slug": "shipyard-test", "permissions": permissions,
                                      "events": list(events)})
    gh.get(f"/repos/{REPO}/installation").respond(200, json={
        "id": 12345678, "permissions": permissions, "events": list(events), "repository_selection": selection})
    gh.get("/app/hook/config").respond(200, json=hook or {
        "url": "https://smee.io/AbCdEf", "content_type": "json", "secret": "********", "insecure_ssl": "0"})


def test_check_app_accepts_least_privilege(settings, gh):
    mock_app(gh)
    check = check_app(GitHubAppAuth(settings), REPO)
    assert check.ok and not check.warnings
    assert "webhook delivers to host smee.io" in check.info and not any("AbCdEf" in i for i in check.info)


@pytest.mark.parametrize("kwargs, problem", [
    ({"permissions": {**GOOD_PERMISSIONS, "administration": "write"}}, "administration must have no access"),
    ({"permissions": {**GOOD_PERMISSIONS, "actions": "read"}}, "actions is read, needs write"),
    ({"permissions": {**GOOD_PERMISSIONS, "checks": "write"}}, "checks is write, but read is enough"),
    ({"events": ("pull_request",)}, "not subscribed to workflow_run"),
    ({"selection": "all"}, "covers all repositories"),
    ({"hook": {"url": "https://x.example/h", "content_type": "form", "secret": "***"}}, "content type"),
    ({"hook": {"url": "https://x.example/h", "content_type": "json"}}, "webhook has no secret"),
])
def test_check_app_reports_what_is_wrong(settings, gh, kwargs, problem):
    mock_app(gh, **kwargs)
    check = check_app(GitHubAppAuth(settings), REPO)
    assert not check.ok and any(problem in p for p in check.problems)


def test_a_masked_private_key_is_not_flagged_but_a_real_one_is():
    from shipyard.redact import mask_strings
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"
    payload = {"pull_request": {"body": f"oops\n{pem}"}}
    assert "private key" in problems_in(payload)
    assert problems_in(mask_strings(payload)) == []
