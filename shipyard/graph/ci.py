"""CI status of one commit, computed from every workflow run recorded for it.

Green means the latest run of *every* workflow on the SHA finished with `success`. A workflow whose
latest run concluded `skipped` or `neutral` ran no checks and is left out (as GitHub does for required
checks); if nothing else ran, there is no CI. A run still in progress, or any other conclusion
(failure, cancelled, timed_out, action_required ...) is not green.
Within a workflow the newest run wins, and within a run the highest attempt wins, so an old attempt
delivered late never overrides a re-run.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

CIState = Literal["success", "failure", "pending", "none"]
NOT_RUN = {"skipped", "neutral"}


class WorkflowStatus(BaseModel):
    workflow: str
    run_id: int
    attempt: int
    status: str | None
    conclusion: str | None


class CIStatus(BaseModel):
    head_sha: str
    state: CIState
    workflows: list[WorkflowStatus] = []

    @property
    def green(self) -> bool:
        return self.state == "success"


def ci_status(head_sha: str, runs: list[dict[str, Any]]) -> CIStatus:
    """`runs` are ci_runs rows (one per run attempt) for this SHA."""
    latest_attempt: dict[int, dict[str, Any]] = {}
    for run in runs:
        current = latest_attempt.get(run["run_id"])
        if current is None or run["attempt"] > current["attempt"]:
            latest_attempt[run["run_id"]] = run
    per_workflow: dict[str, dict[str, Any]] = {}
    for run in latest_attempt.values():
        key = str(run["workflow_id"] or run["workflow"] or run["run_id"])
        current = per_workflow.get(key)
        if current is None or (run["created_at"] or "", run["run_id"]) > (current["created_at"] or "", current["run_id"]):
            per_workflow[key] = run
    workflows = [WorkflowStatus(workflow=r["workflow"] or f"run {r['run_id']}", run_id=r["run_id"],
                                attempt=r["attempt"], status=r["status"], conclusion=r["conclusion"])
                 for r in sorted(per_workflow.values(), key=lambda r: r["workflow"] or "")]
    counted = [w for w in workflows if not (w.status == "completed" and w.conclusion in NOT_RUN)]
    if not counted:
        state: CIState = "none"
    elif any(w.status == "completed" and w.conclusion != "success" for w in counted):
        state = "failure"
    elif any(w.status != "completed" for w in counted):
        state = "pending"
    else:
        state = "success"
    return CIStatus(head_sha=head_sha, state=state, workflows=workflows)
