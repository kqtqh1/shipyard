"""Read-only views of the state file for the dashboard API: overview, PRs, one PR's full trace,
the approval queue and the activity feed (the `audit_log` table).

Everything is read through a `mode=ro` connection, so a dashboard request can never write, and never
blocks the worker. Values were masked when they were stored; the API masks every response again by
pattern before it leaves the server. Rows are filtered by the server's mode (dry run or live): the
two never share a file, but the decisions, executions and approvals tables say which mode wrote them.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from shipyard.graph.ci import ci_status

ACTIVITY_LIMIT = 200


def connect_readonly(db: str | Path) -> sqlite3.Connection:
    """A read-only connection; raises sqlite3.OperationalError when the file does not exist yet."""
    conn = sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _json(value: str | None) -> Any:
    return json.loads(value) if value else None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


class AuditReader:
    def __init__(self, conn: sqlite3.Connection, repo: str, mode: str):
        self.conn, self.repo, self.mode = conn, repo, mode
        self.ready = _has_table(conn, "audit_log")  # an older file not migrated yet: no audit trail

    # -- pull requests -----------------------------------------------------------------------------

    def _pr_numbers(self) -> list[int]:
        rows = self.conn.execute(
            "SELECT pr FROM pr_heads WHERE repo = ? UNION SELECT pr FROM pull_requests WHERE repo = ?"
            if self.ready else "SELECT pr FROM pr_heads WHERE repo = ?",
            (self.repo, self.repo) if self.ready else (self.repo,)).fetchall()
        return sorted({r["pr"] for r in rows}, reverse=True)

    def _head(self, pr: int) -> str | None:
        row = self.conn.execute("SELECT head_sha FROM pr_heads WHERE repo = ? AND pr = ?", (self.repo, pr)).fetchone()
        return row["head_sha"] if row else None

    def _pull(self, pr: int) -> dict[str, Any] | None:
        if not self.ready:
            return None
        row = self.conn.execute("SELECT * FROM pull_requests WHERE repo = ? AND pr = ?", (self.repo, pr)).fetchone()
        return dict(row) if row else None

    def _ci(self, sha: str | None) -> dict[str, Any]:
        rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM ci_runs WHERE repo = ? AND head_sha = ?", (self.repo, sha or ""))]
        status = ci_status(sha or "", rows)
        return status.model_dump(mode="json")

    def _review(self, pr: int, sha: str | None) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM reviews WHERE repo = ? AND pr = ? AND head_sha = ? AND state = 'current' "
            "ORDER BY revision DESC LIMIT 1", (self.repo, pr, sha or "")).fetchone()
        if row is None:
            return None
        return {**dict(row), "result": _json(row["result"]), "handoffs": _json(row["handoffs"])}

    def _triage(self, pr: int, sha: str | None) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM triage WHERE repo = ? AND pr = ? AND head_sha = ? AND state = 'current' ORDER BY run_id, job_id",
            (self.repo, pr, sha or "")).fetchall()
        return [{**dict(r), "result": _json(r["result"])} for r in rows]

    def _merge_decision(self, pr: int, sha: str | None) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM decisions WHERE repo = ? AND pr = ? AND head_sha = ? AND action = 'merge' AND mode = ? "
            "ORDER BY id DESC LIMIT 1", (self.repo, pr, sha or "", self.mode)).fetchone()
        return {**dict(row), "reasons": _json(row["reasons"]), "labels": _json(row["labels"])} if row else None

    def _approvals(self, pr: int | None = None, state: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM approvals WHERE repo = ? AND mode = ?", [self.repo, self.mode]
        if pr is not None:
            sql, args = sql + " AND pr = ?", [*args, pr]
        if state is not None:
            sql, args = sql + " AND state = ?", [*args, state]
        rows = self.conn.execute(sql + " ORDER BY id DESC", args).fetchall()
        return [{**dict(r), "reasons": _json(r["reasons"]), "ci_snapshot": _json(r["ci_snapshot"]),
                 "result": _json(r["result"])} for r in rows]

    def _merged(self, pr: int, sha: str | None) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM executions WHERE repo = ? AND pr = ? AND head_sha = ? AND action = 'merge' AND mode = ? "
            "AND state = 'succeeded'", (self.repo, pr, sha or "", self.mode)).fetchone()
        return row is not None

    def _status(self, pr: int, sha: str | None, pull: dict[str, Any] | None, decision: dict[str, Any] | None,
                approvals: list[dict[str, Any]], ci: str, reviewed: bool) -> str:
        """One word for where the PR stands, as the dashboard shows it."""
        dry = self.mode == "dry_run"
        if pull and pull.get("state") == "merged":
            return "Merged"
        if pull and pull.get("state") == "closed":
            return "Closed"
        for a in approvals:
            if a["head_sha"] != sha:
                continue
            if a["state"] == "pending":
                return "Needs approval"
            if a["state"] == "rejected":
                return "Rejected"
            if a["state"] == "executed":
                return "Would merge" if dry else "Merged"
        if self._merged(pr, sha):
            return "Would merge" if dry else "Merged"
        if decision is None:
            return "Waiting"
        # The engine blocks a head that is only not ready yet; red CI stays "Blocked".
        rule = decision["rule_id"]
        if decision["outcome"] == "BLOCK" and ci != "failure" and (
                (rule == "MERGE-STALE-SHA" and not reviewed)
                or (rule == "MERGE-CI-NOT-GREEN" and ci in ("pending", "none"))):
            return "Waiting"
        return {"BLOCK": "Blocked", "NEEDS_APPROVAL": "Needs approval", "ALLOW": "Allowed"}[decision["outcome"]]

    def _summary(self, pr: int) -> dict[str, Any]:
        pull = self._pull(pr)
        sha = self._head(pr) or (pull or {}).get("head_sha")
        decision = self._merge_decision(pr, sha)
        review = self._review(pr, sha)
        triage = self._triage(pr, sha)
        approvals = self._approvals(pr)
        updated = self.conn.execute(
            "SELECT MAX(received_at) AS t FROM events WHERE repo = ? AND pr = ?", (self.repo, pr)).fetchone()["t"]
        ci = self._ci(sha)["state"]
        return {
            "number": pr,
            "title": (pull or {}).get("title"),
            "author": (pull or {}).get("author"),
            "head_ref": (pull or {}).get("head_ref"),
            "base_ref": (pull or {}).get("base_ref"),
            "html_url": (pull or {}).get("html_url"),
            "additions": (pull or {}).get("additions"),
            "deletions": (pull or {}).get("deletions"),
            "changed_files": (pull or {}).get("changed_files"),
            "head_sha": sha,
            "ci": ci,
            "review": review["verdict"] if review else None,
            "triage": sorted({t["category"] for t in triage}),
            "status": self._status(pr, sha, pull, decision, approvals, ci, review is not None),
            "rule_id": decision["rule_id"] if decision else None,
            "reasons": decision["reasons"] if decision else [],
            "labels": decision["labels"] if decision else [],
            "updated_at": updated or (pull or {}).get("updated_at"),
        }

    def pull_requests(self) -> list[dict[str, Any]]:
        return [self._summary(pr) for pr in self._pr_numbers()]

    def pull_request(self, pr: int) -> dict[str, Any] | None:
        if pr not in self._pr_numbers():
            return None
        summary = self._summary(pr)
        sha = summary["head_sha"]
        agent_runs = [{**dict(r), "tool_calls": _json(r["tool_calls"]), "output": _json(r["output"])
                       if "output" in r.keys() else None}
                      for r in self.conn.execute("SELECT * FROM agent_runs WHERE repo = ? AND pr = ? ORDER BY id",
                                                 (self.repo, pr))]
        decisions = [{**dict(r), "reasons": _json(r["reasons"]), "labels": _json(r["labels"])}
                     for r in self.conn.execute("SELECT * FROM decisions WHERE repo = ? AND pr = ? AND mode = ? "
                                                "ORDER BY id", (self.repo, pr, self.mode))]
        executions = [{**dict(r), "request": _json(r["request"]), "response": _json(r["response"])}
                      for r in self.conn.execute("SELECT * FROM executions WHERE repo = ? AND pr = ? AND mode = ? "
                                                 "ORDER BY id", (self.repo, pr, self.mode))]
        return {
            **summary,
            "ci_detail": self._ci(sha),
            "review_detail": self._review(pr, sha),
            "triage_detail": self._triage(pr, sha),
            "approvals": self._approvals(pr),
            "decisions": decisions,
            "executions": executions,
            "agent_runs": agent_runs,
            "timeline": self.activity(pr=pr, limit=ACTIVITY_LIMIT)[::-1],  # the newest rows, oldest first
            # the current head only: a later commit may have removed the injected text
            "injection_suspected": self._injection(sha, decisions, self._review(pr, sha)),
            "protected_path": "protected-path" in summary["labels"],
        }

    @staticmethod
    def _injection(sha: str | None, decisions: list[dict[str, Any]], review: dict[str, Any] | None) -> bool:
        if review and ((review["result"] or {}).get("injection") or {}).get("suspected"):
            return True  # with red or pending CI the merge rules never reach MERGE-INJECTION
        return any("prompt-injection-suspected" in (d["labels"] or []) or
                   d["rule_id"] in ("MERGE-INJECTION", "REVIEW-INJECTION")
                   for d in decisions if d["head_sha"] == sha)

    # -- approvals -----------------------------------------------------------------------------------

    def approvals(self) -> dict[str, list[dict[str, Any]]]:
        titles = {pr: (self._pull(pr) or {}).get("title") for pr in self._pr_numbers()}
        rows = [{**a, "title": titles.get(a["pr"])} for a in self._approvals()]
        return {"pending": [a for a in rows if a["state"] == "pending"],
                "resolved": [a for a in rows if a["state"] != "pending"]}

    # -- activity ------------------------------------------------------------------------------------

    def activity(self, *, kind: str | None = None, pr: int | None = None, limit: int = 100,
                 before: int | None = None, newest_first: bool = True) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        sql, args = "SELECT * FROM audit_log WHERE (repo = ? OR repo IS NULL)", [self.repo]
        if kind:
            sql, args = sql + " AND kind = ?", [*args, kind]
        if pr is not None:
            sql, args = sql + " AND pr = ?", [*args, pr]
        if before is not None:
            sql, args = sql + " AND id < ?", [*args, before]
        # rows written in the other mode (shouldn't exist in this file) are left out; webhook rows have no mode
        sql, args = sql + " AND (mode IS NULL OR mode = ?)", [*args, self.mode]
        sql += f" ORDER BY id {'DESC' if newest_first else 'ASC'} LIMIT ?"
        rows = self.conn.execute(sql, [*args, min(max(limit, 1), ACTIVITY_LIMIT)]).fetchall()
        return [{**dict(r), "detail": _json(r["detail"])} for r in rows]

    # -- overview ------------------------------------------------------------------------------------

    def overview(self) -> dict[str, Any]:
        prs = self.pull_requests()
        runs = [] if not self.ready else [
            {**dict(r), "output": None} for r in self.conn.execute(
                "SELECT id, delivery_id, pr, head_sha, role, model, total_tokens, latency_ms, error, created_at "
                "FROM agent_runs WHERE repo = ? ORDER BY id DESC LIMIT 5", (self.repo,))]
        pending = self.approvals()["pending"]
        return {
            "counts": {
                "pull_requests": len(prs),
                "awaiting_approval": len(pending),
                "ci_failures": sum(1 for p in prs if p["ci"] == "failure"),
                "blocked": sum(1 for p in prs if p["status"] == "Blocked"),
            },
            "pending": pending,
            "agent_runs": runs,
            "recent": prs[:5],
        }
