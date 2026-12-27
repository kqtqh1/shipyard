"""Helpers shared by the agents: untrusted-content blocks and recovery of leaked tool-call markup."""

from __future__ import annotations

import json
import re
from typing import TypeVar

from pydantic import BaseModel, ValidationError

M = TypeVar("M", bound=BaseModel)

# Some models occasionally switch to their own XML tool-call markup inside a JSON string value, e.g.
# {"root_cause": "...</root_cause>\n<parameter name=\"evidence\">[\"FAIL: ...\"]</parameter>..."}.
LEAKED_PARAMETER = re.compile(r'</\w+>\s*<parameter name="(\w+)">')
TRAILING_CLOSE_TAG = re.compile(r"\s*</\w+>\s*$")


TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$")


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH.search(path))


def escape_untrusted(text: str) -> str:
    """Stop untrusted data from closing its own <untrusted_...> block early."""
    return text.replace("</untrusted", "<\\/untrusted")


def untrusted_block(tag: str, text: str) -> str:
    return f"<untrusted_{tag}>\n{escape_untrusted(text)}\n</untrusted_{tag}>"


def salvage_leaked_parameters(arguments: str, schema: type[M]) -> M | None:
    """Recover top-level fields the model wrote as markup inside another string field.

    Deterministic; None if that is not what happened. Only adds fields that are missing at the top level
    and named in the schema; the result is validated as usual.
    """
    try:
        data = json.loads(arguments)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    known = set(schema.model_fields)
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
        return schema.model_validate(data)
    except ValidationError:
        return None
