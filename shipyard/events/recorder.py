"""Recording webhook deliveries, so any event can be replayed (`shipyard replay`) and kept for Assignment 4.

Each accepted delivery is written twice:

- `events/recorded/<delivery_id>.json`: committed and public. An envelope (event name, delivery ID,
  action, time received) around a sanitized payload: secret-looking values are masked and e-mail
  addresses replaced. Masking never touches what `normalize()` reads (IDs, SHAs, numbers, logins),
  so a sanitized recording replays exactly like the original.
- `<raw_dir>/<delivery_id>.json`: the body exactly as GitHub sent it, private (directory 0700, file
  0600, git-ignored). The worker processes this copy.

`scan_recordings()` checks a folder of recordings before it is published (`shipyard check-fixtures`,
and a test over `events/recorded/`).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shipyard.redact import find_secrets, mask_strings

log = logging.getLogger(__name__)
FORMAT = 1
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
EMAIL_MASK = "redacted@example.invalid"
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?!…\(masked\))")  # not redact.mask()'s output


@dataclass(frozen=True)
class Recording:
    event: str
    payload: dict[str, Any]
    delivery_id: str | None = None  # None for a bare payload (e.g. a kit sample)
    action: str | None = None
    received_at: str | None = None


def _strings(data: Any):
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from _strings(value)
    elif isinstance(data, list):
        for value in data:
            yield from _strings(value)


def _replace_emails(data: Any) -> Any:
    if isinstance(data, str):
        return EMAIL.sub(EMAIL_MASK, data)
    if isinstance(data, dict):
        return {k: _replace_emails(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_replace_emails(v) for v in data]
    return data


def sanitize_payload(payload: dict[str, Any], secrets: set[str] | frozenset[str] = frozenset()) -> dict[str, Any]:
    """Masked secrets (patterns plus `secrets`) and no e-mail addresses; structure unchanged."""
    return _replace_emails(mask_strings(payload, secrets))


def problems_in(data: Any, secrets: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """What must not be published: secret-looking values, private keys, e-mail addresses, known secrets."""
    found: list[str] = []
    for text in _strings(data):
        if PRIVATE_KEY.search(text):
            found.append("private key")
        found += [f"secret-looking value ({value[:4]}…)" for value in find_secrets(text)]
        found += ["e-mail address" for m in EMAIL.finditer(text) if m.group(0) != EMAIL_MASK]
        found += ["a configured secret" for s in secrets if s and s in text]
    return list(dict.fromkeys(found))


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)  # an older file keeps its mode through O_TRUNC


class EventRecorder:
    def __init__(self, public_dir: str | Path, raw_dir: str | Path, secrets: set[str] | frozenset[str] = frozenset()):
        self.public_dir, self.raw_dir, self.secrets = Path(public_dir), Path(raw_dir), frozenset(secrets)

    def raw_path(self, delivery_id: str) -> Path:
        return self.raw_dir / f"{delivery_id}.json"

    def record(self, delivery_id: str, event: str, body: bytes, payload: dict[str, Any],
               received_at: str) -> Path | None:
        """Write the raw body (private) and the sanitized envelope (public). Returns the public path, or
        None when the sanitized copy still looked unsafe and was not written (the raw copy always is)."""
        _write_private(self.raw_path(delivery_id), body)
        envelope = {"format": FORMAT, "delivery_id": delivery_id, "event": event, "action": payload.get("action"),
                    "received_at": received_at, "sanitized": True,
                    "payload": sanitize_payload(payload, self.secrets)}
        left = problems_in(envelope, self.secrets)
        if left:  # masking should have removed these; never publish if it did not
            log.error("delivery %s: not published to %s, it still contains %s", delivery_id, self.public_dir,
                      ", ".join(left))
            return None
        self.public_dir.mkdir(parents=True, exist_ok=True)
        public = self.public_dir / f"{delivery_id}.json"
        public.write_text(json.dumps(envelope, indent=2, ensure_ascii=False) + "\n")
        return public

    def load_raw(self, delivery_id: str) -> dict[str, Any]:
        return json.loads(self.raw_path(delivery_id).read_bytes())


def infer_event_name(payload: dict[str, Any]) -> str | None:
    """Event name for a payload saved without its X-GitHub-Event header (the kit's samples)."""
    if "workflow_run" in payload:
        return "workflow_run"
    if "pull_request" in payload:
        return "pull_request"
    return None


def load_recording(path: str | Path) -> Recording:
    """A Shipyard recording (envelope) or a bare webhook payload."""
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict) and "payload" in data and "event" in data:
        return Recording(event=data["event"], payload=data["payload"], delivery_id=data.get("delivery_id"),
                         action=data.get("action"), received_at=data.get("received_at"))
    event = infer_event_name(data) if isinstance(data, dict) else None
    if event is None:
        raise ValueError(f"{path}: not a recording, nor a pull_request or workflow_run payload")
    return Recording(event=event, payload=data, action=data.get("action"))


def recordings_in(directory: str | Path) -> list[tuple[Path, Recording]]:
    """Every recording in `directory`, oldest first (file names are GUIDs, so order by received_at)."""
    loaded = [(path, load_recording(path)) for path in sorted(Path(directory).glob("*.json"))]
    return sorted(loaded, key=lambda item: (item[1].received_at or "", item[0].name))


def scan_recordings(directory: str | Path, secrets: set[str] | frozenset[str] = frozenset()) -> dict[str, list[str]]:
    """{file name: problems} for every recording that must not be published as it is."""
    report: dict[str, list[str]] = {}
    for path in sorted(Path(directory).glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            report[path.name] = [f"unreadable: {type(exc).__name__}"]
            continue
        if problems := problems_in(data, secrets):
            report[path.name] = problems
    return report
