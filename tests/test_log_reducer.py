"""Deterministic log reducer, on the kit's sample log and on the C2-C5 fixture logs."""

from triage_scenarios import KIT_LOG, LOGS

from shipyard.agents.ci_triage.log_reducer import clean_lines, failed_section, reduce_log

KIT = KIT_LOG.read_text()


def test_kit_log_keeps_only_the_failed_pytest_step():
    reduced = reduce_log(KIT, "Run tests")
    assert reduced.section == "Run pytest -q"  # API step name differs from the log header
    assert reduced.original_lines == 45
    assert reduced.reduced_lines < reduced.original_lines
    assert "Successfully installed" not in reduced.text  # the install step is not the failed one
    assert "Cleaning up orphan processes" not in reduced.text
    for line in ("E       assert 235 == 236", "tests/test_fees.py:15: AssertionError",
                 "FAILED tests/test_api.py::test_fee_quote - assert 235 == 236",
                 ">       assert fee.mdr_paise == 236", "##[error]Process completed with exit code 1."):
        assert line in reduced.text


def test_timestamps_and_colour_codes_are_removed():
    lines = clean_lines(KIT + "2026-12-11T09:14:14.2213001Z \x1b[31mred\x1b[0m\n")
    assert lines[8] == "pip install -r requirements.txt -r requirements-dev.txt"  # bare "[36;1m" codes
    assert lines[-1] == "red"  # real ESC sequences
    assert not any(line.startswith("2026-") for line in lines)
    assert "" in lines  # timestamp-only lines become empty, not dropped


def test_kit_log_signals():
    signals = reduce_log(KIT).signals
    assert signals.failing_tests == [
        "tests/test_fees.py::test_credit_card_mdr_rounds_half_up",
        "tests/test_fees.py::test_netbanking_exact_half_rounds_up",
        "tests/test_api.py::test_fee_quote",
    ]
    assert "tests/test_fees.py:15: AssertionError" in signals.error_locations
    assert signals.tests_ran is True
    assert signals.lint_codes == [] and signals.dependency_lines == []


def test_flaky_log_keeps_the_timing_assertion():
    reduced = reduce_log((LOGS / "c2_flaky_test.txt").read_text())
    assert reduced.signals.failing_tests == ["tests/test_retry.py::test_retry_is_fast"]
    assert ">       assert time.perf_counter() - start < 0.015" in reduced.text
    assert "time.sleep(random.uniform(0.005, 0.030))" in reduced.text


def test_dependency_failure_contains_no_test_output():
    reduced = reduce_log((LOGS / "c3_dependency.txt").read_text(), "Install dependencies")
    assert reduced.section == "Run pip install -r requirements.txt -r requirements-dev.txt"
    assert reduced.signals.tests_ran is False and reduced.signals.failing_tests == []
    assert "pytest" not in reduced.text.replace("requirements-dev.txt", "")
    assert "fastapi 0.115.6 depends on starlette<0.42.0 and >=0.40.0" in reduced.text
    assert any("ResolutionImpossible" in line for line in reduced.signals.dependency_lines)
    assert "The user requested starlette==0.27.0" in reduced.text


def test_lint_rule_codes_are_extracted():
    reduced = reduce_log((LOGS / "c4_lint.txt").read_text(), "Ruff")
    assert reduced.section == "Run ruff check ."
    assert reduced.signals.lint_codes == ["E402", "F401", "E711"]
    assert reduced.signals.lint_violations[1].model_dump() == {
        "path": "src/payouts/settlement.py", "line": 11, "code": "F401"}
    assert "Found 3 errors." in reduced.text
    assert reduced.signals.tests_ran is False


def test_lint_codes_in_github_annotation_format():
    raw = "##[group]Run ruff check --output-format=github .\n##[endgroup]\n" \
          "##[error]src/app.py:3:8: F401 `os` imported but unused\n"
    assert reduce_log(raw).signals.lint_codes == ["F401"]


def test_setup_failure_keeps_the_step_inputs():
    reduced = reduce_log((LOGS / "c5_infra_config.txt").read_text())
    assert reduced.section == "Run actions/setup-python@v5"
    assert "  python-version: 3.1" in reduced.text  # the header block shows the bad input
    assert reduced.signals.error_annotations == [
        "The version '3.1' with architecture 'x64' was not found for Ubuntu 24.04."]
    assert reduced.signals.tests_ran is False


