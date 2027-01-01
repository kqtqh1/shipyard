"""Optional LangSmith tracing: one trace per event, with a span per agent run and per model call.

Off unless `SHIPYARD_TRACING=true` and `LANGSMITH_API_KEY` are set. What leaves the machine is chosen here:

- by default only IDs, routing, verdicts, token counts, cost and latency;
- prompts and answers only with `SHIPYARD_TRACE_CONTENT=true`, masked with the known secrets and those found
  in the PR.

LangGraph can trace itself to LangSmith, which would upload the raw graph state (diffs, logs and the secret
values to mask). `event_trace()` therefore turns that off for every event, even when LANGSMITH_TRACING=true.
For the same reason spans are plain `RunTree` objects under our own context variable: LangSmith's `trace()` and
`@traceable` would switch LangGraph's tracing back on for everything inside them.

Tracing never changes a run: errors from the SDK are logged, and errors from the traced code pass through.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

from shipyard.config import SecretMaskingFilter
from shipyard.redact import mask_secrets, mask_strings

log = logging.getLogger(__name__)

DEFAULT_PROJECT = "shipyard"
FLUSH_SECONDS = 5.0
TIMEOUT_MS = (3_000, 10_000)  # connect, read


@dataclass
class Tracer:
    client: Any  # langsmith.Client
    project: str = DEFAULT_PROJECT
    content: bool = False  # send prompts and answers, not only their size


@dataclass
class Span:
    """One LangSmith run, or a stand-in that does nothing when tracing is off or the SDK failed."""

    tracer: Tracer | None = None
    run: Any = None  # langsmith RunTree
    secrets: set[str] = field(default_factory=set)  # shared by every span of one event
    outputs: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def content(self) -> bool:
        return self.run is not None and self.tracer.content

    def clean(self, data: Any) -> Any:
        """Plain JSON types with every secret masked (`mask_strings` skips tuples and models)."""
        plain = json.loads(json.dumps(data, default=str))
        return mask_strings(plain, self.secrets | SecretMaskingFilter.known())


_tracer: Tracer | None = None
_current: ContextVar[Span | None] = ContextVar("shipyard_span", default=None)


def _on(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def configure(env: Mapping[str, str] | None = None) -> bool:
    """Turn tracing on or off from the environment. True when it is on."""
    global _tracer
    env = os.environ if env is None else env
    _tracer = None
    if not _on(env.get("SHIPYARD_TRACING")):
        return False
    key = (env.get("LANGSMITH_API_KEY") or "").strip()
    if not key:
        log.warning("SHIPYARD_TRACING is on but LANGSMITH_API_KEY is not set: nothing is traced")
        return False
    SecretMaskingFilter.register(key)
    try:
        # The SDK's sender threads are not daemons by default, so Python would wait for a dead endpoint at exit.
        # `flush()` already gives them a bounded time to finish.
        os.environ.setdefault("LANGSMITH_USE_DAEMON", "true")
        from langsmith import Client

        client = Client(api_url=env.get("LANGSMITH_ENDPOINT") or None, api_key=key, timeout_ms=TIMEOUT_MS,
                        omit_traced_runtime_info=True)
    except Exception as exc:  # noqa: BLE001 - tracing must never stop Shipyard
        _warn("could not start", exc)
        return False
    _tracer = Tracer(client, env.get("LANGSMITH_PROJECT") or DEFAULT_PROJECT, _on(env.get("SHIPYARD_TRACE_CONTENT")))
    log.info("tracing to LangSmith project %r, prompts and answers %s", _tracer.project,
             "included" if _tracer.content else "left out")
    return True


def flush(timeout: float = FLUSH_SECONDS) -> None:
    """Send what is still queued. Call it at exit, outside the state lock: it can wait for the network."""
    if _tracer is None:
        return
    try:
        _tracer.client.flush(timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        _warn("could not flush", exc)


def add_secrets(secrets: set[str]) -> None:
    """Secret values found in the PR, masked from now on in every span of this event."""
    if (span := _current.get()) is not None:
        span.secrets |= secrets  # the shared set: a graph node may run in a copy of the context


@contextmanager
def event_trace(name: str, inputs: dict[str, Any]) -> Iterator[Span]:
    """The root span of one event. LangGraph's own tracing is off inside it, whatever the environment says."""
    from langsmith import tracing_context

    with tracing_context(enabled=False), _span(None, name, "chain", inputs) as span:
        yield span


@contextmanager
def span(name: str, run_type: str = "chain", inputs: dict[str, Any] | None = None,
         metadata: dict[str, Any] | None = None) -> Iterator[Span]:
    """A child of the current span; does nothing outside an event."""
    with _span(_current.get(), name, run_type, inputs or {}, metadata, root=False) as child:
        yield child


