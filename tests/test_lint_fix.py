"""Lint auto-fix: what is suggested, what is left alone, and how the suggestions reach GitHub.

Ruff really runs here (offline, on text from stdin). The unit cases use groundwork's PR #6 (C4): an unused import,
which Ruff can fix safely, and `!= None`, which it can't.
"""

from __future__ import annotations

import json
import subprocess

import httpx
import pytest
from review_scenarios import FAKE_KEY, review_submit
from test_supervisor import OLD, Harness, World
from triage_scenarios import submit

from conftest import API, KIT, repo_path
from shipyard.actions import build_executor
from shipyard.agents.ci_triage import lint_fix
from shipyard.agents.ci_triage.lint_fix import propose_lint_fix
from shipyard.agents.ci_triage.log_reducer import LintViolation
from shipyard.graph.store import Store
from shipyard.handler import ChangedFile, Commit, PRSnapshot

import yaml

POLICY = yaml.safe_load((KIT / "templates" / "policy.yaml").read_text())
SHA = OLD
PATH = "app/metrics.py"
SOURCE = ('"""Metrics."""\nimport os\nfrom math import log2\n\n\ndef average(values):\n'
          "    values = [v for v in values if v != None]\n    return log2(len(values))\n")
PATCH = ('@@ -1,6 +1,7 @@\n """Metrics."""\n+import os\n from math import log2\n \n \n def average(values):\n'
         "-    values = [v for v in values if v is not None]\n+    values = [v for v in values if v != None]\n"
         "     return log2(len(values))")
REPORTED = [LintViolation(path=PATH, line=2, code="F401"), LintViolation(path=PATH, line=7, code="E711")]


class Files:
    """The one reader call the fix makes."""

    def __init__(self, text: str | None):
        self.text, self.asked = text, []

    def get_file(self, path, ref=None):
        self.asked.append((path, ref))
        return self.text


def whole_file_patch(source: str) -> str:
    lines = source.split("\n")[:-1]
    return f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + ln for ln in lines)


def snapshot(patch: str | None = PATCH, path: str = PATH) -> PRSnapshot:
    return PRSnapshot(number=9, title="feat: metrics", body=None, author="dev", state="open", draft=False, html_url="",
                      base_ref="main", head_ref="f", head_sha=SHA, additions=2, deletions=1, commits=[
                          Commit(sha=SHA, message="feat: metrics")], diff=None,
                      files=[ChangedFile(filename=path, status="modified", additions=2, deletions=1, patch=patch)])


def propose(source=SOURCE, patch=PATCH, reported=REPORTED, policy=POLICY, path=PATH):
    return propose_lint_fix(Files(source), snapshot(patch, path), policy, reported)


def new_file(source: str, *codes: str, **kwargs):
    return propose(source, whole_file_patch(source), [LintViolation(path=PATH, line=1, code=c) for c in codes], **kwargs)


# --- what is suggested --------------------------------------------------------------------------------

def test_the_unused_import_is_removed_and_the_unsafe_fix_is_left_to_a_human():
    action, _ = propose()
    assert action.action == "submit_review" and action.kind == "lint_fix"
    review = action.review
    assert review["event"] == "COMMENT" and review["commit_id"] == SHA
    (comment,) = review["comments"]
    assert (comment["path"], comment["line"], comment["side"]) == (PATH, 2, "RIGHT")
    assert "start_line" not in comment  # GitHub rejects start_line == line and null
    assert comment["body"].endswith("```suggestion\n```")  # empty: the line is deleted
    assert "**Fixed by the suggestions:** `F401`" in review["body"]
    assert "**Still to fix by hand:** `E711`" in review["body"]
    assert "shipyard:review" not in review["body"]


def test_line_numbers_from_ci_are_not_trusted():
    """pull_request CI lints the merge commit, where the same line can have another number."""
    shifted = [v.model_copy(update={"line": v.line + 40}) for v in REPORTED]
    assert propose(reported=shifted)[0].review == propose()[0].review


