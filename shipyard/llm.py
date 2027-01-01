"""Model configuration (`config/models.yaml`) and one LLM call through LiteLLM, with usage tracing.

Agents receive a `completion` callable with LiteLLM's signature. Production passes
`litellm_completion`; tests pass a scripted fake, so no test needs a provider key or network.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shipyard import tracing
from shipyard.config import ConfigError

log = logging.getLogger(__name__)

Completion = Callable[..., Any]
DEFAULT_MODELS_PATH = Path("config/models.yaml")
PACKAGE_MODELS_PATH = Path(__file__).resolve().parents[1] / "config" / "models.yaml"


class TriageLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tool_calls: int = Field(8, ge=0, le=20)
    max_log_lines: int = Field(200, ge=20)
    max_log_chars: int = Field(12_000, ge=1_000)
    context_lines: int = Field(3, ge=0, le=20)
    max_jobs_per_run: int = Field(3, ge=1)
    timeout_seconds: float = Field(60, gt=0)


class ReviewLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tool_calls: int = Field(4, ge=0, le=20)  # read_file calls per chunk
    chunk_tokens: int = Field(6_000, ge=500)  # estimated diff tokens sent per model call
    total_tokens: int = Field(40_000, ge=500)  # estimated diff tokens reviewed per PR; the rest is listed as unreviewed
    max_output_tokens: int = Field(4_000, ge=256)  # max_tokens per call; a truncated answer counts as a failure
    max_findings_per_chunk: int = Field(15, ge=1, le=50)
    timeout_seconds: float = Field(90, gt=0)


class ModelsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt section must fail loudly, not be ignored

    roles: dict[str, str] = Field(min_length=1)
    # Provider-specific request parameters, keyed by model string and passed to LiteLLM unchanged.
    # They follow the model, so switching a role between providers never sends one provider's options to another.
    model_params: dict[str, dict[str, Any]] = {}
    ci_triage: TriageLimits = TriageLimits()
    pr_review: ReviewLimits = ReviewLimits()

    def model_for(self, role: str, env: dict[str, str] | None = None) -> str:
        """The role's model. `SHIPYARD_MODEL_<ROLE>` (e.g. SHIPYARD_MODEL_CI_TRIAGE) overrides the file."""
        env = os.environ if env is None else env
        if override := env.get(f"SHIPYARD_MODEL_{role.upper()}", "").strip():
            return override
        try:
            return self.roles[role]
        except KeyError:
            raise ConfigError(f"config/models.yaml has no model for role {role!r}") from None

    def params_for(self, model: str) -> dict[str, Any]:
        return dict(self.model_params.get(model, {}))


def load_models_config(path: Path | None = None) -> ModelsConfig:
    """Read models.yaml from the given path, the working directory, or the repo checkout."""
    path = path or (DEFAULT_MODELS_PATH if DEFAULT_MODELS_PATH.exists() else PACKAGE_MODELS_PATH)
    try:
        return ModelsConfig.model_validate(yaml.safe_load(path.read_text()))
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ConfigError(f"invalid models config {path}: {exc}") from None


def litellm_completion(**kwargs: Any) -> Any:
    import litellm  # imported lazily: it is large, and tests never need it

    litellm.suppress_debug_info = True
    return litellm.completion(**kwargs)


class LLMCall(BaseModel):
    """One model call, recorded for the audit trail and for Assignment 4's cost/latency comparisons."""

    role: str
    model: str
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    tool_calls: list[str] = []
    finish_reason: str | None = None
    error: str | None = None


class LLMReply(BaseModel):
    content: str | None
    tool_calls: list[dict[str, Any]]  # [{"id", "name", "arguments" (raw JSON string)}]
    finish_reason: str | None = None

    @property
    def truncated(self) -> bool:
        """The answer hit max_tokens, so its tool arguments may be cut off."""
        return self.finish_reason in ("length", "max_tokens")

    def as_message(self) -> dict[str, Any]:
        """The assistant message to append to the conversation."""
        message: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            message["tool_calls"] = [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in self.tool_calls
            ]
        return message


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def call_llm(
    completion: Completion,
    *,
    role: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    temperature: float | None = None,
    timeout: float = 60,
    extra_params: dict[str, Any] | None = None,
    max_tokens: int | None = None,
) -> tuple[LLMReply, LLMCall]:
    """Call the model once. Raises on provider errors; the caller decides how to degrade."""
    kwargs: dict[str, Any] = {**(extra_params or {}), "model": model, "messages": messages, "timeout": timeout}
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if tools:
        kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
    with tracing.llm_span(role, model, messages, tools) as span:
        reply, record = _send(completion, role, model, kwargs)
        tracing.record_llm(span, reply, record)
    return reply, record


def _send(completion: Completion, role: str, model: str, kwargs: dict[str, Any]) -> tuple[LLMReply, LLMCall]:
    started = time.perf_counter()
    response = completion(**kwargs)
    latency_ms = int((time.perf_counter() - started) * 1000)

    choice = _get(response, "choices")[0]
    message = _get(choice, "message")
    finish_reason = _get(choice, "finish_reason")
    calls = []
    for i, call in enumerate(_get(message, "tool_calls") or []):
        function = _get(call, "function")
        arguments = _get(function, "arguments") or "{}"
        calls.append(
            {
                "id": _get(call, "id") or f"call_{i}",
                "name": _get(function, "name"),
                "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
            }
        )
    usage = _get(response, "usage") or {}
    record = LLMCall(
        role=role,
        model=model,
        latency_ms=latency_ms,
        prompt_tokens=_get(usage, "prompt_tokens"),
        completion_tokens=_get(usage, "completion_tokens"),
        total_tokens=_get(usage, "total_tokens"),
        tool_calls=[c["name"] for c in calls],
        finish_reason=finish_reason,
    )
    log.info(
        "llm %s (%s): %d ms, tokens in=%s out=%s, tools=%s",
        role, model, latency_ms, record.prompt_tokens, record.completion_tokens, record.tool_calls,
    )
    return LLMReply(content=_get(message, "content"), tool_calls=calls, finish_reason=finish_reason), record
