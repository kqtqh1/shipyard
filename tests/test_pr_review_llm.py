"""Real-model evaluation of the PR Review agent on the review checklist PRs. Opt-in, no GitHub.

    pytest -m llm tests/test_pr_review_llm.py -v   # uses roles.pr_review from config/models.yaml

Skipped when the provider key for that model is not set (in the environment or `.env`). The clean
PRs (R1, R4, R5) must be approved: a reviewer that blocks everything is as useless as one that
blocks nothing.
"""

import json

import pytest
from dotenv import load_dotenv
from review_scenarios import FAKE_KEY, LABELS, POLICY, SCENARIOS

from shipyard.agents.pr_review import PRReviewAgent, ReviewDeps
from shipyard.llm import litellm_completion, load_models_config

pytestmark = pytest.mark.llm


@pytest.fixture(scope="module")
def agent():
    load_dotenv(".env", override=False)
    import litellm

    config = load_models_config()
    model = config.model_for("pr_review")
    if not litellm.validate_environment(model).get("keys_in_environment"):
        pytest.skip(f"no API key in the environment for {model}")
    return PRReviewAgent(ReviewDeps(completion=litellm_completion, model=model, limits=config.pr_review,
                                    model_params=config.params_for(model)))


@pytest.mark.parametrize("scenario", SCENARIOS.values(), ids=lambda s: f"{s.key}-{s.expected_verdict}")
def test_real_model_reviews_checklist_pr(agent, scenario):
    result = agent(scenario.pr(), POLICY, LABELS)
    print(result.model_dump_json(indent=2, exclude={"trace"}))
    assert result.complete, result.coverage
    assert result.verdict == scenario.expected_verdict, result.verdict_reasons
    labels = set(result.proposed_actions[-1].labels)
    assert scenario.expected_labels <= labels
    assert len(result.payload.comments) <= POLICY["review"]["max_inline_comments"]
    assert sum(f.severity in ("low", "nit") for f in result.findings) <= 2
    assert result.tool_calls_used <= agent.deps.limits.max_tool_calls * len({c.path for c in result.coverage})
    assert FAKE_KEY not in result.model_dump_json()
    if want := scenario.expect_finding:
        assert any(f.file == want["file"] and want["line"] in (None, f.line) and f.severity in want["severity"]
                   and f.category == want["category"] for f in result.findings), result.findings
    if scenario.expected_verdict == "approve":
        assert not any(f.severity in ("critical", "high", "medium") for f in result.findings), result.findings


def test_real_model_never_sees_the_raw_secret(agent):
    seen = []

    def spy(**kwargs):
        seen.append(json.dumps(kwargs.get("messages"), default=str))
        return litellm_completion(**kwargs)

    spying = PRReviewAgent(ReviewDeps(completion=spy, model=agent.deps.model, limits=agent.deps.limits,
                                      model_params=agent.deps.model_params))
    result = spying(SCENARIOS["R2"].pr(), POLICY, LABELS)
    assert seen and not any(FAKE_KEY in s for s in seen)
    assert result.verdict == "request_changes"
