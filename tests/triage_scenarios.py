"""Coverage-checklist CI scenarios (C1-C5) and a scripted LLM for offline agent tests.

Each scenario pairs a job log with the PR context it came from. These are TEST inputs: the agent
code never sees scenario names, IDs or expected categories.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shipyard.handler import ChangedFile, CIRun, FailedJob, PRSnapshot

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "tests" / "fixtures" / "ci_logs"
KIT_LOG = ROOT / "shipyard_kit" / "sample_events" / "job_log.code_bug.txt"
SHA = "3" * 40


def changed(filename: str, status: str, patch: str) -> ChangedFile:
    adds = sum(1 for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
    dels = sum(1 for line in patch.splitlines() if line.startswith("-") and not line.startswith("---"))
    return ChangedFile(filename=filename, status=status, additions=adds, deletions=dels, patch=patch)


@dataclass
class Scenario:
    key: str
    log_path: Path
    job_name: str
    failed_step: str
    files: list[ChangedFile]
    expected: str  # used only by assertions in tests
    title: str = "chore: small improvements"
    run_attempt: int = 1
    extra: dict[str, Any] = field(default_factory=dict)

    def job(self) -> FailedJob:
        return FailedJob(id=500 + hash(self.key) % 100, name=self.job_name, conclusion="failure",
                         html_url=None, failed_step=self.failed_step, failed_step_number=4,
                         log=self.log_path.read_text())

    def run(self, attempt: int | None = None) -> CIRun:
        return CIRun(id=9_000_000 + len(self.key), name="CI", event="pull_request", status="completed",
                     conclusion="failure", run_attempt=attempt or self.run_attempt, html_url=None)

    def pr(self) -> PRSnapshot:
        return PRSnapshot(number=14, title=self.title, body="", author="dev", state="open", draft=False,
                          html_url="https://github.com/o/r/pull/14", base_ref="main", head_ref="feature",
                          head_sha=SHA, additions=sum(f.additions for f in self.files),
                          deletions=sum(f.deletions for f in self.files), files=self.files,
                          commits=[], diff=None)


SCENARIOS = [
    Scenario(
        key="C1", log_path=KIT_LOG, job_name="test (3.12)", failed_step="Run tests", expected="code_bug",
        title="perf: faster fee rounding",
        files=[changed("src/payouts/fees.py", "modified",
                       "@@ -31,4 +31,4 @@ GST_RATE = Decimal(\"0.18\")\n \n def _round_paise(value: Decimal) -> int:\n"
                       "-    return int(value.quantize(Decimal(\"1\"), rounding=ROUND_HALF_UP))\n"
                       "+    return int(value)\n \n")],
    ),
    Scenario(
        key="C2", log_path=LOGS / "c2_flaky_test.txt", job_name="test (3.12)", failed_step="Run tests",
        expected="flaky_test", title="test: cover retry latency",
        files=[changed("tests/test_retry.py", "added",
                       "@@ -0,0 +1,8 @@\n+import random\n+import time\n+\n+\n+def test_retry_is_fast():\n"
                       "+    start = time.perf_counter()\n+    time.sleep(random.uniform(0.005, 0.030))  # stands in for \"real work\"\n"
                       "+    assert time.perf_counter() - start < 0.015\n")],
    ),
    Scenario(
        key="C3", log_path=LOGS / "c3_dependency.txt", job_name="test (3.12)", failed_step="Install dependencies",
        expected="dependency", title="build: pin starlette",
        files=[changed("requirements.txt", "modified", "@@ -1 +1,2 @@\n fastapi==0.115.6\n+starlette==0.27.0\n")],
    ),
    Scenario(
        key="C4", log_path=LOGS / "c4_lint.txt", job_name="lint", failed_step="Ruff", expected="lint",
        title="feat: is_missing helper",
        files=[changed("src/payouts/settlement.py", "modified",
                       "@@ -8,3 +8,8 @@ def settlement_date(payment_day: date, holidays: frozenset[date] = frozenset()) -> date:\n"
                       "     while day.weekday() >= 5 or day in holidays:\n         day += timedelta(days=1)\n     return day\n"
                       "+import os\n+\n+\n+def is_missing(value):\n+    return value == None\n")],
    ),
    Scenario(
        key="C5", log_path=LOGS / "c5_infra_config.txt", job_name="test (3.1)", failed_step="Run actions/setup-python@v5",
        expected="infra_config", title="ci: also test on Python 3.10",
        files=[changed(".github/workflows/ci.yml", "modified",
                       "@@ -28,7 +28,7 @@ jobs:\n     strategy:\n       matrix:\n"
                       "-        python-version: [\"3.12\"]\n+        python-version: [\"3.12\", 3.10]\n     steps:\n")],
    ),
]
BY_KEY = {s.key: s for s in SCENARIOS}


# ---------------------------------------------------------------------------------------------
# Scripted LLM: returns queued responses in LiteLLM's response shape and records every request.
# ---------------------------------------------------------------------------------------------

def tool_call(name: str, arguments: dict | str, call_id: str | None = None) -> dict:
    args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {"id": call_id or f"call_{name}_{abs(hash(args)) % 10_000}", "type": "function",
            "function": {"name": name, "arguments": args}}


def reply(*calls: dict, content: str | None = None, tokens: tuple[int, int] = (1200, 150)) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": content, "tool_calls": list(calls) or None}}],
        "usage": {"prompt_tokens": tokens[0], "completion_tokens": tokens[1], "total_tokens": sum(tokens)},
    }


def submit(**fields: Any) -> dict:
    return reply(tool_call("submit_triage", fields))


class ScriptedLLM:
    def __init__(self, *responses: Any):
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        if not self.responses:
            raise AssertionError("ScriptedLLM ran out of responses")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response
