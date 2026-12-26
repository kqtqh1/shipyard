# CI log fixtures

Job logs for the CI checklist items, used by `tests/test_log_reducer.py`, `tests/test_ci_triage.py`
and the opt-in real-model test `tests/test_ci_triage_llm.py`. C1 is the kit's
`shipyard_kit/sample_events/job_log.code_bug.txt`.

These are **not** downloaded from GitHub Actions:

| File | Content | Framing |
|---|---|---|
| `c2_flaky_test.txt` | Real `pytest -q` output of a timing-dependent test in `payouts-lite` | GitHub log format added by hand |
| `c3_dependency.txt` | Real `pip install` resolver output for `fastapi==0.115.6` + `starlette==0.27.0` | GitHub log format added by hand |
| `c4_lint.txt` | Real `ruff check .` (0.8.4) output for an unused import and `== None` | GitHub log format added by hand |
| `c5_infra_config.txt` | Hand-written `actions/setup-python` failure for an unquoted `3.10` read as `3.1` | Hand-written |

## `groundwork/`: real GitHub Actions logs

Unmodified job logs from the checklist PRs on the pilot target repo `kqtqh1/groundwork`, saved from
`shipyard run --pr N --dry-run --no-triage --json` on 2026-12-26. Used by the "real" tests in
`tests/test_log_reducer.py`. Tokens in them were already masked by GitHub (`***`).

| File | PR | Failed job / step |
|---|---|---|
| `groundwork/c1_code_bug.txt` | #4 `c1-code-bug` | `test` / Unit tests (unittest) |
| `groundwork/c2_flaky_test.txt` | #5 `c2-flaky-test` | `test` / Unit tests (unittest) |
| `groundwork/c3_dependency.txt` | #2 `c3-dependency` | `test` / Install Python dependencies (`uv sync --locked`) |
| `groundwork/c4_lint.txt` | #6 `c4-lint` | `lint` / Lint (ruff 0.17, "full" output format) |
| `groundwork/c5_infra_config.txt` | #3 `c5-infra-config` | `lint` / Run astral-sh/setup-uv@v6 |
