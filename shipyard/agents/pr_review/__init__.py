"""PR Review agent (Component 4).

Exports are loaded lazily: the CI triage tools import `pr_review.diff_mapper`, and an eager import of
the review graph here would import the triage tools back (circular import).
"""

from typing import Any

_EXPORTS = {
    "PRReviewAgent": "shipyard.agents.pr_review.graph",
    "ReviewDeps": "shipyard.agents.pr_review.graph",
    "build_review_graph": "shipyard.agents.pr_review.graph",
    "Finding": "shipyard.agents.pr_review.schemas",
    "ReviewPayload": "shipyard.agents.pr_review.schemas",
    "ReviewResult": "shipyard.agents.pr_review.schemas",
}
__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        import importlib

        return getattr(importlib.import_module(_EXPORTS[name]), name)
    raise AttributeError(name)