def test_a_change_over_several_lines_has_a_start_line():
    source = "import os\nimport sys\nx = 1\n"
    (comment,) = new_file(source, "F401")[0].review["comments"]
    assert (comment["start_line"], comment["start_side"], comment["line"]) == (1, "RIGHT", 2)


def test_a_replaced_line_keeps_its_other_names():
    (comment,) = new_file("from os import path, sep\n\nprint(sep)\n", "F401")[0].review["comments"]
    assert "```suggestion\nfrom os import sep\n```" in comment["body"]


def test_backticks_in_the_code_cannot_close_the_block():
    (comment,) = new_file('print(f"```")\n', "F541")[0].review["comments"]
    assert comment["body"].endswith('````suggestion\nprint("```")\n````')


def test_the_policy_caps_the_number_of_suggestions():
    source = "".join(f"import mod{i}\nx{i} = {i}\n" for i in range(15))
    review = new_file(source, *["F401"] * 15)[0].review
    assert len(review["comments"]) == POLICY["review"]["max_inline_comments"] == 10
    assert "`F401` ×10" in review["body"] and "by hand:** `F401` ×5" in review["body"]


# --- what is not --------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", [
    dict(patch="@@ -6,2 +6,2 @@\n def average(values):\n-    values = [v for v in values if v is not None]\n"
               "+    values = [v for v in values if v != None]"),  # the import is outside the diff
    dict(patch=None),  # GitHub left the patch out
    dict(reported=REPORTED[1:]),  # only the unsafe one
    dict(reported=[LintViolation(path="app/other.py", line=2, code="F401")]),  # not a file of this PR
    dict(reported=[LintViolation(path=PATH, line=2, code="I001")]),  # its fix depends on the repository's settings
    dict(reported=[LintViolation(path=PATH, line=2, code="F999")]),  # no such rule: ruff refuses
    dict(source=SOURCE.replace("\n", "\r\n")),
    dict(source=None),  # the file is gone
    dict(source=SOURCE.replace("import os", "import os, re")),  # the diff shows another text
    dict(source="def broken(:\n" + SOURCE),
])
def test_nothing_is_suggested_when_it_is_not_clearly_safe(case):
    action, notes = propose(**case)
    assert action is None and notes


def test_protected_and_skipped_paths_are_left_alone():
    protected = json.loads(json.dumps(POLICY))
    protected["merge"]["protected_paths"].append(PATH)
    assert propose(policy=protected)[0] is None
    skipped = json.loads(json.dumps(POLICY))
    skipped["review"]["skip_paths"].append("app/**")
    assert propose(policy=skipped)[0] is None


def test_the_policy_must_allow_reviews():
    without = json.loads(json.dumps(POLICY))
    without["actions"]["allowed"].remove("submit_review")
    assert propose(policy=without) == (None, []) and propose(policy=None) == (None, [])


def test_a_line_with_a_secret_is_never_suggested():
    """Masked, it would put the mask into the code."""
    action, _ = new_file(f'KEY = f"{FAKE_KEY}"\n\nprint(f"hi")\n', "F541", "F541")
    (comment,) = action.review["comments"]
    assert comment["line"] == 3 and FAKE_KEY not in json.dumps(action.review)


def test_ruff_problems_never_fail_the_triage(monkeypatch):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired("ruff", 1)

    monkeypatch.setattr(lint_fix.subprocess, "run", slow)
    action, notes = propose()
    assert action is None and "ruff failed (TimeoutExpired)" in notes[0]


def test_the_prs_own_ruff_settings_are_not_loaded(tmp_path, monkeypatch):
    (tmp_path / "ruff.toml").write_text('lint.ignore = ["F401"]\n')
    monkeypatch.chdir(tmp_path)
    assert propose()[0] is not None


# --- through the supervisor and the executor ----------------------------------------------------------

LINT_LOG = (f"##[group]Run ruff check .\n{PATH}:2:8: F401 [*] `os` imported but unused\n"
            f"{PATH}:7:41: E711 Comparison to `None` should be `cond is not None`\nFound 2 errors.\n"
            "##[error]Process completed with exit code 1.\n")
LINT = dict(category="lint", confidence=0.95, root_cause="unused import", suggested_fix="remove it",
            evidence=["F401 [*] `os` imported but unused"], lint_rules=["F401", "E711"], fix_command="ruff check --fix .")