def test_section_falls_back_to_step_name_then_last_step_without_error_annotation():
    lines = ["##[group]Run make build", "ok", "##[group]Run make test", "boom", "##[group]Post job cleanup."]
    assert failed_section(lines, "make test")[:2] == (2, 4)
    assert failed_section(lines, "no such step")[:2] == (2, 4)  # last non-Post step
    assert failed_section(["just text"], None) == (0, 1, None)


def test_line_and_character_caps_are_enforced_and_reported():
    noisy = "##[group]Run pytest -q\n" + "\n".join(f"E   assert {i} == 0" for i in range(1000)) + \
            "\n##[error]Process completed with exit code 1.\n"
    reduced = reduce_log(noisy, max_lines=50)
    assert reduced.truncated is True
    assert reduced.original_lines == 1002
    assert reduced.reduced_lines <= 51
    assert "reduced lines omitted" in reduced.text
    assert "##[error]Process completed" in reduced.text  # the tail survives truncation
    assert len(reduce_log(noisy, max_lines=5000, max_chars=2000).text) < 2100


def test_no_markers_keeps_the_tail():
    raw = "##[group]Run ./deploy.sh\n" + "\n".join(f"step {i}" for i in range(300)) + "\n"
    reduced = reduce_log(raw, max_lines=40)
    assert "step 299" in reduced.text and "step 100\n" not in reduced.text
    assert reduced.reduced_lines <= 43  # header block + omission marker + tail


def test_adversarial_long_lines_are_cut_and_reduce_quickly():
    import time

    attack = "requires but " * 4000 + "x" + "_" * 3 + " a" * 5000
    raw = f"##[group]Run pytest -q\n{attack}\n##[error]Process completed with exit code 1.\n"
    started = time.perf_counter()
    reduced = reduce_log(raw)
    assert time.perf_counter() - started < 1.0
    assert max(len(line) for line in reduced.text.splitlines()) < 1_100
    assert "…(line truncated)" in reduced.text


UNITTEST_LOG = """\
2026-12-25T10:00:00.0000000Z ##[group]Run uv run python -m unittest discover
2026-12-25T10:00:00.0000000Z uv run python -m unittest discover
2026-12-25T10:00:00.0000000Z ##[endgroup]
2026-12-25T10:00:05.0000000Z F
2026-12-25T10:00:05.0000000Z ======================================================================
2026-12-25T10:00:05.0000000Z FAIL: test_total (tests.test_fees.TestFees.test_total)
2026-12-25T10:00:05.0000000Z ----------------------------------------------------------------------
2026-12-25T10:00:05.0000000Z Traceback (most recent call last):
2026-12-25T10:00:05.0000000Z   File "/home/runner/work/app/app/tests/test_fees.py", line 4, in test_total
2026-12-25T10:00:05.0000000Z     self.assertEqual(1 + 1, 3)
2026-12-25T10:00:05.0000000Z AssertionError: 2 != 3
2026-12-25T10:00:05.0000000Z
2026-12-25T10:00:05.0000000Z ----------------------------------------------------------------------
2026-12-25T10:00:05.0000000Z Ran 12 tests in 0.004s
2026-12-25T10:00:05.0000000Z
2026-12-25T10:00:05.0000000Z FAILED (failures=1)
2026-12-25T10:00:05.0000000Z ##[error]Process completed with exit code 1.
"""

UV_LOG = """\
2026-12-25T10:00:00.0000000Z ##[group]Run uv sync --locked
2026-12-25T10:00:00.0000000Z uv sync --locked
2026-12-25T10:00:00.0000000Z ##[endgroup]
2026-12-25T10:00:01.0000000Z Using CPython 3.13.1
2026-12-25T10:00:02.0000000Z   × No solution found when resolving dependencies:
2026-12-25T10:00:02.0000000Z   ╰─▶ Because requests==2.32.3 depends on urllib3>=1.21.1,<3 and your project depends on requests==2.32.3, we can conclude that your project depends on urllib3>=1.21.1,<3.
2026-12-25T10:00:02.0000000Z       And because your project depends on urllib3==1.0, we can conclude that your project's requirements are unsatisfiable.
2026-12-25T10:00:02.0000000Z ##[error]Process completed with exit code 1.
"""


