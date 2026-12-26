"""Read-only triage tools: input validation, patch numbering, log search, file reads at the head SHA."""

from triage_scenarios import BY_KEY

from conftest import repo_path
from shipyard.agents.ci_triage.tools import TriageTools, number_patch, safe_repo_path

SHA = "3" * 40


def tools(reader=None, log_lines=("alpha", "Beta error", "gamma ERROR")):
    return TriageTools(reader, SHA, BY_KEY["C4"].files, list(log_lines))


def test_number_patch_shows_new_file_line_numbers():
    patch = "@@ -10,3 +10,3 @@ def f():\n     a = 1\n-    b = 2\n+    b = 3\n     c = 4\n\\ No newline at end of file"
    assert number_patch(patch).splitlines()[1:] == [
        "     10 |     a = 1", "-       |     b = 2", "+    11 |     b = 3", "     12 |     c = 4"]


def test_paths_are_validated():
    for bad in ("../secrets", "/etc/passwd", "a/../../b", "src/./x", "x?ref=main", "a\nb", ""):
        assert safe_repo_path(bad) is None
    assert safe_repo_path("src/payouts/fees.py") == "src/payouts/fees.py"
    assert "without '..'" in tools().call("read_file", '{"path": "../.env"}')


def test_read_file_reads_at_head_sha_with_a_get(reader, gh):
    route = gh.get(repo_path("/contents/src/payouts/fees.py"), params={"ref": SHA}).respond(
        200, text="line1\nline2\nline3\n")
    out = tools(reader).call("read_file", '{"path": "src/payouts/fees.py", "start_line": 2}')
    assert route.called and "    2 | line2" in out and "    1 | line1" not in out
    gh.get(repo_path("/contents/missing.py"), params={"ref": SHA}).respond(404, json={})
    assert "does not exist" in tools(reader).call("read_file", '{"path": "missing.py"}')
    assert {c.request.method for c in gh.calls} == {"GET", "POST"}  # POST = token mint only


def test_read_pr_patch_and_unchanged_files():
    out = tools().call("read_pr_patch", '{"filename": "src/payouts/settlement.py"}')
    assert "+    11 | import os" in out and "+    15 |     return value == None" in out
    assert "not changed by this PR" in tools().call("read_pr_patch", '{"filename": "README.md"}')


def test_search_log_is_case_insensitive_substring_and_masks_secrets():
    out = tools(log_lines=["ok", "token=pvh_live_7Qf3Kz9mX2pL8vN4cR6tY1wE5hJ0aD3s error"]).call(
        "search_log", '{"query": "ERROR"}')
    assert out.startswith("    2:") and "pvh_live_7Q…3s" in out and "aD3s" not in out
    assert "no log lines contain" in tools().call("search_log", '{"query": "(a+)+$"}')


def test_bad_tool_calls_return_errors_instead_of_raising():
    assert tools().call("delete_branch", "{}").startswith("error: unknown tool")
    assert tools().call("search_log", "not json").startswith("error: bad arguments")
    assert tools().call("search_log", '{"nope": 1}').startswith("error: bad arguments")
    assert "not available" in tools().call("read_file", '{"path": "a.py"}')


def test_transport_errors_from_github_go_back_to_the_model(reader, gh):
    import httpx

    gh.get(repo_path("/contents/app.py"), params={"ref": SHA}).mock(side_effect=httpx.ReadTimeout("slow"))
    out = tools(reader).call("read_file", '{"path": "app.py"}')
    assert out.startswith("error: read_file failed (ReadTimeout)")