@pytest.fixture
def make(settings, reader, gh, tmp_path):
    world = World(gh, remember_writes=True)
    world.files = [{"filename": PATH, "status": "modified", "additions": 2, "deletions": 1, "patch": PATCH}]
    gh.get(url__regex=r"/actions/jobs/\d+/logs(?:\?.*)?$").respond(200, text=LINT_LOG)
    gh.get(repo_path(f"/contents/{PATH}"), params={"ref": OLD}).respond(200, text=SOURCE)
    stores = []

    def build(dry_run=False, db="state.db") -> Harness:
        store = Store(tmp_path / db)
        stores.append(store)
        h = Harness(world=world, store=store, settings=settings, reader=reader)
        h.executor = build_executor(settings, store, reader, dry_run=dry_run, http=httpx.Client(base_url=API))
        return h

    build.world = world
    yield build
    for s in stores:
        s.close()


def reviews(world) -> list[dict]:
    return [json.loads(r.content) for r in world.writes if r.url.path.endswith("/reviews")]


def lint_reviews(world) -> list[dict]:
    return [r for r in reviews(world) if "shipyard:lint-fix" in r["body"]]


@pytest.mark.parametrize("review_first", [True, False])
def test_the_suggestions_and_the_review_are_both_posted_once(make, review_first):
    h = make()
    h.triage_llm.responses, h.review_llm.responses = [submit(**LINT)], [review_submit()]
    steps = [h.opened, lambda: h.ci(OLD, "failure")]
    for step in steps if review_first else steps[::-1]:
        step()
    assert len(reviews(make.world)) == 2 and len(lint_reviews(make.world)) == 1
    assert {r["event"] for r in reviews(make.world)} == {"APPROVE", "COMMENT"}
    h.opened()  # any later event
    assert len(reviews(make.world)) == 2


def test_another_ci_attempt_does_not_post_the_same_suggestions_again(make):
    h = make()
    h.triage_llm.responses = [submit(**LINT), submit(**LINT)]
    h.ci(OLD, "failure")
    h.ci(OLD, "failure", attempt=2)
    assert len(h.triage_llm.requests) == 2 and len(lint_reviews(make.world)) == 1


def test_a_new_state_file_does_not_post_them_again(make):
    for db in ("one.db", "two.db"):
        h = make(db=db)
        h.triage_llm.responses = [submit(**LINT)]
        h.ci(OLD, "failure")
    assert len(lint_reviews(make.world)) == 1


def test_a_timed_out_post_is_found_by_its_own_marker(make):
    h = make()
    h.triage_llm.responses = [submit(**LINT)]
    sent = []

    def lost_answer(request):
        if not request.url.path.endswith("/reviews"):
            return None
        sent.append(request)
        make.world._remember(request)
        raise httpx.ReadTimeout("timed out", request=request)

    make.world.write_hook = lost_answer
    first = h.ci(OLD, "failure")
    assert [e.status for e in first.executions if e.action == "submit_review"] == ["in_doubt"]
    h.review_llm.responses = [review_submit()]
    make.world.write_hook = None
    h.opened()
    assert len(sent) == 1 and lint_reviews(make.world) == []
    assert len(reviews(make.world)) == 1  # the real review is not mistaken for the lost one


def test_low_confidence_suggests_nothing(make):
    h = make()
    h.triage_llm.responses = [submit(**{**LINT, "confidence": 0.4})]
    h.ci(OLD, "failure")
    assert reviews(make.world) == []


def test_it_only_ever_uses_the_review_endpoint(make):
    h = make(dry_run=True)
    h.triage_llm.responses = [submit(**LINT)]
    h.ci(OLD, "failure")
    assert make.world.writes == []
    fix = [r for r in h.executor.writer.requests if r["action"] == "submit_review"]
    assert [(r["method"], r["path"].rsplit("/", 1)[1]) for r in fix] == [("POST", "reviews")]
    assert all("contents" not in r["path"] and "/git/" not in r["path"] for r in h.executor.writer.requests)
