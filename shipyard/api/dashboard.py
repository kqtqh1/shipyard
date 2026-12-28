"""Dashboard API under `/api`, served by the same app as the webhook (`shipyard serve`).

| Method | Path | |
|---|---|---|
| POST | `/api/auth/login`, `/api/auth/logout` | sign in (sets the session cookie) and out |
| GET | `/api/auth/me` | the signed-in user, the repository and the mode |
| GET | `/api/overview` | counts, pending approvals, latest agent runs, recent PRs |
| GET | `/api/prs`, `/api/prs/{number}` | every PR, and one PR's full trace |
| GET | `/api/approvals` | merges waiting for a human, and decided ones |
| POST | `/api/approvals/{id}/approve`, `/reject` | decide a queued merge as the signed-in user |
| GET | `/api/activity` | the audit trail, newest first (`kind`, `before`, `limit`) |
| GET | `/api/policy` | the policy on the default branch, read-only, and the rule order |

Every route but sign-in needs a session; writes also need the `X-Shipyard-Request` header (auth.py).
Reads use a read-only SQLite connection. Approving goes through `Executor.approve()`, which re-checks
the head SHA, CI and the policy on the default branch before merging: an approval never overrides a
BLOCK (protected path, red CI, prompt injection, ...). It runs under the state-file lock with a short
wait; while the worker holds it, the answer is 409 "busy" and nothing has happened. The mode is the
server's: a dry-run server approves in dry run.

Every response is masked again (secret patterns and configured secrets) before it is sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from shipyard.actions import build_executor
from shipyard.api.auth import COOKIE, CSRF_HEADER, SESSION_TTL, Auth
from shipyard.audit import AuditReader, connect_readonly
from shipyard.config import SecretMaskingFilter, Settings
from shipyard.github.errors import GitHubError
from shipyard.github.reader import GitHubReader
from shipyard.graph.store import AUDIT_KINDS, Store
from shipyard.handler import POLICY_PATH
from shipyard.policy.engine import MERGE_RULES
from shipyard.policy.schema import load_policy
from shipyard.redact import mask_strings
from shipyard.runtime import StateBusy, state_lock

log = logging.getLogger(__name__)
APPROVE_WAIT = 5.0  # seconds to wait for the worker before answering "busy"


@dataclass
class DashboardConfig:
    auth: Auth
    make_reader: Callable[[], GitHubReader]
    http: httpx.Client | None = None  # the writer's client (tests)


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)


class Rejection(BaseModel):
    reason: str = Field(max_length=2000)


def _masked(data: Any) -> JSONResponse:
    return JSONResponse(mask_strings(data, SecretMaskingFilter.known()))


def build_router(settings: Settings, *, db: str, mode: str, config: DashboardConfig) -> APIRouter:
    auth = config.auth
    router = APIRouter(prefix="/api")

    def user(request: Request) -> str:
        name = auth.user_for(request.cookies.get(COOKIE))
        if name is None:
            raise HTTPException(401, "sign in first")
        return name

    def writer(request: Request, name: str = Depends(user)) -> str:
        if request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(403, "missing X-Shipyard-Request header")
        return name

    def read(fn: Callable[[AuditReader], Any]) -> JSONResponse:
        conn = connect_readonly(db)
        try:
            return _masked(fn(AuditReader(conn, settings.target_repo, mode)))
        finally:
            conn.close()

    # -- session ------------------------------------------------------------------------------------

    @router.post("/auth/login")
    def login(body: Login, request: Request) -> JSONResponse:
        if request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(403, "missing X-Shipyard-Request header")
        if not auth.users:
            raise HTTPException(503, "no dashboard users are configured (SHIPYARD_DASHBOARD_USERS)")
        client = request.client.host if request.client else "unknown"
        if auth.locked_out(f"user:{body.username[:64]}", f"client:{client}"):
            raise HTTPException(429, "too many failed sign-ins; wait a minute")
        token = auth.sign_in(body.username, body.password, client)
        if token is None:
            log.warning("dashboard sign-in failed")
            raise HTTPException(401, "wrong user name or password")
        log.info("dashboard sign-in: %s", body.username)
        response = JSONResponse({"user": body.username})
        response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict",
                            secure=auth.secure_cookie, path="/")
        return response

    @router.post("/auth/logout")
    def logout(request: Request) -> JSONResponse:
        auth.sign_out(request.cookies.get(COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/")
        return response

    @router.get("/auth/me")
    def me(name: str = Depends(user)) -> JSONResponse:
        return _masked({"user": name, "repo": settings.target_repo, "mode": mode,
                        "default_branch": settings.default_branch})

    # -- reads --------------------------------------------------------------------------------------

    @router.get("/overview")
    def overview(_: str = Depends(user)) -> JSONResponse:
        return read(lambda r: r.overview())

    @router.get("/prs")
    def prs(_: str = Depends(user)) -> JSONResponse:
        return read(lambda r: r.pull_requests())

    @router.get("/prs/{number}")
    def pr(number: int, _: str = Depends(user)) -> JSONResponse:
        def one(r: AuditReader) -> Any:
            found = r.pull_request(number)
            if found is None:
                raise HTTPException(404, f"no PR #{number} in Shipyard's records")
            return found
        return read(one)

    @router.get("/approvals")
    def approvals(_: str = Depends(user)) -> JSONResponse:
        return read(lambda r: r.approvals())

    @router.get("/activity")
    def activity(kind: str | None = Query(None), before: int | None = Query(None), limit: int = Query(100),
                 _: str = Depends(user)) -> JSONResponse:
        if kind is not None and kind not in AUDIT_KINDS:
            raise HTTPException(400, f"kind must be one of {', '.join(AUDIT_KINDS)}")
        return read(lambda r: r.activity(kind=kind, before=before, limit=limit))

    @router.get("/policy")
    def policy(_: str = Depends(user)) -> JSONResponse:
        reader = config.make_reader()
        try:
            text = reader.get_file(POLICY_PATH)
        except GitHubError as exc:
            raise HTTPException(502, f"could not read the policy from GitHub: {exc}") from None
        raw, error = None, None
        if text is not None:
            try:
                raw = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                error = f"not valid YAML: {exc}"
        loaded = load_policy(raw, error or (None if text is not None else f"{POLICY_PATH} not found"))
        return _masked({
            "source": f"{settings.default_branch}:{POLICY_PATH}",
            "text": text,
            "problem": loaded.problem,
            "policy": loaded.policy.model_dump(mode="json") if loaded.policy else None,
            "merge_rules": [{"rule_id": r, "condition": c, "outcome": o} for r, c, o in MERGE_RULES],
        })

    # -- decisions ----------------------------------------------------------------------------------

    def decide(approval_id: int, act: Callable[[Any], Any]) -> JSONResponse:
        try:
            with state_lock(db, timeout=APPROVE_WAIT):
                store = Store(db)
                try:
                    executor = build_executor(settings, store, config.make_reader(), dry_run=mode == "dry_run",
                                              http=config.http)
                    outcome = act(executor)
                finally:
                    store.close()
        except StateBusy:
            raise HTTPException(409, "Shipyard is handling an event right now; nothing was done. Try again.") from None
        except (GitHubError, httpx.HTTPError) as exc:
            log.error("approval #%s: %s", approval_id, type(exc).__name__)
            raise HTTPException(502, f"GitHub could not be reached: {type(exc).__name__}") from None
        return _masked(outcome.model_dump(mode="json"))

    @router.post("/approvals/{approval_id}/approve")
    def approve(approval_id: int, name: str = Depends(writer)) -> JSONResponse:
        return decide(approval_id, lambda executor: executor.approve(approval_id, name))

    @router.post("/approvals/{approval_id}/reject")
    def reject(approval_id: int, body: Rejection, name: str = Depends(writer)) -> JSONResponse:
        if not body.reason.strip():
            raise HTTPException(400, "a rejection needs a reason")
        return decide(approval_id, lambda executor: executor.reject(approval_id, name, body.reason.strip()))

    return router
