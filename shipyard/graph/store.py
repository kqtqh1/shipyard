"""SQLite shared state, one row set per (repo, PR, head SHA).

Only masked agent output is stored: no patches, job logs or PR descriptions. Every write is a short
transaction, never held open across an LLM call.

`proposals` describe what Shipyard *proposed*. What the policy engine decided is in `decisions`, and
what the executor did in `executions`, keyed by (idempotency key, mode): a dry run can never make a
live run think something was already done.

Staleness: when the live PR head is X, every current row of that PR for another SHA (triage, review,
proposals, pending approvals) is marked `stale`. Results of a new SHA never mix with an old one.

`deliveries` is the webhook's dedupe log (one row per accepted `X-GitHub-Delivery`, including ignored
ones; a `ping` is answered without a row), and `reruns` follows each re-run Shipyard requested until its new attempt finishes.

`audit_log` is the append-only audit trail (shipyard/audit/ reads it): every delivery, agent run,
policy decision, executor outcome and human approval or rejection, each with its delivery ID and
commit SHA where there is one. Rows are only ever inserted, and their details are masked like every
other value here. `pull_requests` keeps each PR's title, author, branches and size for the dashboard.

A dry run and a live run never share a file (see shipyard/runtime.py): reviews and proposals are not
split by mode, so a dry run with `--fresh` must not touch the live state.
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
SCHEMA_VERSION = 5
MIGRATABLE = {3, 4}  # v3 -> v4 -> v5 only add tables and one column (agent_runs.output)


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
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY, event TEXT NOT NULL, action TEXT, received_at TEXT NOT NULL, raw_path TEXT,
    status TEXT NOT NULL, detail TEXT, attempts INTEGER NOT NULL DEFAULT 0, pr INTEGER, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reruns (
    repo TEXT NOT NULL, run_id INTEGER NOT NULL, mode TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL,
    workflow TEXT, from_attempt INTEGER NOT NULL, jobs TEXT NOT NULL, suggested_fix TEXT, requested_at TEXT NOT NULL,
    outcome TEXT NOT NULL, outcome_attempt INTEGER, outcome_conclusion TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, run_id, mode)
);
CREATE TABLE IF NOT EXISTS agent_runs (
    id INTEGER PRIMARY KEY, delivery_id TEXT NOT NULL, repo TEXT NOT NULL, pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL, role TEXT NOT NULL, model TEXT NOT NULL, prompt_tokens INTEGER,
    completion_tokens INTEGER, total_tokens INTEGER, latency_ms INTEGER NOT NULL, tool_calls TEXT NOT NULL,
    error TEXT, created_at TEXT NOT NULL, output TEXT
);
CREATE TABLE IF NOT EXISTS pull_requests (
    repo TEXT NOT NULL, pr INTEGER NOT NULL, title TEXT NOT NULL, author TEXT, head_ref TEXT, base_ref TEXT,
    head_sha TEXT NOT NULL, state TEXT, draft INTEGER NOT NULL DEFAULT 0, additions INTEGER, deletions INTEGER,
    changed_files INTEGER, html_url TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, pr)
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, action TEXT NOT NULL, outcome TEXT,
    mode TEXT, delivery_id TEXT, repo TEXT, pr INTEGER, head_sha TEXT, actor TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_log_pr ON audit_log (repo, pr, id);
"""
AUDIT_KINDS = ("webhook", "agent", "policy", "execution", "human")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def dump(data: Any, secrets: set[str] | frozenset[str] = frozenset()) -> str:
    """JSON with every string masked, so nothing secret reaches the database file."""
    return json.dumps(mask_strings(data, secrets), ensure_ascii=False, sort_keys=True)