def test_unittest_failure_signals():
    reduced = reduce_log(UNITTEST_LOG)
    assert reduced.signals.tests_ran is True
    assert reduced.signals.failing_tests == ["tests.test_fees.TestFees.test_total"]
    assert {"unittest", "traceback"} <= set(reduced.signals.markers_found)
    assert "AssertionError: 2 != 3" in reduced.text
    assert 'File "/home/runner/work/app/app/tests/test_fees.py", line 4, in test_total' in reduced.text


def test_unittest_pre_3_11_test_id_gets_the_method_name():
    log = UNITTEST_LOG.replace("(tests.test_fees.TestFees.test_total)", "(tests.test_fees.TestFees)")
    assert reduce_log(log).signals.failing_tests == ["tests.test_fees.TestFees.test_total"]


def test_uv_resolution_failure_is_a_dependency_signal():
    reduced = reduce_log(UV_LOG)
    assert reduced.signals.tests_ran is False and reduced.signals.failing_tests == []
    assert "dependency" in reduced.signals.markers_found
    assert any("urllib3==1.0" in line for line in reduced.signals.dependency_lines)
    assert any("No solution found when resolving" in line for line in reduced.signals.dependency_lines)


def test_earlier_step_errors_with_continue_on_error_do_not_hide_the_failed_step():
    log = """\
##[group]Run ruff check .
ruff check .
##[endgroup]
##[error]app.py:1:8: F401 `os` imported but unused
##[group]Run python -m unittest discover -s tests
python -m unittest discover -s tests
##[endgroup]
FAIL: test_total (tests.test_fees.TestFees.test_total)
AssertionError: 2 != 3
Ran 3 tests in 0.010s
FAILED (failures=1)
##[error]Process completed with exit code 1.
##[group]Post Run actions/checkout@v4
##[error]Post step noise
"""
    reduced = reduce_log(log)
    assert reduced.section == "Run python -m unittest discover -s tests"
    assert reduced.signals.failing_tests == ["tests.test_fees.TestFees.test_total"]
    assert reduced.signals.lint_codes == []


# --- Real GitHub Actions logs from the pilot target repo (tests/fixtures/ci_logs/groundwork/) ----------

REAL = LOGS / "groundwork"


def real(name: str, step: str | None = None):
    return reduce_log((REAL / f"{name}.txt").read_text(), step)


def test_real_code_bug_log_finds_the_failing_unittest():
    reduced = real("c1_code_bug", "Unit tests")
    assert reduced.section.startswith("Run uv run python") and "unittest discover" in reduced.section
    assert reduced.signals.tests_ran is True
    assert reduced.signals.failing_tests == ["test_metrics.RetrievalMetricTests.test_perfect_and_miss"]
    assert "AssertionError" in reduced.text and len(reduced.text.splitlines()) <= 200


def test_real_flaky_log_keeps_the_timing_assertion():
    reduced = real("c2_flaky_test", "Unit tests")
    assert reduced.signals.failing_tests == ["test_metrics_speed.PercentileSpeedTests.test_percentile_is_fast"]
    assert "assertLess" in reduced.text or "not less than" in reduced.text


def test_real_dependency_log_has_no_test_output_and_names_the_pin():
    reduced = real("c3_dependency", "Install Python dependencies")
    assert reduced.section == "Run uv sync --locked"
    assert reduced.signals.tests_ran is False and reduced.signals.failing_tests == []
    assert any("pypdf==99.0.0" in line for line in reduced.signals.dependency_lines)


def test_real_lint_log_in_ruff_full_format_yields_codes_and_locations():
    reduced = real("c4_lint", "Lint")
    assert reduced.signals.lint_codes == ["F401", "E711"]
    assert [(v.path, v.line) for v in reduced.signals.lint_violations] == [
        ("groundwork/metrics.py", 8), ("groundwork/metrics.py", 72)]
    assert reduced.signals.tests_ran is False


def test_real_setup_failure_is_an_infra_signal_with_the_step_inputs():
    reduced = real("c5_infra_config", "Run astral-sh/setup-uv@v6")
    assert reduced.section == "Run astral-sh/setup-uv@v6"
    assert reduced.signals.error_annotations == ["No version found for 0.135"]
    assert "infra" in reduced.signals.markers_found and reduced.signals.tests_ran is False
    assert 'version: 0.135' in reduced.text  # the step's inputs are kept
