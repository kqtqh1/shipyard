"""CI Triage agent as a LangGraph subgraph.

    prepare ──► llm ◄──► tools          (read-only tools, at most `max_tool_calls`)
       │         │
       └────────►└──► finalize ──► END  (grounding, threshold, proposed actions, masking)

The model classifies through a `submit_triage` tool whose parameters are `TriageOutput`'s JSON schema.
When the tool budget is spent, only `submit_triage` is offered and the model is told to call it now.
(Forced `tool_choice` is not used: several current models reject it.)
An invalid answer gets one repair attempt; after that, or on any provider error, the result is
`unknown` with `needs-human-triage`. The graph never writes to GitHub: it only returns proposals.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from shipyard.agents.ci_triage.actions import category_enabled, min_confidence, propose_actions
from shipyard.agents.ci_triage.log_reducer import ReducedLog, clean_lines, reduce_log
from shipyard.agents.ci_triage.prompts import (
    SYSTEM_PROMPT,
    build_facts,
    build_user_message,
    wrap_tool_output,
)
from shipyard.agents.ci_triage.schemas import LogStats, ReviewHandoff, TriageOutput, TriageResult
from shipyard.agents.ci_triage.tools import TOOL_SPECS, TriageTools
from shipyard.config import SecretMaskingFilter
from shipyard.github.reader import GitHubReader
from shipyard.handler import CIRun, FailedJob, PRSnapshot
from shipyard.llm import Completion, LLMCall, TriageLimits, call_llm
from shipyard.redact import mask_secrets, mask_strings

log = logging.getLogger(__name__)

ROLE = "ci_triage"
SUBMIT = "submit_triage"
MAX_REPAIRS = 1
SUBMIT_SPEC = {
    "type": "function",
    "function": {
        "name": SUBMIT,
        "description": "Submit the final triage. Call exactly once, at the end.",
        "parameters": TriageOutput.model_json_schema(),
    },
}
BUDGET_SPENT = "Your tool budget is used up. Call submit_triage now with your best classification."


class TriageState(TypedDict, total=False):
    # inputs
    job: FailedJob
    run: CIRun
    pr: PRSnapshot
    policy: dict[str, Any] | None
    labels: list[dict[str, Any]] | None
    # working state
    reduced: ReducedLog | None
    log_lines: list[str]
    messages: list[dict[str, Any]]
    pending_calls: list[dict[str, Any]]
    tool_calls_used: int
    repairs: int
    output: TriageOutput | None
    failure: str | None
    trace: list[LLMCall]
    next: Literal["llm", "tools", "finalize"]
    # output
    result: TriageResult


@dataclass
class TriageDeps:
    completion: Completion
    model: str
    limits: TriageLimits
    reader: GitHubReader | None = None
    model_params: dict[str, Any] = field(default_factory=dict)  # provider options from models.yaml


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# Some models occasionally switch to their own XML tool-call markup inside a JSON string value, e.g.
# {"root_cause": "...</root_cause>\n<parameter name=\"evidence\">[\"FAIL: ...\"]</parameter>..."}.
LEAKED_PARAMETER = re.compile(r'</\w+>\s*<parameter name="(\w+)">')
TRAILING_CLOSE_TAG = re.compile(r"\s*</\w+>\s*$")


def _salvage_leaked_parameters(arguments: str) -> TriageOutput | None:
    """Recover fields the model wrote as markup inside another string field. Deterministic; None if not that case.

    Only adds fields that are missing at the top level and named in the schema; the result is validated as usual.
    """
    try:
        data = json.loads(arguments)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    known = set(TriageOutput.model_fields)
    recovered = False
    for key, value in list(data.items()):
        if not isinstance(value, str) or not LEAKED_PARAMETER.search(value):
            continue
        parts = LEAKED_PARAMETER.split(value)
        data[key] = parts[0].strip()
        for name, raw in zip(parts[1::2], parts[2::2]):
            if name not in known or name in data:
                continue
            raw = TRAILING_CLOSE_TAG.sub("", raw).strip()
            try:
                data[name] = json.loads(raw)
            except ValueError:
                data[name] = raw
            recovered = True
    if not recovered:
        return None
    try:
        return TriageOutput.model_validate(data)
    except ValidationError:
        return None


def _grounded(evidence: str, log_lines: list[str]) -> bool:
    """Evidence must be a substantial piece of one log line, not a word that appears anywhere."""
    return len(evidence.replace(" ", "")) >= 8 and any(evidence in line for line in log_lines)


def build_triage_graph(deps: TriageDeps):
    known_secrets = SecretMaskingFilter.known

    def prepare(state: TriageState) -> dict[str, Any]:
        job = state["job"]
        if not job.log:
            return {"failure": "job log unavailable (job still running, or the log expired)", "next": "finalize",
                    "trace": [], "tool_calls_used": 0}
        masked = mask_secrets(job.log, known_secrets())
        limits = deps.limits
        reduced = reduce_log(masked, job.failed_step, max_lines=limits.max_log_lines,
                             max_chars=limits.max_log_chars, context=limits.context_lines)
        facts = build_facts(workflow=state["run"].name, run_attempt=state["run"].run_attempt,
                            failed_job=job.name, failed_step=job.failed_step, reduced=reduced,
                            files=state["pr"].files)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT.format(max_tool_calls=limits.max_tool_calls)},
            {"role": "user", "content": build_user_message(facts, reduced.text)},
        ]
        return {"reduced": reduced, "log_lines": clean_lines(masked), "messages": messages, "tool_calls_used": 0,
                "repairs": 0, "trace": [], "output": None, "failure": None, "next": "llm"}

    def llm(state: TriageState) -> dict[str, Any]:
        used = state["tool_calls_used"]
        budget_left = used < deps.limits.max_tool_calls
        tools = [*TOOL_SPECS, SUBMIT_SPEC] if budget_left else [SUBMIT_SPEC]
        budget_notice = {"role": "user", "content": BUDGET_SPENT}
        sent = state["messages"] if budget_left or budget_notice in state["messages"] else [
            *state["messages"], budget_notice]
        trace = list(state["trace"])
        try:
            reply, record = call_llm(
                deps.completion, role=ROLE, model=deps.model, messages=sent, tools=tools, tool_choice="auto",
                timeout=deps.limits.timeout_seconds, extra_params=deps.model_params,
            )
        except Exception as exc:  # any provider/network/auth error degrades to unknown, never crashes
            error = mask_secrets(f"{type(exc).__name__}: {exc}", known_secrets())[:500]
            log.warning("ci_triage LLM call failed: %s", error)
            trace.append(LLMCall(role=ROLE, model=deps.model, latency_ms=0, error=error))
            return {"failure": f"LLM call failed: {error}", "trace": trace, "next": "finalize"}
        trace.append(record)
        messages = [*sent, reply.as_message()]

        submit = next((c for c in reply.tool_calls if c["name"] == SUBMIT), None)
        if submit is not None:
            try:
                return {"output": TriageOutput.model_validate_json(submit["arguments"]), "messages": messages,
                        "trace": trace, "next": "finalize"}
            except ValidationError as exc:
                if (salvaged := _salvage_leaked_parameters(submit["arguments"])) is not None:
                    log.info("ci_triage: recovered submit_triage fields the model wrote as markup inside a string")
                    return {"output": salvaged, "messages": messages, "trace": trace, "next": "finalize"}
                problem = f"invalid submit_triage arguments: {exc.errors(include_url=False)[:3]}"
            for call in reply.tool_calls:  # every tool call needs an answer before the next turn
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": f"error: {problem}. Call submit_triage again with valid arguments."
                                 if call is submit else "not executed: fix submit_triage first"})
        elif reply.tool_calls and budget_left:
            return {"messages": messages, "pending_calls": reply.tool_calls, "trace": trace, "next": "tools"}
        elif reply.tool_calls:  # budget spent, but the model still calls a read-only tool
            problem = "called a tool after the tool budget was spent"
            messages += [{"role": "tool", "tool_call_id": c["id"], "content": "error: tool budget exhausted; "
                          "call submit_triage now"} for c in reply.tool_calls]
        else:
            problem = "answered in plain text instead of calling submit_triage"
            messages.append({"role": "user", "content": "Respond only by calling submit_triage."})

        log.warning("ci_triage repair %d/%d: %s", state["repairs"] + 1, MAX_REPAIRS,
                    mask_secrets(problem, known_secrets())[:500])
        if state["repairs"] >= MAX_REPAIRS:
            return {"failure": f"model output unusable after {MAX_REPAIRS} repair: {problem}", "trace": trace,
                    "messages": messages, "next": "finalize"}
        return {"messages": messages, "repairs": state["repairs"] + 1, "trace": trace, "next": "llm"}

    def tools(state: TriageState) -> dict[str, Any]:
        toolbox = TriageTools(deps.reader, state["pr"].head_sha, state["pr"].files, state["log_lines"])
        used = state["tool_calls_used"]
        messages = list(state["messages"])
        for call in state["pending_calls"]:
            if used < deps.limits.max_tool_calls:
                output = toolbox.call(call["name"], call["arguments"])
                used += 1
            else:
                output = "error: tool budget exhausted; call submit_triage now"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": wrap_tool_output(output)})
        return {"messages": messages, "tool_calls_used": used, "pending_calls": [], "next": "llm"}

    def finalize(state: TriageState) -> dict[str, Any]:
        job, run, pr = state["job"], state["run"], state["pr"]
        output: TriageOutput | None = state.get("output")
        reduced: ReducedLog | None = state.get("reduced")
        notes = [state["failure"]] if state.get("failure") else []
        threshold = min_confidence(state.get("policy"))

        if output is None:
            fields: dict[str, Any] = {"category": "unknown", "confidence": 0.0,
                                      "root_cause": state.get("failure") or "no classification", "evidence": []}
        else:
            fields = output.model_dump()
            log_lines = [_normalize(line) for line in state.get("log_lines", [])]
            grounded = [e for e in output.evidence if _grounded(_normalize(e), log_lines)]
            if dropped := len(output.evidence) - len(grounded):
                notes.append(f"dropped {dropped} evidence line(s) not found verbatim in the log")
            fields["evidence"] = grounded
            if not grounded and output.category != "unknown":
                notes.append(f"model said {output.category!r} but quoted no line from the log: treated as unknown")
                fields["category"] = "unknown"

        changed = {f.filename for f in pr.files}
        result = TriageResult(
            run_id=run.id, run_attempt=run.run_attempt, job_id=job.id, failing_job=job.name,
            failing_step=job.failed_step, acted=False, **fields,
            suspected_file_in_pr=bool(fields.get("suspected_file")) and fields.get("suspected_file") in changed,
            log_stats=LogStats.of(reduced) if reduced else None, model=deps.model,
            tool_calls_used=state.get("tool_calls_used", 0), trace=state.get("trace", []),
        )
        result.acted = (result.category != "unknown" and threshold is not None and result.confidence >= threshold
                        and category_enabled(state.get("policy"), result.category))
        if result.acted and result.category == "code_bug" and result.suspected_file_in_pr:
            result.handoff = ReviewHandoff(file=result.suspected_file, line=result.suspected_line,
                                           failing_test=result.failing_test,
                                           error=result.evidence[0] if result.evidence else result.root_cause)
        result.proposed_actions, action_notes = propose_actions(result, state.get("policy"), state.get("labels"))
        result.notes = notes + action_notes
        # Mask the whole result (comment bodies, evidence, trace errors) as the last step.
        masked = TriageResult.model_validate(mask_strings(result.model_dump(mode="json"), known_secrets()))
        return {"result": masked}

    graph = StateGraph(TriageState)
    graph.add_node("prepare", prepare)
    graph.add_node("llm", llm)
    graph.add_node("tools", tools)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "prepare")
    route = {"llm": "llm", "tools": "tools", "finalize": "finalize"}
    graph.add_conditional_edges("prepare", lambda s: s["next"], route)
    graph.add_conditional_edges("llm", lambda s: s["next"], route)
    graph.add_edge("tools", "llm")
    graph.add_edge("finalize", END)
    return graph.compile()


class CITriageAgent:
    """Callable wrapper: one compiled graph, invoked once per failed job."""

    def __init__(self, deps: TriageDeps):
        self.deps = deps
        self.graph = build_triage_graph(deps)
        # prepare + finalize + (llm, tools) per tool round + repairs, with headroom.
        self.recursion_limit = 2 * (deps.limits.max_tool_calls + MAX_REPAIRS + 2) + 10

    def __call__(
        self,
        job: FailedJob,
        run: CIRun,
        pr: PRSnapshot,
        policy: dict[str, Any] | None,
        labels: list[dict[str, Any]] | None,
    ) -> TriageResult:
        state = self.graph.invoke(
            {"job": job, "run": run, "pr": pr, "policy": policy, "labels": labels},
            config={"recursion_limit": self.recursion_limit},
        )
        return state["result"]
