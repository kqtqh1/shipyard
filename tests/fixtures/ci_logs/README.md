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

Replace or extend them with logs from the target repository's real Actions runs once the checklist
PRs exist (`shipyard run --pr N --dry-run --json` prints each failed job's log).
