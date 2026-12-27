# Diff fixtures

Real pull request diffs used by `tests/test_diff_mapper.py`.

## `groundwork/`: real GitHub PR patches

Unmodified per-file patches from the checklist PRs on the pilot target repo `kqtqh1/groundwork`.
They were saved on 2026-12-26 in two steps:

- The `.patch` files are the `patch` field of `GET /pulls/{n}/files`, saved from
  `shipyard run --pr N --dry-run --no-triage --json`.
- The `.head` files are the same file at the PR's head commit, saved with `git show <sha>:<path>`.

Each fixture's name is `pr<N>_<path>`, with every `/` in the path replaced by `__`.

The tests check that every line the diff mapper marks as new-file line N is exactly line N of the
`.head` file. If a PR branch is ever force-pushed, fetch both files again from the new head.

| Files | PR | Branch | Head SHA | Changed file |
|---|---|---|---|---|
| `pr1_README.md.*` | #1 | `docs/shipyard-note` | `ca677db18ba5` | `README.md` |
| `pr2_pyproject.toml.*` | #2 | `c3-dependency` | `9defc35e3e0d` | `pyproject.toml` |
| `pr3_.github__workflows__ci.yml.*` | #3 | `c5-infra-config` | `f0ef661d681d` | `.github/workflows/ci.yml` |
| `pr4_groundwork__metrics.py.*` | #4 | `c1-code-bug` | `61dc473bf237` | `groundwork/metrics.py` |
| `pr5_tests__test_metrics_speed.py.*` | #5 | `c2-flaky-test` | `76fdab6717d2` | `tests/test_metrics_speed.py` |
| `pr6_groundwork__metrics.py.*` | #6 | `c4-lint` | `cf8e762c9578` | `groundwork/metrics.py` |