class Store:
    def __init__(self, path: str | Path = ":memory:", *, any_thread: bool = False):
        """`any_thread`: the connection may be used from several threads, one at a time (the caller
        serializes; the webhook app does with a lock)."""
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # autocommit (transactions are explicit); the webhook server opens a second connection to the same
        # file, so wait for a lock instead of failing at once.
        self.db = sqlite3.connect(str(path), isolation_level=None, timeout=30, check_same_thread=not any_thread)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self.db.execute("PRAGMA journal_mode = WAL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        has_tables = self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone() is not None
        if has_tables and version != SCHEMA_VERSION and version not in MIGRATABLE:
            self.db.close()
            raise StateSchemaError(
                f"{path} was written by another Shipyard version (state schema v{version}, now v{SCHEMA_VERSION}). "
                "A dry-run state file can be deleted. A live one holds idempotency keys and approvals: keep it, "
                "and pass another file with --db.")
        self.db.executescript(SCHEMA)
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(agent_runs)")}
        if "output" not in columns:  # a v3 or v4 file: CREATE TABLE IF NOT EXISTS doesn't add columns
            self.db.execute("ALTER TABLE agent_runs ADD COLUMN output TEXT")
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

    # -- audit trail --------------------------------------------------------------------------------

    def audit(self, kind: str, action: str, *, outcome: str | None = None, repo: str | None = None,
              pr: int | None = None, sha: str | None = None, delivery_id: str | None = None, actor: str | None = None,
              mode: str | None = None, detail: Any = None, secrets: set[str] | frozenset[str] = frozenset()) -> None:
        """Append one audit row. `kind` is one of AUDIT_KINDS; `detail` is masked like every stored value."""
        if kind not in AUDIT_KINDS:
            raise ValueError(f"unknown audit kind {kind!r}")
        self.db.execute(
            "INSERT INTO audit_log (at, kind, action, outcome, mode, delivery_id, repo, pr, head_sha, actor, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(UTC).isoformat(timespec="milliseconds"), kind, mask_secrets(action),
             mask_secrets(outcome) if outcome else outcome, mode, delivery_id, repo, pr, sha,
             mask_secrets(actor) if actor else actor, dump(detail, secrets) if detail is not None else None))

    # -- pull requests ------------------------------------------------------------------------------

    def save_pull(self, repo: str, pr: Any, secrets: set[str] | frozenset[str] = frozenset()) -> None:
        """What the dashboard shows about a PR (a handler PRSnapshot), title masked."""
        self.db.execute(
            "INSERT INTO pull_requests (repo, pr, title, author, head_ref, base_ref, head_sha, state, draft, additions, "
            "deletions, changed_files, html_url, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (repo, pr) DO UPDATE SET title = excluded.title, author = excluded.author, "
            "head_ref = excluded.head_ref, base_ref = excluded.base_ref, head_sha = excluded.head_sha, "
            "state = excluded.state, draft = excluded.draft, additions = excluded.additions, "
            "deletions = excluded.deletions, changed_files = excluded.changed_files, html_url = excluded.html_url, "
            "updated_at = excluded.updated_at",
            (repo, pr.number, mask_strings(pr.title, secrets), pr.author, pr.head_ref, pr.base_ref, pr.head_sha,
             "merged" if pr.merged else pr.state, int(pr.draft), pr.additions, pr.deletions,
             pr.changed_files if pr.changed_files is not None else len(pr.files), pr.html_url, now()))

    # -- events ---------------------------------------------------------------------------------

    def event_seen(self, delivery_id: str) -> bool:
        row = self.db.execute("SELECT outcome FROM events WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return row is not None and row["outcome"] is not None

    def record_event(self, delivery_id: str, repo: str, pr: int, kind: str, action: str, sha: str) -> None:
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO events (delivery_id, repo, pr, kind, action, head_sha, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (delivery_id, repo, pr, kind, action, sha, now()))
        if cursor.rowcount:
            self.audit("webhook", f"{kind}.{action}", outcome="processing", repo=repo, pr=pr, sha=sha,
                       delivery_id=delivery_id)

    def finish_event(self, delivery_id: str, outcome: dict[str, Any]) -> None:
        self.db.execute("UPDATE events SET outcome = ? WHERE delivery_id = ?", (dump(outcome), delivery_id))

    def head_actions(self, repo: str, pr: int, sha: str) -> set[str]:
        """The `pull_request` actions GitHub delivered for this head. `shipyard run` builds a synthetic
        "opened" event, so its rows (delivery ID `cli-...`) don't count."""
        rows = self.db.execute("SELECT DISTINCT action FROM events WHERE repo = ? AND pr = ? AND head_sha = ? "
                               "AND kind = 'pull_request' AND delivery_id NOT LIKE 'cli-%'", (repo, pr, sha))
        return {r["action"] for r in rows}

    def retire_pull(self, repo: str, pr: int, reason: str) -> int:
        """The PR is no longer open: nothing proposed or waiting for a human applies any more."""
        self.db.execute("UPDATE proposals SET state = 'stale', stale_at = ? WHERE repo = ? AND pr = ? "
                        "AND state = 'proposed'", (now(), repo, pr))
        pending = self.db.execute("SELECT id FROM approvals WHERE repo = ? AND pr = ? AND state = 'pending'",
                                  (repo, pr)).fetchall()
        return sum(self.transition_approval(r["id"], "pending", "withdrawn", reason=reason) for r in pending)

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
        if cursor.rowcount == 1 and by is None and to_state in ("stale", "refused", "withdrawn"):
            # Shipyard itself retired a pending approval; a human's own decisions are audited by the executor.
            row = self.db.execute("SELECT repo, pr, head_sha, mode FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            self.audit("policy", "approval", outcome=to_state, repo=row["repo"], pr=row["pr"], sha=row["head_sha"],
                       mode=row["mode"], detail={"approval_id": approval_id, "reason": reason})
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
        self.audit("policy", action, outcome=decision.outcome, repo=repo, pr=pr, sha=sha, delivery_id=delivery_id,
                   mode=mode, detail={"rule_id": decision.rule_id, "reasons": list(decision.reasons),
                                      "labels": list(decision.labels), "proposal_key": proposal_key})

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
                         request: dict[str, Any] | None = None, uncount: bool = False) -> None:
        """`state` is "succeeded" or "failed" (GitHub answered with an error, so nothing was written).
        `request` is the request as the writer built it (masked), for the audit trail. `uncount`: the
        attempt doesn't count towards `max_attempts` (a rate limit: GitHub refused before doing anything)."""
        self.db.execute("UPDATE executions SET state = ?, response = ?, error = ?, request = COALESCE(?, request), "
                        "updated_at = ?, attempts = MAX(attempts - ?, 0) WHERE key = ? AND mode = ?",
                        (state, dump(response) if response is not None else None,
                         mask_secrets(error) if error else None, dump(request) if request is not None else None,
                         datetime.now(UTC).isoformat(timespec="microseconds"), int(uncount), key, mode))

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

    # -- webhook deliveries -----------------------------------------------------------------------

    def accept_delivery(self, delivery_id: str, event: str, action: str | None, received_at: str,
                        raw_path: str | None) -> str:
        """Dedupe on `X-GitHub-Delivery`. Returns "new", "retry" (an earlier attempt failed, so a
        redelivery is processed again) or "duplicate" (seen, queued or in progress: skip it)."""
        stamp = now()
        with self.tx() as db:
            row = db.execute("SELECT status FROM deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
            if row is None:
                db.execute("INSERT INTO deliveries (delivery_id, event, action, received_at, raw_path, status, "
                           "updated_at) VALUES (?, ?, ?, ?, ?, 'received', ?)",
                           (delivery_id, event, action, received_at, raw_path, stamp))
                self.audit("webhook", f"{event}.{action}" if action else event, outcome="verified",
                           delivery_id=delivery_id)
                return "new"
            if row["status"] != "failed":
                return "duplicate"
            db.execute("UPDATE deliveries SET status = 'received', detail = NULL, raw_path = ?, updated_at = ? "
                       "WHERE delivery_id = ?", (raw_path, stamp, delivery_id))
            return "retry"

    def set_delivery(self, delivery_id: str, status: str, detail: str | None = None, *, pr: int | None = None) -> None:
        """received -> processing -> done | ignored | failed."""
        self.db.execute("UPDATE deliveries SET status = ?, detail = ?, pr = COALESCE(?, pr), updated_at = ?, "
                        "attempts = attempts + (? = 'processing') WHERE delivery_id = ?",
                        (status, mask_secrets(detail) if detail else None, pr, now(), status, delivery_id))
        if status in ("done", "ignored", "failed"):
            row = self.db.execute("SELECT event, action, pr FROM deliveries WHERE delivery_id = ?",
                                  (delivery_id,)).fetchone()
            if row is not None:
                name = f"{row['event']}.{row['action']}" if row["action"] else row["event"]
                self.audit("webhook", name, outcome=status, pr=row["pr"], delivery_id=delivery_id,
                           detail={"detail": detail} if detail else None)

    def delivery(self, delivery_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return dict(row) if row else None

    def unfinished_deliveries(self) -> list[dict[str, Any]]:
        """Accepted but never finished (the server stopped or crashed): processed again at startup."""
        rows = self.db.execute("SELECT * FROM deliveries WHERE status IN ('received', 'processing') "
                               "ORDER BY received_at, delivery_id").fetchall()
        return [dict(r) for r in rows]

    # -- re-runs ----------------------------------------------------------------------------------

    def record_rerun(self, repo: str, run_id: int, mode: str, *, pr: int, sha: str, from_attempt: int,
                     workflow: str | None, jobs: list[str], suggested_fix: str | None) -> None:
        """A re-run Shipyard requested. In a dry run nothing was sent, so there is no outcome to wait for."""
        stamp = now()
        self.db.execute(
            "INSERT OR IGNORE INTO reruns (repo, run_id, mode, pr, head_sha, workflow, from_attempt, jobs, "
            "suggested_fix, requested_at, outcome, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (repo, run_id, mode, pr, sha, workflow, from_attempt, dump(jobs), mask_secrets(suggested_fix or "") or None,
             stamp, "pending" if mode == "live" else "not_sent", stamp))

    def update_rerun_outcomes(self, repo: str, sha: str) -> list[dict[str, Any]]:
        """Settle pending re-runs of `sha` whose newer attempt has finished. Returns the rows that changed."""
        changed = []
        for row in self.db.execute("SELECT * FROM reruns WHERE repo = ? AND head_sha = ? AND outcome = 'pending'",
                                   (repo, sha)).fetchall():
            later = self.db.execute(
                "SELECT attempt, status, conclusion FROM ci_runs WHERE repo = ? AND run_id = ? AND attempt > ? "
                "ORDER BY attempt DESC LIMIT 1", (repo, row["run_id"], row["from_attempt"])).fetchone()
            if later is None or later["status"] != "completed":
                continue
            outcome = {"success": "passed", "failure": "failed_again", "timed_out": "failed_again",
                       "startup_failure": "failed_again"}.get(later["conclusion"], "inconclusive")
            self.db.execute("UPDATE reruns SET outcome = ?, outcome_attempt = ?, outcome_conclusion = ?, updated_at = ? "
                            "WHERE repo = ? AND run_id = ? AND mode = ?",
                            (outcome, later["attempt"], later["conclusion"], now(), repo, row["run_id"], row["mode"]))
            changed.append({**dict(row), "outcome": outcome, "outcome_attempt": later["attempt"]})
        return changed

    def reruns_for(self, repo: str, pr: int, sha: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM reruns WHERE repo = ? AND pr = ? AND head_sha = ? ORDER BY run_id",
                               (repo, pr, sha)).fetchall()
        return [{**dict(r), "jobs": json.loads(r["jobs"])} for r in rows]

    # -- observability ----------------------------------------------------------------------------

    def record_agent_runs(self, delivery_id: str, repo: str, pr: int, sha: str, trace: list[Any],
                          output: Any = None, secrets: set[str] | frozenset[str] = frozenset()) -> None:
        """One row per model call. `output`: the agent's structured result (masked), kept on its last call."""
        stamp = now()
        out = dump(output, secrets) if output is not None else None
        self.db.executemany(
            "INSERT INTO agent_runs (delivery_id, repo, pr, head_sha, role, model, prompt_tokens, completion_tokens, "
            "total_tokens, latency_ms, tool_calls, error, created_at, output) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(delivery_id, repo, pr, sha, c.role, c.model, c.prompt_tokens, c.completion_tokens, c.total_tokens,
              c.latency_ms, json.dumps(c.tool_calls), mask_secrets(c.error) if c.error else None, stamp,
              out if i == len(trace) - 1 else None)
             for i, c in enumerate(trace)])
        for c in trace:
            self.audit("agent", c.role, outcome="error" if c.error else "ok", repo=repo, pr=pr, sha=sha,
                       delivery_id=delivery_id,
                       detail={"model": c.model, "total_tokens": c.total_tokens, "latency_ms": c.latency_ms,
                               "tool_calls": list(c.tool_calls), "error": c.error})

    def agent_runs(self, repo: str, pr: int) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM agent_runs WHERE repo = ? AND pr = ? ORDER BY id", (repo, pr)).fetchall()
        return [dict(r) for r in rows]
