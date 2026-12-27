"""The webhook's background worker: one thread that handles accepted deliveries one at a time.

The HTTP handler only verifies, dedupes, records and queues (GitHub waits 10 seconds at most). This
thread does the slow part with the same `handle_event()` + supervisor path as `shipyard replay`:

1. load the raw body the handler saved, mark the delivery `processing`;
2. under the state-file lock, run `handle_event()` with the supervisor and the mode's executor;
3. retry, a bounded number of times, writes that failed or timed out (`executor.run` again; the
   idempotency keys make a repeat harmless and an unsure one is checked against GitHub first). The
   lock is let go while waiting between tries, so a CLI `approve` is not held up by the wait;
4. mark the delivery `done`, `ignored` or `failed`, and keep the masked structured result privately.

One worker and one event at a time: events for one PR never race each other. Deliveries left
`received` or `processing` by a stop or crash are picked up again when the worker starts.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from shipyard.actions import build_executor
from shipyard.config import Settings
from shipyard.events.recorder import EventRecorder
from shipyard.github.reader import GitHubReader
from shipyard.graph.store import Store
from shipyard.handler import HandleResult, handle_event
from shipyard.runtime import Mode, build_supervisor, state_lock, write_output

log = logging.getLogger(__name__)
RETRY_STATUSES = ("failed", "in_doubt")


@dataclass
class WorkerConfig:
    settings: Settings
    mode: Mode
    db: str
    recorder: EventRecorder
    outputs_dir: str | Path | None
    make_reader: Callable[[], GitHubReader]
    # (reader) -> (triage agent, review agent); None for either skips that agent
    make_agents: Callable[[GitHubReader], tuple[Any, Any]] = lambda reader: (None, None)
    retry_delays: tuple[float, ...] = (5.0, 30.0)
    http: Any = None  # httpx.Client for the writer (tests)
    sleep: Callable[[float], None] = field(default=time.sleep)


def unfinished(executions: list[Any]) -> list[Any]:
    """Writes worth another try. A re-run left unsure is not: it is never sent twice, and if it did
    start, its next attempt reports it."""
    return [e for e in executions if e.status == "failed"
            or (e.status == "in_doubt" and e.action != "rerun_failed_jobs")]


def merge_retry(before: list[Any], retry: list[Any]) -> list[Any]:
    """The first pass's records, with only the retried ones replaced: a write that succeeded the first
    time shows as executed, not as the retry's `skipped`."""
    again = {(e.proposal_key, e.action): e for e in retry}
    merged = [again.get((e.proposal_key, e.action), e) if e.status in RETRY_STATUSES else e for e in before]
    seen = {(e.proposal_key, e.action) for e in before}
    return merged + [e for e in retry if (e.proposal_key, e.action) not in seen]


