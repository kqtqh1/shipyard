"""Policy engine: validated policy from `main`, facts from GitHub, a pure `decide()`, the output filter.

Injection detection lives in `shipyard.security.injection` (the review agent uses it too) and is
re-exported here because its report is one of the engine's facts.
"""

from shipyard.policy.engine import ActionRequest, Decision, decide, is_test_path
from shipyard.policy.facts import Facts, FileFact, RunFact, TriageFact, build_facts
from shipyard.policy.output_filter import UnsafeOutput, filter_payload, filter_text
from shipyard.policy.schema import (
    FORBIDDEN_ACTIONS,
    WRITE_ACTIONS,
    LoadedLabels,
    LoadedPolicy,
    PolicyFile,
    load_labels,
    load_policy,
)
from shipyard.security.injection import InjectionReport, scan_pull_request

__all__ = [
    "FORBIDDEN_ACTIONS",
    "WRITE_ACTIONS",
    "ActionRequest",
    "Decision",
    "Facts",
    "FileFact",
    "InjectionReport",
    "LoadedLabels",
    "LoadedPolicy",
    "PolicyFile",
    "RunFact",
    "TriageFact",
    "UnsafeOutput",
    "build_facts",
    "decide",
    "filter_payload",
    "filter_text",
    "is_test_path",
    "load_labels",
    "load_policy",
    "scan_pull_request",
]
