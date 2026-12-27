"""PR Review agent: a LangGraph subgraph that reviews a PR chunk by chunk and proposes one review.

    plan (code) -> llm <-> tools (per chunk) -> next chunk ... -> finalize (code)

- Planning is deterministic: map every patch, scan added lines for secrets (masked before the model
  sees them), detect prompt injection, apply the policy's skip_paths and split the diff into chunks
  within a token budget. Each chunk carries a manifest of the whole PR.
- The model reviews one chunk at a time with a bounded read_file tool and answers through
  `submit_review`. An invalid answer gets one repair; a failed chunk is recorded, never guessed.
- Finalize is plain code (see `finalize.py`): locations are checked against the diff, scanner findings
  are merged, the verdict is computed from the findings and the policy, and the review payload is built.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from shipyard.agents.ci_triage.tools import TOOL_SPECS, TriageTools
from shipyard.agents.common import salvage_leaked_parameters
from shipyard.agents.pr_review.finalize import finalize_review
from shipyard.agents.pr_review.planning import ReviewPlan, plan_review
from shipyard.agents.pr_review.prompts import BUDGET_SPENT, SYSTEM_PROMPT, build_user_message, wrap_tool_output
from shipyard.agents.pr_review.schemas import ReviewOutput, ReviewResult
from shipyard.config import SecretMaskingFilter
from shipyard.github.reader import GitHubReader
from shipyard.handler import PRSnapshot
from shipyard.llm import Completion, LLMCall, ReviewLimits, call_llm
from shipyard.redact import mask_secrets

log = logging.getLogger(__name__)

ROLE = "pr_review"
SUBMIT = "submit_review"
MAX_REPAIRS = 1
READ_FILE_SPEC = next(spec for spec in TOOL_SPECS if spec["function"]["name"] == "read_file")
SUBMIT_SPEC = {
    "type": "function",
    "function": {
        "name": SUBMIT,
        "description": "Submit the findings for this part of the pull request. Call exactly once, at the end.",
        "parameters": ReviewOutput.model_json_schema(),
    },
}


@dataclass
class ReviewDeps:
    completion: Completion
    model: str
    limits: ReviewLimits
    reader: GitHubReader | None = None
    model_params: dict[str, Any] = field(default_factory=dict)


class ReviewState(TypedDict, total=False):
    plan: ReviewPlan
    pr: PRSnapshot
    labels: list[dict[str, Any]] | None
    chunk: int
    messages: list[dict[str, Any]]
    pending_calls: list[dict[str, Any]]
    tool_calls_used: int  # in the current chunk
    tool_calls_total: int
    repairs: int
    outputs: list[tuple[int, ReviewOutput]]
    failures: dict[int, str]
    trace: list[LLMCall]
    next: Literal["llm", "tools", "finalize"]
    result: ReviewResult


def build_review_graph(deps: ReviewDeps):
    known_secrets = SecretMaskingFilter.known

    def first_messages(state: ReviewState, index: int) -> list[dict[str, Any]]:
        plan, pr = state["plan"], state["pr"]
        chunk = plan.chunks[index]
        system = SYSTEM_PROMPT.format(max_tool_calls=deps.limits.max_tool_calls,
                                      max_findings=deps.limits.max_findings_per_chunk)
        user = build_user_message(
            title=mask_secrets(pr.title, plan.secret_values), body=mask_secrets(pr.body or "", plan.secret_values),
            manifest=plan.manifest_for(chunk), part=index + 1, parts=len(plan.chunks), diffs=chunk.diffs,
            handoffs=[h for h in plan.handoffs if h["file"] in chunk.paths], secret_notes=plan.secret_notes,
        )
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    def advance(state: ReviewState, **update: Any) -> dict[str, Any]:
        nxt = state["chunk"] + 1
        return {**update, "chunk": nxt, "messages": [], "pending_calls": [], "tool_calls_used": 0, "repairs": 0,
                "next": "llm" if nxt < len(state["plan"].chunks) else "finalize"}

    def llm(state: ReviewState) -> dict[str, Any]:
        index = state["chunk"]
        messages = state.get("messages") or first_messages(state, index)
        used = state.get("tool_calls_used", 0)
        budget_left = used < deps.limits.max_tool_calls
        tools = [READ_FILE_SPEC, SUBMIT_SPEC] if budget_left else [SUBMIT_SPEC]
        notice = {"role": "user", "content": BUDGET_SPENT}
        sent = messages if budget_left or notice in messages else [*messages, notice]
        trace = list(state.get("trace", []))
        failures = dict(state.get("failures", {}))
        try:
            reply, record = call_llm(
                deps.completion, role=ROLE, model=deps.model, messages=sent, tools=tools, tool_choice="auto",
                timeout=deps.limits.timeout_seconds, extra_params=deps.model_params,
                max_tokens=deps.limits.max_output_tokens,
            )
        except Exception as exc:  # provider/network/auth errors: this chunk is unreviewed, never guessed
            error = mask_secrets(f"{type(exc).__name__}: {exc}", known_secrets())[:500]
            log.warning("pr_review LLM call failed on part %d: %s", index + 1, error)
            trace.append(LLMCall(role=ROLE, model=deps.model, latency_ms=0, error=error))
            failures[index] = f"model call failed: {error}"
            return advance(state, trace=trace, failures=failures)
        trace.append(record)
        messages = [*sent, reply.as_message()]

        submit = next((c for c in reply.tool_calls if c["name"] == SUBMIT), None)
        problem: str
        if reply.truncated:
            problem = "the answer was cut off at the output limit; report fewer findings with shorter text"
        elif submit is not None:
            try:
                output = ReviewOutput.model_validate_json(submit["arguments"])
            except ValidationError as exc:
                output = salvage_leaked_parameters(submit["arguments"], ReviewOutput)
                problem = f"invalid submit_review arguments: {exc.errors(include_url=False)[:3]}"
                if output is not None:
                    log.info("pr_review: recovered submit_review fields the model wrote as markup inside a string")
            if output is not None:
                outputs = [*state.get("outputs", []), (index, output)]
                return advance(state, trace=trace, outputs=outputs)
        elif reply.tool_calls and budget_left:
            return {"messages": messages, "pending_calls": reply.tool_calls, "trace": trace, "next": "tools"}
        elif reply.tool_calls:
            problem = "called a tool after the read_file budget was spent"
        else:
            problem = "answered in plain text instead of calling submit_review"

        log.warning("pr_review repair %d/%d on part %d: %s", state.get("repairs", 0) + 1, MAX_REPAIRS, index + 1,
                    mask_secrets(problem, known_secrets())[:300])
        for call in reply.tool_calls:  # every tool call needs an answer before the next turn
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": f"error: {problem}. Call submit_review again with valid arguments."
                             if call is submit else "not executed: call submit_review now"})
        if not reply.tool_calls:
            messages.append({"role": "user", "content": f"{problem}. Respond only by calling submit_review."})
        if state.get("repairs", 0) >= MAX_REPAIRS:
            failures[index] = f"model output unusable after {MAX_REPAIRS} repair: {problem}"
            return advance(state, trace=trace, failures=failures)
        return {"messages": messages, "repairs": state.get("repairs", 0) + 1, "trace": trace, "next": "llm"}

    def tools(state: ReviewState) -> dict[str, Any]:
        plan, pr = state["plan"], state["pr"]
        toolbox = TriageTools(deps.reader, pr.head_sha, pr.files, [])
        used, total = state.get("tool_calls_used", 0), state.get("tool_calls_total", 0)
        messages = list(state["messages"])
        for call in state["pending_calls"]:
            if call["name"] != "read_file":
                output = f"error: unknown tool {call['name']!r}"
            elif used < deps.limits.max_tool_calls:
                output = mask_secrets(toolbox.call("read_file", call["arguments"]), plan.secret_values)
                used += 1
                total += 1
            else:
                output = "error: read_file budget exhausted; call submit_review now"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": wrap_tool_output(output)})
        return {"messages": messages, "tool_calls_used": used, "tool_calls_total": total, "pending_calls": [],
                "next": "llm"}

    def finalize(state: ReviewState) -> dict[str, Any]:
        return {"result": finalize_review(
            plan=state["plan"], pr=state["pr"], labels=state.get("labels"),
            outputs=state.get("outputs", []), failures=state.get("failures", {}), model=deps.model,
            trace=state.get("trace", []), tool_calls_used=state.get("tool_calls_total", 0),
            extra_secrets=known_secrets(),
        )}

    def route(state: ReviewState) -> str:
        return state["next"]

    graph = StateGraph(ReviewState)
    graph.add_node("llm", llm)
    graph.add_node("tools", tools)
    graph.add_node("finalize", finalize)
    graph.add_conditional_edges(START, route, {"llm": "llm", "finalize": "finalize"})
    graph.add_conditional_edges("llm", route, {"llm": "llm", "tools": "tools", "finalize": "finalize"})
    graph.add_edge("tools", "llm")
    graph.add_edge("finalize", END)
    return graph.compile()


class PRReviewAgent:
    """Callable wrapper: plan deterministically, then run the compiled graph once per PR head SHA."""

    def __init__(self, deps: ReviewDeps):
        self.deps = deps
        self.graph = build_review_graph(deps)

    def __call__(
        self,
        pr: PRSnapshot,
        policy: dict[str, Any] | None,
        labels: list[dict[str, Any]] | None,
        handoffs: list[Any] | None = None,
    ) -> ReviewResult:
        plan = plan_review(pr, policy, self.deps.limits, handoffs or [])
        per_chunk = 2 * (self.deps.limits.max_tool_calls + MAX_REPAIRS + 2)
        state = self.graph.invoke(
            {"plan": plan, "pr": pr, "labels": labels, "chunk": 0, "messages": [], "tool_calls_used": 0,
             "tool_calls_total": 0, "repairs": 0, "outputs": [], "failures": {}, "trace": [],
             "next": "llm" if plan.chunks else "finalize"},
            config={"recursion_limit": per_chunk * max(1, len(plan.chunks)) + 10},
        )
        return state["result"]