class Worker:
    def __init__(self, config: WorkerConfig):
        self.config = config
        self.queue: queue.Queue[str | None] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.idle = threading.Event()  # set while the queue is empty and nothing is being handled
        self.idle.set()
        self._pending = 0
        self._lock = threading.Lock()

    # -- lifecycle -----------------------------------------------------------------------------------

    def start(self) -> None:
        self.idle.clear()  # set again once the deliveries left unfinished last time are handled
        self.thread = threading.Thread(target=self._loop, name="shipyard-worker", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        if self.thread is None:
            return
        self.queue.put(None)
        self.thread.join(timeout)
        self.thread = None

    def submit(self, delivery_id: str) -> None:
        with self._lock:
            self._pending += 1
            self.idle.clear()
        self.queue.put(delivery_id)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """For tests and orderly shutdown: True once every submitted delivery was handled."""
        return self.idle.wait(timeout)

    # -- the loop ------------------------------------------------------------------------------------

    def _loop(self) -> None:
        cfg = self.config
        store = Store(cfg.db)  # SQLite connections belong to the thread that opened them
        try:
            reader = cfg.make_reader()
            triage, review = cfg.make_agents(reader)
            for row in store.unfinished_deliveries():
                log.info("resuming delivery %s (%s) left %s", row["delivery_id"], row["event"], row["status"])
                self._safe_handle(store, reader, triage, review, row["delivery_id"])
            with self._lock:
                if self._pending == 0:
                    self.idle.set()
            while True:
                delivery_id = self.queue.get()
                if delivery_id is None:
                    return
                try:
                    self._safe_handle(store, reader, triage, review, delivery_id)
                finally:
                    with self._lock:
                        self._pending -= 1
                        if self._pending == 0:
                            self.idle.set()
        finally:
            store.close()

    def _safe_handle(self, store: Store, reader: GitHubReader, triage: Any, review: Any, delivery_id: str) -> None:
        try:
            self._handle(store, reader, triage, review, delivery_id)
        except Exception:  # noqa: BLE001 - e.g. the outputs folder is not writable: keep serving
            log.exception("delivery %s: bookkeeping failed", delivery_id)

    def _handle(self, store: Store, reader: GitHubReader, triage: Any, review: Any, delivery_id: str) -> None:
        cfg = self.config
        row = store.delivery(delivery_id)
        if row is None or row["status"] not in ("received", "processing"):
            return  # already handled (e.g. resumed at startup and queued again)
        store.set_delivery(delivery_id, "processing")
        try:
            payload = cfg.recorder.load_raw(delivery_id)
            result = self.process(store, reader, triage, review, row["event"], payload, delivery_id)
        except Exception as exc:  # noqa: BLE001 - the worker must survive any one event
            log.exception("delivery %s failed", delivery_id)
            store.set_delivery(delivery_id, "failed", f"{type(exc).__name__}: {exc}")
            return
        pr = result.context.pr.number if result.context else None
        if result.status == "ignored":
            store.set_delivery(delivery_id, "ignored", result.reason, pr=pr)
        elif left := unfinished(self._executions(result)):
            # `failed`, not `done`: GitHub's Redeliver then processes it again instead of a "duplicate".
            store.set_delivery(delivery_id, "failed", "; ".join(f"{e.action}: {e.detail}" for e in left), pr=pr)
        else:
            store.set_delivery(delivery_id, "done", pr=pr)
        if cfg.outputs_dir is not None:
            write_output(cfg.outputs_dir, delivery_id, result)
        log.info("delivery %s: %s%s", delivery_id, result.status, f" ({result.reason})" if result.reason else "")

    def process(self, store: Store, reader: GitHubReader, triage: Any, review: Any, event: str,
                payload: dict[str, Any], delivery_id: str) -> HandleResult:
        """Each pass (the event, then each retry) holds the state-file lock; the waits between them don't."""
        cfg = self.config
        executor = build_executor(cfg.settings, store, reader, dry_run=cfg.mode == "dry_run", http=cfg.http)
        supervisor = build_supervisor(cfg.settings, reader, store, triage, review, executor=executor)
        with state_lock(cfg.db):
            result = handle_event(event, payload, delivery_id, settings=cfg.settings, reader=reader,
                                  dry_run=cfg.mode == "dry_run", supervisor=supervisor)
            outcome = result.context.outcome if result.context else None
            if outcome is None:
                return result
            pr = result.context.pr.number
            if outcome.duplicate:
                # `deliveries` already dedupes, so an event the supervisor has seen means an earlier attempt
                # recorded it but stopped before its writes were done (crash, or a failed retry): finish them.
                log.info("delivery %s: event already recorded; finishing its writes", delivery_id)
                executions = executor.run(pr, delivery_id)
            else:
                executions = list(outcome.executions)
        for delay in cfg.retry_delays:
            if not unfinished(executions):
                break
            log.warning("delivery %s: retrying %d write(s) in %ss", delivery_id, len(unfinished(executions)), delay)
            cfg.sleep(delay)  # not under the lock
            with state_lock(cfg.db):  # executor.run re-reads GitHub and the state, so a change meanwhile is seen
                executions = merge_retry(executions, executor.run(pr, delivery_id))
        outcome.executions = executions
        return result

    @staticmethod
    def _executions(result: HandleResult) -> list[Any]:
        outcome = result.context.outcome if result.context else None
        return list(outcome.executions) if outcome is not None else []
