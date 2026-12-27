"""SQLite shared state, one row set per (repo, PR, head SHA).

Only masked agent output is stored: no patches, job logs or PR descriptions. Every write is a short
transaction, never held open across an LLM call.

`proposals` describe what Shipyard *proposed*. What the policy engine decided is in `decisions`, and
what the executor did in `executions`, keyed by (idempotency key, mode): a dry run can never make a
live run think something was already done.

Staleness: when the live PR head is X, every current row of that PR for another SHA (triage, review,
proposals, pending approvals) is marked `stale`. Results of a new SHA never mix with an old one.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from shipyard.redact import mask_secrets, mask_strings

REVIVABLE = {"proposed", "stale", "withdrawn"}  # proposal states a newer event may bring back
SCHEMA_VERSION = 3


class StateSchemaError(RuntimeError):
    """The state file was written by an incompatible version."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    delivery_id TEXT PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL, kind TEXT NOT NULL,
    action TEXT NOT NULL, head_sha TEXT NOT NULL, received_at TEXT NOT NULL, outcome TEXT
);
CREATE TABLE IF NOT EXISTS pr_heads (
    repo TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, pr)
);
CREATE TABLE IF NOT EXISTS ci_runs (
    repo TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL, run_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL, workflow_id INTEGER, workflow TEXT, status TEXT, conclusion TEXT,
    created_at TEXT, recorded_at TEXT NOT NULL,
    PRIMARY KEY (repo, run_id, attempt)
);
CREATE TABLE IF NOT EXISTS triage (
    repo TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL, run_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL, job_id INTEGER NOT NULL, category TEXT NOT NULL, result TEXT NOT NULL,
    failed INTEGER NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'current', created_at TEXT NOT NULL,
    PRIMARY KEY (repo, pr, run_id, attempt, job_id)
);
CREATE TABLE IF NOT EXISTS reviews (
    repo TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL, revision INTEGER NOT NULL,
    verdict TEXT NOT NULL, complete INTEGER NOT NULL, handoffs TEXT NOT NULL, result TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'current', created_at TEXT NOT NULL,
    PRIMARY KEY (repo, pr, head_sha, revision)
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, repo TEXT NOT NULL, pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL, source TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'proposed', created_at TEXT NOT NULL, stale_at TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY, proposal_key TEXT NOT NULL, repo TEXT NOT NULL, pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'dry_run', action TEXT NOT NULL DEFAULT 'merge',
    rule_id TEXT, reasons TEXT NOT NULL DEFAULT '[]', ci_snapshot TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'pending', decided_by TEXT, decision_reason TEXT, decided_at TEXT,
    result TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, delivery_id TEXT, repo TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL,
    proposal_key TEXT, action TEXT NOT NULL, outcome TEXT NOT NULL, rule_id TEXT NOT NULL, reasons TEXT NOT NULL,
    labels TEXT NOT NULL, mode TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, mode TEXT NOT NULL, repo TEXT NOT NULL, pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL, action TEXT NOT NULL, proposal_key TEXT, request TEXT, state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1, response TEXT, error TEXT, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (key, mode)
);
CREATE TABLE IF NOT EXISTS agent_runs (
    id INTEGER PRIMARY KEY, delivery_id TEXT NOT NULL, repo TEXT NOT NULL, pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL, role TEXT NOT NULL, model TEXT NOT NULL, prompt_tokens INTEGER,
    completion_tokens INTEGER, total_tokens INTEGER, latency_ms INTEGER NOT NULL, tool_calls TEXT NOT NULL,
    error TEXT, created_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def dump(data: Any, secrets: set[str] | frozenset[str] = frozenset()) -> str:
    """JSON with every string masked, so nothing secret reaches the database file."""
    return json.dumps(mask_strings(data, secrets), ensure_ascii=False, sort_keys=True)


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None)  # autocommit; transactions are explicit
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        has_tables = self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone() is not None
        if has_tables and version != SCHEMA_VERSION:
            self.db.close()
            raise StateSchemaError(
                f"{path} was created by an older Shipyard (state schema v{version}, now v{SCHEMA_VERSION}). It only "
                "holds dry-run state: delete it, or pass another file with --db.")
        self.db.executescript(SCHEMA)
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def close(self) -> None:
        self.db.close()

    # -- events ---------------------------------------------------------------------------------

    def event_seen(self, delivery_id: str) -> bool:
        row = self.db.execute("SELECT outcome FROM events WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return row is not None and row["outcome"] is not None

    def record_event(self, delivery_id: str, repo: str, pr: int, kind: str, action: str, sha: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO events (delivery_id, repo, pr, kind, action, head_sha, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (delivery_id, repo, pr, kind, action, sha, now()))

    def finish_event(self, delivery_id: str, outcome: dict[str, Any]) -> None:
        self.db.execute("UPDATE events SET outcome = ? WHERE delivery_id = ?", (dump(outcome), delivery_id))

    # -- heads and staleness ----------------------------------------------------------------------

    def set_head(self, repo: str, pr: int, head_sha: str) -> dict[str, int]:
        """Record the live head and mark every current row of other SHAs stale. Returns counts."""
        counts: dict[str, int] = {}
        stamp = now()
        with self.tx() as db:
            db.execute("INSERT INTO pr_heads (repo, pr, head_sha, updated_at) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT (repo, pr) DO UPDATE SET head_sha = excluded.head_sha, "
                       "updated_at = excluded.updated_at", (repo, pr, head_sha, stamp))
            for table in ("triage", "reviews"):
                counts[table] = db.execute(
                    f"UPDATE {table} SET state = 'stale' WHERE repo = ? AND pr = ? AND head_sha != ? "
                    "AND state = 'current'", (repo, pr, head_sha)).rowcount
            counts["proposals"] = db.execute(
                "UPDATE proposals SET state = 'stale', stale_at = ? WHERE repo = ? AND pr = ? AND head_sha != ? "
                "AND state = 'proposed'", (stamp, repo, pr, head_sha)).rowcount
            counts["approvals"] = db.execute(
                "UPDATE approvals SET state = 'stale', updated_at = ? WHERE repo = ? AND pr = ? AND head_sha != ? "
                "AND state = 'pending'", (stamp, repo, pr, head_sha)).rowcount
        return {k: v for k, v in counts.items() if v}

    def head(self, repo: str, pr: int) -> str | None:
        row = self.db.execute("SELECT head_sha FROM pr_heads WHERE repo = ? AND pr = ?", (repo, pr)).fetchone()
        return row["head_sha"] if row else None

    # -- CI ---------------------------------------------------------------------------------------

    def record_ci_run(self, repo: str, pr: int, sha: str, run: Any) -> None:
        self.db.execute(
            "INSERT INTO ci_runs (repo, pr, head_sha, run_id, attempt, workflow_id, workflow, status, conclusion, "
            "created_at, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (repo, run_id, attempt) DO UPDATE SET status = excluded.status, "
            "conclusion = excluded.conclusion, recorded_at = excluded.recorded_at",
            (repo, pr, sha, run.id, run.run_attempt, run.workflow_id, run.name, run.status, run.conclusion,
             run.created_at, now()))

    def ci_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM ci_runs WHERE repo = ? AND head_sha = ? ORDER BY run_id, attempt",
                               (repo, sha)).fetchall()
        return [dict(r) for r in rows]

    # -- triage -----------------------------------------------------------------------------------

    def has_triage(self, repo: str, pr: int, run_id: int, attempt: int, job_id: int, max_tries: int = 2) -> bool:
        """A usable triage exists: current, and not a model failure (failures are retried up to `max_tries`).

        Keyed per PR too: two open PRs can share a head SHA, and each gets its own triage rows."""
        row = self.db.execute("SELECT failed, tries, state FROM triage WHERE repo = ? AND pr = ? AND run_id = ? "
                              "AND attempt = ? AND job_id = ?", (repo, pr, run_id, attempt, job_id)).fetchone()
        return row is not None and row["state"] == "current" and (not row["failed"] or row["tries"] >= max_tries)

    def save_triage(self, repo: str, pr: int, sha: str, result: Any, secrets: set[str]) -> None:
        failed = bool(result.trace) and result.trace[-1].error is not None
        self.db.execute(
            "INSERT INTO triage (repo, pr, head_sha, run_id, attempt, job_id, category, result, failed, state, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'current', ?) "
            "ON CONFLICT (repo, pr, run_id, attempt, job_id) DO UPDATE SET head_sha = excluded.head_sha, "
            "category = excluded.category, result = excluded.result, failed = excluded.failed, "
            "tries = triage.tries + 1, state = 'current', created_at = excluded.created_at",
            (repo, pr, sha, result.run_id, result.run_attempt, result.job_id, result.category,
             dump(result.model_dump(mode="json"), secrets), int(failed), now()))

    def max_attempt(self, repo: str, run_id: int) -> int:
        row = self.db.execute("SELECT MAX(attempt) AS n FROM ci_runs WHERE repo = ? AND run_id = ?",
                              (repo, run_id)).fetchone()
        return row["n"] or 0

    def triage_for(self, repo: str, pr: int, sha: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT result FROM triage WHERE repo = ? AND pr = ? AND head_sha = ? "
                               "AND state = 'current' ORDER BY run_id, attempt, job_id", (repo, pr, sha)).fetchall()
        return [json.loads(r["result"]) for r in rows]

    # -- reviews ----------------------------------------------------------------------------------

    def save_review(self, repo: str, pr: int, sha: str, result: Any, handoffs: list[dict], secrets: set[str]) -> int:
        """Store a review as the next revision for this SHA; earlier revisions become `superseded`."""
        with self.tx() as db:
            row = db.execute("SELECT COALESCE(MAX(revision), 0) AS n FROM reviews WHERE repo = ? AND pr = ? "
                             "AND head_sha = ?", (repo, pr, sha)).fetchone()
            revision = row["n"] + 1
            db.execute("UPDATE reviews SET state = 'superseded' WHERE repo = ? AND pr = ? AND head_sha = ? "
                       "AND state = 'current'", (repo, pr, sha))
            # The older revision's proposals (its review, its labels, the merge based on its verdict) are
            # replaced by the new revision's: one review per commit is ever proposed.
            self._retire_merges(db, repo, pr, sha, "superseded")
            self._retire(db, "SELECT key FROM proposals WHERE repo = ? AND pr = ? AND head_sha = ? "
                             "AND source = 'pr_review' AND state = 'proposed'", (repo, pr, sha), "superseded")
            db.execute(
                "INSERT INTO reviews (repo, pr, head_sha, revision, verdict, complete, handoffs, result, state, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'current', ?)",
                (repo, pr, sha, revision, result.verdict, int(result.complete), dump(handoffs, secrets),
                 dump(result.model_dump(mode="json"), secrets), now()))
        return revision

    def mark_review_stale(self, repo: str, pr: int, sha: str) -> None:
        self.db.execute("UPDATE reviews SET state = 'stale' WHERE repo = ? AND pr = ? AND head_sha = ? "
                        "AND state = 'current'", (repo, pr, sha))

    def review_for(self, repo: str, pr: int, sha: str) -> dict[str, Any] | None:
        """The current review of this SHA: {head_sha, revision, complete, handoffs, result}."""
        row = self.db.execute("SELECT * FROM reviews WHERE repo = ? AND pr = ? AND head_sha = ? AND state = 'current' "
                              "ORDER BY revision DESC LIMIT 1", (repo, pr, sha)).fetchone()
        if row is None:
            return None
        return {"head_sha": row["head_sha"], "revision": row["revision"], "complete": bool(row["complete"]),
                "handoffs": json.loads(row["handoffs"]), "result": json.loads(row["result"])}

    def review_revisions(self, repo: str, pr: int, sha: str) -> int:
        row = self.db.execute("SELECT COUNT(*) AS n FROM reviews WHERE repo = ? AND pr = ? AND head_sha = ?",
                              (repo, pr, sha)).fetchone()
        return row["n"]

    # -- proposals and approvals ------------------------------------------------------------------

    def add_proposal(self, key: str, repo: str, pr: int, sha: str, source: str, action: str,
                     payload: dict[str, Any], secrets: set[str] = frozenset()) -> str:
        """Insert or refresh one proposal per key. Returns "inserted", "updated" or "unchanged".

        A proposal that was proposed, stale or withdrawn is brought back with the new payload (facts can
        change on the same SHA, e.g. an edited description). Any other state is final and left alone.
        A changed payload invalidates pending approvals of that proposal: they approved something else.
        """
        body = dump(payload, secrets)
        with self.tx() as db:
            row = db.execute("SELECT state, payload FROM proposals WHERE key = ?", (key,)).fetchone()
            if row is None:
                db.execute("INSERT INTO proposals (key, repo, pr, head_sha, source, action, payload, created_at) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (key, repo, pr, sha, source, action, body, now()))
                return "inserted"
            # The summary follows the facts: its text can return to an earlier one (green, red, green).
            revivable = REVIVABLE | ({"superseded"} if action == "update_summary_comment" else set())
            if row["state"] not in revivable or (row["state"] == "proposed" and row["payload"] == body):
                return "unchanged"
            db.execute("UPDATE proposals SET payload = ?, state = 'proposed', stale_at = NULL WHERE key = ?",
                       (body, key))
            if row["payload"] != body:
                db.execute("UPDATE approvals SET state = 'stale', updated_at = ? WHERE proposal_key = ? "
                           "AND state = 'pending'", (now(), key))
            return "updated"

    def proposal(self, key: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM proposals WHERE key = ?", (key,)).fetchone()
        return {**dict(row), "payload": json.loads(row["payload"])} if row else None

    def has_proposal(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM proposals WHERE key = ? AND state = 'proposed'", (key,)).fetchone() \
            is not None

    def withdraw_merges(self, repo: str, pr: int, sha: str) -> int:
        """The merge conditions no longer hold for this SHA (e.g. a re-run failed): withdraw its merge proposal."""
        with self.tx() as db:
            return self._retire_merges(db, repo, pr, sha, "withdrawn")

    @classmethod
    def _retire_merges(cls, db: sqlite3.Connection, repo: str, pr: int, sha: str, state: str) -> int:
        return cls._retire(db, "SELECT key FROM proposals WHERE repo = ? AND pr = ? AND head_sha = ? "
                               "AND action = 'merge' AND state = 'proposed'", (repo, pr, sha), state)

    @staticmethod
    def _retire(db: sqlite3.Connection, select_keys: str, args: tuple, state: str) -> int:
        """Move the selected proposals to `state` and invalidate their pending approvals."""
        keys = [r["key"] for r in db.execute(select_keys, args)]
        stamp = now()
        for key in keys:
            db.execute("UPDATE proposals SET state = ?, stale_at = ? WHERE key = ?", (state, stamp, key))
            db.execute("UPDATE approvals SET state = 'stale', updated_at = ? WHERE proposal_key = ? "
                       "AND state = 'pending'", (stamp, key))
        return len(keys)

    def supersede_summaries(self, repo: str, pr: int, keep_key: str) -> int:
        """Only the newest summary text is worth posting: older ones of this PR are superseded."""
        with self.tx() as db:
            return self._retire(db, "SELECT key FROM proposals WHERE repo = ? AND pr = ? AND key != ? "
                                    "AND action = 'update_summary_comment' AND state = 'proposed'",
                                (repo, pr, keep_key), "superseded")

    def supersede_triage(self, repo: str, pr: int, sha: str, latest: set[tuple[int, int]]) -> int:
        """Triage of a run attempt that a newer attempt or run replaced no longer applies, nor do its proposals."""
        with self.tx() as db:
            rows = db.execute("SELECT run_id, attempt, job_id FROM triage WHERE repo = ? AND pr = ? AND head_sha = ? "
                              "AND state = 'current'", (repo, pr, sha)).fetchall()
            old = [r for r in rows if (r["run_id"], r["attempt"]) not in latest]
            for r in old:
                db.execute("UPDATE triage SET state = 'superseded' WHERE repo = ? AND pr = ? AND run_id = ? "
                           "AND attempt = ? AND job_id = ?", (repo, pr, r["run_id"], r["attempt"], r["job_id"]))
                self._retire(db, "SELECT key FROM proposals WHERE repo = ? AND pr = ? AND head_sha = ? "
                                 "AND source = 'ci_triage' AND state = 'proposed' AND key LIKE ?",
                             (repo, pr, sha, f"%:triage:{r['run_id']}.{r['attempt']}.{r['job_id']}:%"), "superseded")
            return len(old)

    def proposals(self, repo: str, pr: int, sha: str | None = None, state: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM proposals WHERE repo = ? AND pr = ?", [repo, pr]
        if sha is not None:
            sql, args = sql + " AND head_sha = ?", [*args, sha]
        if state is not None:
            sql, args = sql + " AND state = ?", [*args, state]
        rows = self.db.execute(sql + " ORDER BY id", args).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def queue_approval(self, proposal_key: str, repo: str, pr: int, sha: str, *, mode: str = "dry_run",
                       action: str = "merge", rule_id: str | None = None, reasons: list[str] = (),
                       ci_snapshot: list[dict[str, Any]] = ()) -> tuple[int, bool]:
        """Get or create the approval request of a proposal. Returns (id, created).

        - A rejection is final for the commit: no new request for that (repo, PR, SHA, action), even when a
          new review revision proposes the merge again.
        - A pending, approved or executed request of this proposal is returned as it is.
        - After `stale` (new push, or the facts changed), `refused` (the policy said no when it was
          approved) or `failed` (the merge call failed), a new request is created: the facts may have
          changed back. The merge's idempotency key still prevents a second merge.
        A new push stales pending approvals like everything else (`set_head`)."""
        with self.tx() as db:
            row = db.execute("SELECT id FROM approvals WHERE repo = ? AND pr = ? AND head_sha = ? AND action = ? "
                             "AND mode = ? AND state = 'rejected' ORDER BY id DESC LIMIT 1",
                             (repo, pr, sha, action, mode)).fetchone()
            row = row or db.execute("SELECT id FROM approvals WHERE proposal_key = ? AND mode = ? AND state IN "
                                    "('pending', 'approved', 'executed') ORDER BY id DESC LIMIT 1",
                                    (proposal_key, mode)).fetchone()
            if row is not None:
                return row["id"], False
            stamp = now()
            cursor = db.execute(
                "INSERT INTO approvals (proposal_key, repo, pr, head_sha, mode, action, rule_id, reasons, ci_snapshot, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (proposal_key, repo, pr, sha, mode, action, rule_id, dump(list(reasons)), dump(list(ci_snapshot)),
                 stamp, stamp))
            return cursor.lastrowid, True

    def approval(self, approval_id: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return self._approval_row(row) if row else None

    def approvals(self, repo: str, pr: int | None = None, state: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM approvals WHERE repo = ?", [repo]
        if pr is not None:
            sql, args = sql + " AND pr = ?", [*args, pr]
        if state is not None:
            sql, args = sql + " AND state = ?", [*args, state]
        return [self._approval_row(r) for r in self.db.execute(sql + " ORDER BY id", args).fetchall()]

    @staticmethod
    def _approval_row(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["reasons"] = json.loads(out["reasons"])
        out["ci_snapshot"] = json.loads(out["ci_snapshot"])
        out["result"] = json.loads(out["result"]) if out["result"] else None
        return out

    def transition_approval(self, approval_id: int, from_state: str, to_state: str, *, by: str | None = None,
                            reason: str | None = None, result: dict[str, Any] | None = None) -> bool:
        """Compare-and-set: only one caller can move an approval out of `from_state`. Records who, when, why."""
        stamp = now()
        sets, args = ["state = ?", "updated_at = ?"], [to_state, stamp]
        if by is not None:
            sets += ["decided_by = ?", "decided_at = ?"]
            args += [by, stamp]
        if reason is not None:
            sets.append("decision_reason = ?")
            args.append(mask_secrets(reason))
        if result is not None:
            sets.append("result = ?")
            args.append(dump(result))
        cursor = self.db.execute(f"UPDATE approvals SET {', '.join(sets)} WHERE id = ? AND state = ?",
                                 (*args, approval_id, from_state))
        return cursor.rowcount == 1

    # -- policy decisions and executions ------------------------------------------------------------

    def record_decision(self, repo: str, pr: int, sha: str, action: str, decision: Any, *, mode: str,
                        proposal_key: str | None = None, delivery_id: str | None = None) -> None:
        """Audit trail: every decision the policy engine made, including BLOCKs.

        The same decision about the same proposal is recorded once, not again on every event."""
        reasons, labels = dump(decision.reasons), dump(decision.labels)
        last = self.db.execute(
            "SELECT outcome, rule_id, reasons, labels, head_sha FROM decisions WHERE proposal_key IS ? AND action = ? "
            "AND mode = ? AND repo = ? AND pr = ? ORDER BY id DESC LIMIT 1", (proposal_key, action, mode, repo, pr)).fetchone()
        if last is not None and tuple(last) == (decision.outcome, decision.rule_id, reasons, labels, sha):
            return
        self.db.execute(
            "INSERT INTO decisions (delivery_id, repo, pr, head_sha, proposal_key, action, outcome, rule_id, reasons, "
            "labels, mode, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (delivery_id, repo, pr, sha, proposal_key, action, decision.outcome, decision.rule_id, reasons, labels,
             mode, now()))

    def decisions(self, repo: str, pr: int) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM decisions WHERE repo = ? AND pr = ? ORDER BY id", (repo, pr)).fetchall()
        return [{**dict(r), "reasons": json.loads(r["reasons"]), "labels": json.loads(r["labels"])} for r in rows]

    def claim_execution(self, key: str, mode: str, repo: str, pr: int, sha: str, action: str,
                        proposal_key: str | None, request: dict[str, Any] | None, max_attempts: int = 3,
                        force: bool = False) -> str:
        """Claim an idempotency key before writing. Returns:

        - "claimed": go ahead (new key, or an earlier attempt failed with an error GitHub reported);
        - "done": already succeeded, skip;
        - "in_doubt": an earlier attempt started and never finished (crash or timeout): the caller must
          check GitHub before sending again;
        - "gave_up": failed `max_attempts` times.

        `force` claims a succeeded key again (the summary comment, whose text can return to an earlier one).
        """
        stamp = now()
        with self.tx() as db:
            row = db.execute("SELECT state, attempts FROM executions WHERE key = ? AND mode = ?", (key, mode)).fetchone()
            if row is None:
                db.execute("INSERT INTO executions (key, mode, repo, pr, head_sha, action, proposal_key, request, state, "
                           "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'started', ?, ?)",
                           (key, mode, repo, pr, sha, action, proposal_key, dump(request), stamp, stamp))
                return "claimed"
            if row["state"] == "succeeded" and not force:
                return "done"
            if row["state"] == "started":
                return "in_doubt"
            if row["state"] == "failed" and row["attempts"] >= max_attempts:
                return "gave_up"
            db.execute("UPDATE executions SET state = 'started', attempts = attempts + 1, request = ?, error = NULL, "
                       "updated_at = ? WHERE key = ? AND mode = ?", (dump(request), stamp, key, mode))
            return "claimed"

    def finish_execution(self, key: str, mode: str, state: str, *, response: Any = None, error: str | None = None,
                         request: dict[str, Any] | None = None) -> None:
        """`state` is "succeeded" or "failed" (GitHub answered with an error, so nothing was written).
        `request` is the request as the writer built it (masked), for the audit trail."""
        self.db.execute("UPDATE executions SET state = ?, response = ?, error = ?, request = COALESCE(?, request), "
                        "updated_at = ? WHERE key = ? AND mode = ?",
                        (state, dump(response) if response is not None else None,
                         mask_secrets(error) if error else None, dump(request) if request is not None else None,
                         datetime.now(UTC).isoformat(timespec="microseconds"), key, mode))  # orders last_execution

    def last_execution(self, repo: str, pr: int, action: str, mode: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM executions WHERE repo = ? AND pr = ? AND action = ? AND mode = ? "
                              "ORDER BY updated_at DESC, id DESC LIMIT 1", (repo, pr, action, mode)).fetchone()
        return dict(row) if row else None

    def execution(self, key: str, mode: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM executions WHERE key = ? AND mode = ?", (key, mode)).fetchone()
        return dict(row) if row else None

    def executions(self, repo: str, pr: int, mode: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM executions WHERE repo = ? AND pr = ?", [repo, pr]
        if mode is not None:
            sql, args = sql + " AND mode = ?", [*args, mode]
        rows = self.db.execute(sql + " ORDER BY id", args).fetchall()
        return [{**dict(r), "request": json.loads(r["request"]) if r["request"] else None} for r in rows]

    # -- observability ----------------------------------------------------------------------------

    def record_agent_runs(self, delivery_id: str, repo: str, pr: int, sha: str, trace: list[Any]) -> None:
        stamp = now()
        self.db.executemany(
            "INSERT INTO agent_runs (delivery_id, repo, pr, head_sha, role, model, prompt_tokens, completion_tokens, "
            "total_tokens, latency_ms, tool_calls, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(delivery_id, repo, pr, sha, c.role, c.model, c.prompt_tokens, c.completion_tokens, c.total_tokens,
              c.latency_ms, json.dumps(c.tool_calls), mask_secrets(c.error) if c.error else None, stamp)
             for c in trace])

    def agent_runs(self, repo: str, pr: int) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM agent_runs WHERE repo = ? AND pr = ? ORDER BY id", (repo, pr)).fetchall()
        return [dict(r) for r in rows]