@contextmanager
def _span(parent: Span | None, name: str, run_type: str, inputs: dict[str, Any],
          metadata: dict[str, Any] | None = None, root: bool = True) -> Iterator[Span]:
    this = _start(parent, name, run_type, inputs, metadata or {}, root)
    token = _current.set(this)
    try:
        yield this
    except BaseException as exc:
        _end(this, f"{type(exc).__name__}: {exc}")
        raise
    else:
        _end(this)
    finally:
        _current.reset(token)


def _start(parent: Span | None, name: str, run_type: str, inputs: dict[str, Any], metadata: dict[str, Any],
           root: bool) -> Span:
    tracer = _tracer if root else parent.tracer if parent is not None else None
    this = Span(tracer=tracer) if parent is None else Span(tracer=tracer, secrets=parent.secrets)
    if tracer is None or (not root and parent.run is None):
        return this
    try:
        fields = {"name": name, "run_type": run_type, "inputs": this.clean(inputs),
                  "extra": {"metadata": this.clean(metadata)}}
        if root:
            from langsmith import RunTree

            run = RunTree(**fields, ls_client=tracer.client, project_name=tracer.project)
        else:
            run = parent.run.create_child(**fields)
        run.post()
        this.run = run
    except Exception as exc:  # noqa: BLE001
        _warn(f"could not start span {name!r}", exc)
    return this


def _end(this: Span, error: str | None = None) -> None:
    if this.run is None:
        return
    try:
        known = this.secrets | SecretMaskingFilter.known()
        this.run.end(outputs=this.clean(this.outputs), metadata=this.clean(this.metadata),
                     error=mask_secrets(error, known)[:1000] if error else None)
        this.run.patch()
    except Exception as exc:  # noqa: BLE001
        _warn("could not finish a span", exc)


def _warn(what: str, exc: Exception) -> None:
    log.warning("tracing: %s (%s: %s)", what, type(exc).__name__, str(exc)[:300])


# -- what each kind of span records ----------------------------------------------------------------


@contextmanager
def llm_span(role: str, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> Iterator[Span]:
    provider, _, name = model.partition("/")
    names = [t["function"]["name"] for t in tools or [] if "function" in t]
    parent = _current.get()
    content = parent is not None and parent.content
    inputs = {"messages": messages} if content else {"message_count": len(messages)}
    with span(f"llm {role}", "llm", {**inputs, "tools": names},
              {"ls_provider": provider, "ls_model_name": name or model, "role": role}) as this:
        yield this


def record_llm(this: Span, reply: Any, call: Any) -> None:
    """Usage and cost go on model-call spans only: LangSmith adds children up, so a parent's copy would count twice."""
    if this.run is None:
        return
    this.outputs = {"tool_calls": call.tool_calls, "finish_reason": call.finish_reason}
    if this.content:
        this.outputs["messages"] = [reply.as_message()]
    usage = {"input_tokens": call.prompt_tokens, "output_tokens": call.completion_tokens,
             "total_tokens": call.total_tokens, **cost_of(call)}
    this.metadata = {"usage_metadata": {k: v for k, v in usage.items() if v is not None}, "latency_ms": call.latency_ms}


def cost_of(call: Any) -> dict[str, float]:
    """USD from LiteLLM's price table. A model without a known price gets no cost, never a cost of 0."""
    if call.prompt_tokens is None or call.completion_tokens is None:
        return {}
    try:
        import litellm

        litellm.suppress_debug_info = True
        cost_in, cost_out = litellm.cost_per_token(model=call.model, prompt_tokens=call.prompt_tokens,
                                                   completion_tokens=call.completion_tokens)
    except Exception:  # noqa: BLE001 - LiteLLM raises a plain Exception for an unknown model
        return {}
    if not cost_in and not cost_out:
        return {}
    return {"input_cost": cost_in, "output_cost": cost_out, "total_cost": cost_in + cost_out}


def record_event(this: Span, result: Any) -> None:
    """What the event led to. No titles, diffs, logs, comments or finding texts."""
    if this.run is None:
        return
    try:
        this.outputs = {"status": result.status, "reason": result.reason}
        if (context := result.context) is None:
            return
        this.metadata = {"pr": context.pr.number, "head_sha": context.pr.head_sha, "stale": context.stale}
        if (outcome := context.outcome) is None:
            return
        merge = outcome.merge_decision or {}
        this.outputs |= {
            "route": outcome.route, "duplicate": outcome.duplicate, "ci": outcome.ci.state,
            "review_reason": outcome.review_reason,
            "merge": {"rule_id": merge.get("rule_id"), "outcome": merge.get("outcome")},
            "executions": [{"action": e.action, "rule_id": e.rule_id, "status": e.status} for e in outcome.executions],
        }
    except Exception as exc:  # noqa: BLE001
        _warn("could not describe the event", exc)
