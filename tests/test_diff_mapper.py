"""Diff mapper: hunk parsing, commentable lines and numbered rendering.

The property tests use real GitHub `patch` fields from the pilot target repo's PRs together with each
file's content at the PR head (tests/fixtures/diffs/groundwork/): every mapped new-file line must
carry exactly the text of that line in the real file.
"""

from pathlib import Path

import pytest

from shipyard.agents.pr_review.diff_mapper import map_file, number_patch, parse_patch

REAL = Path(__file__).parent / "fixtures" / "diffs" / "groundwork"
REAL_PATCHES = sorted(REAL.glob("*.patch"))


@pytest.mark.parametrize("patch_path", REAL_PATCHES, ids=lambda p: p.stem)
def test_real_patches_map_every_line_to_the_file_at_head(patch_path):
    head_lines = patch_path.with_suffix(".head").read_text().split("\n")
    diff = map_file("f", "modified", patch_path.read_text())
    assert diff.has_patch and diff.commentable
    for hunk in diff.hunks:
        for line in hunk.lines:
            if line.new is not None:
                assert head_lines[line.new - 1] == line.text, (patch_path.stem, line)
        assert sum(ln.new is not None for ln in hunk.lines) == hunk.new_count
        assert sum(ln.old is not None for ln in hunk.lines) == hunk.old_count


def test_there_are_real_fixtures():
    assert len(REAL_PATCHES) >= 6


def test_real_lint_pr_added_lines_are_the_two_violations():
    diff = map_file("groundwork/metrics.py", "modified", (REAL / "pr6_groundwork__metrics.py.patch").read_text())
    assert diff.added == {8: "import os", 72: "    values = [v for v in values if v != None]"}


PATCH = """\
@@ -10,4 +10,5 @@ def quote(amount):
     fee = amount * RATE
-    return round(fee)
+    fee = fee.quantize(PAISA)
+    return fee
 
     # end
@@ -40,2 +41,2 @@ class X:
-    a = 1
+    a = 2
     b = 3"""


def test_hunks_and_line_numbers():
    h1, h2 = parse_patch(PATCH)
    assert (h1.old_start, h1.old_count, h1.new_start, h1.new_count) == (10, 4, 10, 5)
    assert [(ln.kind, ln.old, ln.new) for ln in h1.lines] == [
        ("context", 10, 10), ("delete", 11, None), ("add", None, 11), ("add", None, 12),
        ("context", 12, 13), ("context", 13, 14)]
    assert [(ln.kind, ln.new) for ln in h2.lines] == [("delete", None), ("add", 41), ("context", 42)]


def test_commentable_lines_are_added_and_context_lines_on_the_right_side():
    diff = map_file("app.py", "modified", PATCH)
    assert diff.commentable == {10, 11, 12, 13, 14, 41, 42}
    assert diff.added == {11: "    fee = fee.quantize(PAISA)", 12: "    return fee", 41: "    a = 2"}
    assert diff.new_text(13) == "" and diff.new_text(15) is None and diff.new_text(40) is None


def test_rendering_numbers_every_new_line():
    assert number_patch(PATCH).splitlines()[1:5] == [
        "     10 |     fee = amount * RATE",
        "-       |     return round(fee)",
        "+    11 |     fee = fee.quantize(PAISA)",
        "+    12 |     return fee",
    ]


def test_new_file_hunk_without_counts():
    diff = map_file("one.txt", "added", "@@ -0,0 +1 @@\n+only line")
    assert diff.added == {1: "only line"} and diff.commentable == {1}


def test_no_newline_marker_is_ignored():
    patch = "@@ -1,2 +1,2 @@\n a\n-b\n\\ No newline at end of file\n+c\n\\ No newline at end of file"
    assert map_file("f", "modified", patch).added == {2: "c"}


def test_content_starting_with_diff_markers_is_content():
    patch = "@@ -1,2 +1,3 @@\n---- heading\n-++ old\n+++ counter\n+--- rule\n+@@ not a hunk @@"
    diff = map_file("notes.md", "modified", patch)
    assert diff.added == {1: "++ counter", 2: "--- rule", 3: "@@ not a hunk @@"}


def test_only_newline_splits_lines():
    patch = "@@ -1 +1,2 @@\n-old\n+form\x0cfeed and\u2028separator\n+next"
    assert map_file("f", "modified", patch).added == {1: "form\x0cfeed and\u2028separator", 2: "next"}


def test_crlf_content_is_kept_verbatim():
    assert map_file("f", "modified", "@@ -0,0 +1 @@\n+windows line\r").added == {1: "windows line\r"}


def test_removed_file_has_no_commentable_lines():
    diff = map_file("gone.py", "removed", "@@ -1,2 +0,0 @@\n-a\n-b")
    assert diff.has_patch and diff.commentable == set()


@pytest.mark.parametrize("patch", [None, ""])
def test_files_without_patch(patch):
    diff = map_file("logo.png", "added", patch)
    assert not diff.has_patch and diff.commentable == set() and diff.render() == ""


def test_pure_rename_keeps_previous_path():
    diff = map_file("new/name.py", "renamed", None, previous_path="old/name.py")
    assert diff.previous_path == "old/name.py" and not diff.has_patch


def test_full_git_diff_headers_before_the_first_hunk_are_skipped():
    patch = "diff --git a/f b/f\nindex 1..2 100644\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n+b"
    assert map_file("f", "modified", patch).added == {1: "b"}


def test_wrong_counts_do_not_swallow_the_next_hunk():
    patch = "@@ -1,9 +1,9 @@\n a\n@@ -20 +20 @@\n-x\n+y"
    diff = map_file("f", "modified", patch)
    assert diff.added == {20: "y"} and 1 in diff.commentable
