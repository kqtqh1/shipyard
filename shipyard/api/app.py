"""FastAPI app: `POST /webhooks/github`, `GET /healthz` and the dashboard API under `/api` (dashboard.py).

For each delivery, in this order:

1. read the raw body and verify `X-Hub-Signature-256` against it: `401` if missing or wrong, before
   anything is parsed, logged or stored;
2. check the headers: `X-GitHub-Delivery` must be a GUID (it names files), `X-GitHub-Event` a plain name;
3. parse the JSON; a `ping` is answered and not recorded (it carries the webhook's own URL);
4. dedupe on the delivery ID: a delivery already queued, in progress or finished gets `200`
   (`duplicate`) and nothing else happens. A redelivery of one that failed is processed again;
5. record it (raw body privately, sanitized envelope in `events/recorded/`), queue it, return `202`.

Steps 4 and 5 (SQLite and file writes) run in a worker thread, not on the event loop: a state file
busy with the background worker must not stall other requests. The single background worker
(worker.py) does everything slow. GitHub waits 10 seconds at most.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from shipyard.api.dashboard import DashboardConfig, build_router
from shipyard.api.worker import Worker
from shipyard.config import Settings
from shipyard.events.recorder import EventRecorder
from shipyard.github.webhook import MAX_BODY_BYTES, valid_delivery_id, verify_signature
from shipyard.graph.store import Store

log = logging.getLogger(__name__)
EVENT_NAME = re.compile(r"^[a-z_]{1,64}$")


def _reply(code: int, **body: object) -> JSONResponse:
    return JSONResponse(status_code=code, content=body)


def create_app(settings: Settings, *, worker: Worker, db: str, recorder: EventRecorder, mode: str,
               dashboard: DashboardConfig | None = None) -> FastAPI:
    if settings.webhook_secret is None or not settings.webhook_secret.get_secret_value():
        raise ValueError("GITHUB_WEBHOOK_SECRET is not set: the webhook can't authenticate deliveries")
    secret = settings.webhook_secret.get_secret_value().encode()
    store_lock = threading.Lock()  # the app's one connection is used by one request thread at a time

    def accept(store: Store, delivery_id: str, event: str, body: bytes, payload: dict) -> JSONResponse:
        """Dedupe, record and queue one delivery. Blocking (SQLite, files): runs in a worker thread."""
        received_at = datetime.now(UTC).isoformat(timespec="microseconds")
        raw_path = str(recorder.raw_path(delivery_id))
        with store_lock:
            seen = store.accept_delivery(delivery_id, event, payload.get("action"), received_at, raw_path)
        if seen == "duplicate":
            log.info("duplicate delivery %s (%s): skipped", delivery_id, event)
            return _reply(200, status="duplicate", delivery_id=delivery_id)
        try:
            recorder.record(delivery_id, event, body, payload, received_at)
        except OSError as exc:
            with store_lock:
                store.set_delivery(delivery_id, "failed", f"recording failed: {type(exc).__name__}")
            log.error("delivery %s could not be recorded: %s", delivery_id, type(exc).__name__)
            return _reply(500, detail="could not record the delivery")
        worker.submit(delivery_id)
        return _reply(202, status="accepted", delivery_id=delivery_id, redelivery=seen == "retry")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = Store(db, any_thread=True)  # used from request threads, under store_lock
        worker.start()
        log.info("webhook server ready (%s mode, state %s)", mode, db)
        try:
            yield
        finally:
            worker.stop()
            app.state.store.close()

    app = FastAPI(title="Shipyard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    if dashboard is not None:
        app.include_router(build_router(settings, db=db, mode=mode, config=dashboard))

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "mode": mode}

    @app.post("/webhooks/github")
    async def github_webhook(request: Request) -> JSONResponse:
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
            return _reply(413, detail="payload too large")
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return _reply(413, detail="payload too large")
        if not verify_signature(secret, body, request.headers.get("x-hub-signature-256")):
            log.warning("rejected a webhook with a missing or invalid signature")
            return _reply(401, detail="invalid signature")

        delivery_id = request.headers.get("x-github-delivery")
        event = request.headers.get("x-github-event") or ""
        if not valid_delivery_id(delivery_id) or not EVENT_NAME.fullmatch(event):
            return _reply(400, detail="missing or malformed X-GitHub-Delivery or X-GitHub-Event")
        try:
            payload = json.loads(body)
        except ValueError:
            return _reply(400, detail="body is not JSON")
        if not isinstance(payload, dict):
            return _reply(400, detail="body is not a JSON object")
        if event == "ping":
            return _reply(200, status="pong")

        return await run_in_threadpool(accept, request.app.state.store, delivery_id, event, body, payload)

    return app
