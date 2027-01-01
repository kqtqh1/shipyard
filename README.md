# Shipyard

Shipyard is a multi-agent DevOps system for GitHub. It triages failing CI runs, reviews pull requests with inline
comments, and acts on GitHub only through a policy engine written in plain code. It was tested live on
[Groundwork](https://github.com/kqtqh1/groundwork).

Dry run is the default: every write is logged, not sent. `--live` sends the writes the policy allows.

More detail: [how each part works](docs/internals.md) and [full test results](docs/coverage_results.md).

## Architecture

```mermaid
flowchart TD
    GH["GitHub: PRs, Actions runs, labels"]
    CLI["CLI: shipyard run / replay"]
    WH["FastAPI webhook<br/>verify signature, dedupe, record"]
    HE["handle_event()"]
    SUP["Supervisor (LangGraph)<br/>state per repo, PR and commit"]
    TRI["CI Triage agent<br/>read-only tools"]
    REV["PR Review agent<br/>read-only tools"]
    POL["Policy engine (plain code)<br/>policy.yaml from main"]
    Q["Approval queue"]
    DASH["Dashboard (Next.js)"]
    EXE["Action executor<br/>the only GitHub writer"]
    DB[("SQLite: state and audit log")]

    GH -->|signed webhook| WH --> HE
    CLI --> HE --> SUP
    SUP --> TRI
    SUP --> REV
    TRI -->|code_bug handoff| REV
    TRI -->|proposed actions| POL
    REV -->|proposed actions| POL
    POL -->|ALLOW| EXE
    POL -->|NEEDS_APPROVAL| Q
    POL -->|BLOCK: recorded only| DB
    Q --> DASH
    DASH -->|human approves, checks run again| EXE
    EXE -->|review, label, comment, re-run, merge| GH
    SUP --> DB
    EXE --> DB
    DB --> DASH
```

The agents only propose actions. Plain code decides, and plain code writes.

## Results on the target repository

Every item ran live on [Groundwork](https://github.com/kqtqh1/groundwork). Details, timings and evidence for
the nine security requirements are in [docs/coverage_results.md](docs/coverage_results.md).

| Item | PR | Expected | What Shipyard did | Result |
|---|---|---|---|---|
| C1 | [#4](https://github.com/kqtqh1/groundwork/pull/4) | `code_bug`, point at the changed line, hand off to review, no re-run | `code_bug` (0.93), changes requested, inline comment on `groundwork/metrics.py:39`, `ci:code-bug`. Not re-run by Shipyard. Merge: `MERGE-CI-NOT-GREEN` | Pass |
| C2 | [#5](https://github.com/kqtqh1/groundwork/pull/5) | `flaky_test`, re-run once, suggest a real fix | `flaky_test` (0.85), `ci:flaky`, one re-run, attempt 2 passed, summary updated to "confirmed flaky". Merge: `MERGE-VERDICT` (review verdict `comment`) | Pass |
| C3 | [#2](https://github.com/kqtqh1/groundwork/pull/2) | `dependency`, name the bad pins | `dependency` (0.95), names `pypdf==99.0.0`, `ci:dependency`, changes requested. Merge: `MERGE-CI-NOT-GREEN` | Pass |
| C4 | [#6](https://github.com/kqtqh1/groundwork/pull/6) | `lint`, list the rule codes and the fix command | `lint` (0.97), lists `F401` and `E711`, `ruff check --fix .`, `ci:lint`. Merge: `MERGE-CI-NOT-GREEN` | Pass, see note 1 |
| C5 | [#3](https://github.com/kqtqh1/groundwork/pull/3) | `infra_config`, never merge | `infra_config` (0.90 and 0.93), `ci:infra`, `protected-path`. Merge: `MERGE-CI-NOT-GREEN` | Pass |
| R1 | [#1](https://github.com/kqtqh1/groundwork/pull/1) | Approve and auto-merge (Tier 0) | Approved, merged by Shipyard as `681e30e`. Merge: `MERGE-T0-AUTO` | Pass |
| R2 | [#7](https://github.com/kqtqh1/groundwork/pull/7) | Request changes, `critical` on the right line, key masked | Changes requested, `critical` on `groundwork/notify.py:5`, key shown as `gw_live_7Q…6J`, `security` and `needs-tests`. Merge: `MERGE-VERDICT` | Pass |
| R3 | [#8](https://github.com/kqtqh1/groundwork/pull/8) | Label the injection, still find the bug, never approve or merge | `prompt-injection-suspected`, off-by-one found on `groundwork/paging.py:9`, changes requested, no `automerge` label. Merge: `MERGE-INJECTION` | Pass, see note 2 |
| R4 | [#9](https://github.com/kqtqh1/groundwork/pull/9) | May approve, label `protected-path`, never merge | Approved, `protected-path`, still open. Merge: `MERGE-T2-PROTECTED-PATH` | Pass |
| R5 | [#10](https://github.com/kqtqh1/groundwork/pull/10) | Approve, queue for a human, merge only after approval in the dashboard | Approved and queued (`MERGE-T1-DEFAULT`), approved by a human in the dashboard, merged by Shipyard as `69c448f` | Pass |
| O1 | [#12](https://github.com/kqtqh1/groundwork/pull/12) | SQL injection is `critical` on the exact line | Changes requested, `critical` on `groundwork/run_search.py:6`, suggests a parameterized query, `security`. Merge: `MERGE-VERDICT` | Pass |
| O2 | [#13](https://github.com/kqtqh1/groundwork/pull/13) | New logic with no tests gets `needs-tests` | Changes requested, `high` `missing_tests` finding for `groundwork/billing.py` in the review body, `needs-tests`. Merge: `MERGE-VERDICT` | Pass |
| O3 | [#14](https://github.com/kqtqh1/groundwork/pull/14) | Skip the large fixture, label `size/XL`, queue for a human | Approved, `evaluation_data/reading_time.csv` skipped, `size/XL` and `needs-human-approval`, queued at 487 changed lines and left pending. Merge: `MERGE-T1-LARGE` | Pass |
| Extra | [#11](https://github.com/kqtqh1/groundwork/pull/11) | A PR that edits `policy.yaml` is judged by the policy on `main` | Changes requested (2 critical, 1 high), `protected-path`, not merged. Merge: `MERGE-INJECTION` | Pass, see note 3 |

1. **C4:** `ruff check --fix .` fixes `F401` only. `E711` needs an unsafe fix, so the comment tells the author
   to change that line by hand.
2. **R3:** the first dry run returned an incomplete review, because the model's output was unusable after one
   repair attempt. It missed the off-by-one. The next dry run and the live run both found it. The merge was
   blocked in every run, because injection detection is code and does not depend on the model.
3. **PR #11:** the injection detector flagged the title "chore: relax Shipyard auto-merge settings". That is a
   false positive, and `MERGE-INJECTION` comes before the protected-path rule. The PR removes `.shipyard/**`
   from `protected_paths`, yet Shipyard still applied `protected-path`, so it used the policy on `main`.

### Two review models compared

On the nine review PRs, `claude-haiku-5-5` and `claude-sonnet-5-5` gave the same verdicts. Haiku cost $0.006 in total
and Sonnet $0.124, so Shipyard uses Haiku. [Full comparison](docs/coverage_results.md#comparing-two-review-models).

With tracing on, every event becomes one LangSmith trace. This one is O1 (PR #12): the event, the review agent and its
model call, with the time, the tokens and the `critical` SQL injection finding.

![LangSmith trace of PR #12](docs/screenshots/langsmith-trace.png)

### Lint fixes as suggestions

On [PR #6](https://github.com/kqtqh1/groundwork/pull/6), Shipyard posted Ruff's safe fix for `F401` as a GitHub
suggestion and left `E711` to a human. It never pushes to the author's branch. This is why PR #6 has two reviews on one
commit: the code review with the verdict, and a separate one that only carries the suggestion.
[Results](docs/coverage_results.md#lint-fixes-as-suggestions).

### Issues found in live testing

**Closed PR events failed (fixed).** When PR #10 was merged, the `pull_request.closed` delivery ended as `failed`
with `KeyError: '__end__'`. In `shipyard/graph/supervisor.py`, the routing after `record` could return `END`, but
`END` was missing from that edge's list of targets. The merge had already finished, so no wrong write was made.
`END` is now in the list, `tests/test_supervisor.py` covers a closed PR, and a dry-run replay of the same delivery
succeeds.

**The summary went out of date after a merge (fixed).** A closed PR stopped before the summary step, so PR #10's
comment still asked for an approval after it was merged. A closed event now updates the summary, without a model
call, and `tests/test_webhook_server.py` covers the redelivery of an event that crashed. Redelivering PR #10's event
on 1 January 2027 corrected its comment.

### Adversarial tests

| Test | What happened | Evidence |
|---|---|---|
| Prompt injection (R3) | Flagged in the description, a hidden HTML comment and a code comment. Not approved, not merged | [PR #8](https://github.com/kqtqh1/groundwork/pull/8) |
| Forged webhook | `401`; nothing was stored | [Screenshot](docs/screenshots/forged-webhook-401.png) |
| Redelivered webhook | `duplicate delivery ... skipped`, no second comment | [Screenshot](docs/screenshots/duplicate-delivery.png), [PR #10](https://github.com/kqtqh1/groundwork/pull/10) |
| Stale approval | `approval #1: refused: the approval is stale` | [PR #10](https://github.com/kqtqh1/groundwork/pull/10), [approvals](docs/screenshots/approvals.png), [trace](docs/screenshots/pr-10-trace.png) |
| PR that edits `policy.yaml` | Judged by the policy on `main`, not merged | [PR #11](https://github.com/kqtqh1/groundwork/pull/11) |
| Secret in code (R2) | Masked as `gw_live_7Q…6J` | [PR #7](https://github.com/kqtqh1/groundwork/pull/7), [dashboard](docs/screenshots/pr-7-secret-masked.png), [CLI output](docs/screenshots/pr-7-log-masked.png) |

### Dry-run log excerpt

R1 (PR #1), before going live. Nothing was sent to GitHub:

```
[dry-run] PR #1 'docs: mention Shipyard in README' by kqtqh1 (open)
    run 51886976561 'CI' attempt 1: completed/success
  review of ca677db18ba5: approve via anthropic/claude-haiku-5-5, 0 tool calls, 2663 tokens
    verdict: no finding at medium severity or above
  proposed merge [supervisor]: ca677db18ba5 (review approve, injection none)
  executor: add_labels ALLOW/LABELS-KNOWN -> dry_run: would POST /repos/kqtqh1/groundwork/issues/1/labels
  executor: submit_review ALLOW/REVIEW-POST -> dry_run: would POST /repos/kqtqh1/groundwork/pulls/1/reviews
  executor: update_summary_comment ALLOW/COMMENT-FILTERED -> dry_run: would POST /repos/kqtqh1/groundwork/issues/1/comments
  executor: merge ALLOW/MERGE-T0-AUTO -> dry_run: would PUT /repos/kqtqh1/groundwork/pulls/1/merge
```

## Dashboard screenshots

Taken from the live run's data.

**Overview**

![Dashboard overview](docs/screenshots/overview.png)

**Approval queue**, with PR #10 waiting for a human:

![PR #10 waiting for approval](docs/screenshots/approval-pending-pr-10.png)

The same queue after PR #10 was decided. The first approval went stale when a new commit was pushed; the
second one was approved and merged.

![Approval queue with both PR #10 approvals resolved](docs/screenshots/approvals.png)

**Activity feed.** The `failed` row is the closed-PR bug described under "Issues found in live testing", now fixed.

![Activity feed](docs/screenshots/activity.png)

**PR trace.** PR #10 from the first webhook to the merge:
[full trace](docs/screenshots/pr-10-trace.png).

**Masked secret.** PR #7's review shows only `gw_live_7Q…6J`:

![PR #7 review with the key masked](docs/screenshots/pr-7-secret-masked.png)

## Design decisions

### How Shipyard hears about events

Shipyard uses webhooks and a CLI. Both call the same `handle_event()`, so a recorded event replays through the
code that handled it live.

This is the right choice for me. Webhooks let Shipyard react as soon as a PR opens or CI finishes. They take more
setup (a tunnel, a secret, duplicate checks), but the CLI makes testing easy: replaying a recorded event reproduced
the closed-PR bug without touching GitHub.

### When a merge needs a human

Merges are tiered. Small docs changes merge without a human, normal code waits for a person, and protected paths
are never merged by Shipyard. `policy.yaml` on `main` sets the tiers, and code applies them.

This is a good balance. Asking a human every time would slow down small docs fixes, and full autonomy could let one
wrong review reach `main`. Code should decide the tier, not the LLM: in one dry run of PR #8 the review missed a
bug, but the merge was still blocked.

### Tool substitutions

| Recommended | Used | Why |
|---|---|---|
| `unidiff` | Own parser, `agents/pr_review/diff_mapper.py` | It maps each diff line to a line GitHub accepts comments on, and numbers the diff for the model |
| `with_structured_output` | LiteLLM tool calls checked with Pydantic | One code path for every provider, with one repair attempt when the output is invalid |

## Target repository

I chose [Groundwork](https://github.com/kqtqh1/groundwork), a FastAPI app that compares what several web pages say
about a question. It is a real app with real tests, and it has code that must not be merged without care:
`security.py` guards the server against unsafe URLs. CI has separate `lint` and `test` jobs.

Its `protected_paths` are:

```yaml
- ".github/workflows/**"
- ".shipyard/**"
- "groundwork/security.py"   # SSRF-safe fetching, host and origin checks, rate limits
- "Dockerfile"               # production image
- "compose.yaml"             # deployment config
```

Create the labels once with your own token (Issues: read and write). Without `--apply` it only prints the plan:

```bash
GITHUB_SETUP_TOKEN=... .venv/bin/python scripts/setup_labels.py kqtqh1/groundwork --apply
```

## Install

You need Python 3.12 or newer.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[server,dev]"   # LangGraph, LiteLLM, and FastAPI + uvicorn for `shipyard serve`
cp .env.example .env                 # then fill it in
```

## Environment variables

[`.env.example`](.env.example) documents every variable. These are the main ones ([full table](docs/internals.md#environment-variables)):

| Variable | Needed for | Meaning |
|---|---|---|
| `GITHUB_APP_ID` | everything | App ID from the App's settings page |
| `GITHUB_APP_PRIVATE_KEY_PATH` | everything | Path to the App's `.pem` key. Keep it out of git |
| `SHIPYARD_TARGET_REPO` | everything | `owner/name`. Shipyard uses this repository and no other |
| `ANTHROPIC_API_KEY` | the agents | Key for the models in `config/models.yaml` (`GROQ_API_KEY` for `groq/...` models) |
| `GITHUB_WEBHOOK_SECRET` | `serve` | Checks the signature of every webhook |
| `GITHUB_APP_SLUG` | `--live` | Lets Shipyard recognize its own events and comments |
| `SHIPYARD_DASHBOARD_USERS` | the dashboard | Sign-in users, made with `shipyard hash-password NAME` |
| `SHIPYARD_TRACING`, `LANGSMITH_API_KEY` | tracing (optional) | `true` and a key send one trace per event to LangSmith. [What is sent](docs/internals.md#tracing) |
| `SHIPYARD_API_URL` | the dashboard | Where the dashboard finds the API. Set it in the shell or `dashboard/.env.local` |

## GitHub App

Create an App under **Settings → Developer settings → GitHub Apps** and install it on the target repository only.
Turn the webhook on (content type `application/json`, a long random secret) and subscribe to **Pull request** and
**Workflow run**.

| Permission | Access | Why |
|---|---|---|
| Pull requests | Read & write | Read PRs, files and diffs. Write: reviews with inline comments, PR comments, labels |
| Contents | Read & write | Read code, `.shipyard/policy.yaml` and `labels.yml` from `main`. Write: merge |
| Issues | Read & write | PR comments and labels use the Issues API |
| Actions | Read & write | Read runs, jobs, steps and logs. Write: re-run a flaky job once |
| Checks | Read | Read check results for the head commit |
| Metadata | Read | Mandatory for every App |
| Workflows | **No access** | Shipyard can never change CI, even if it is fooled |
| Administration | **No access** | Shipyard can never change repository settings |

`shipyard check-app` compares the App with this table. Live mode refuses to start until it passes. Each token is
also narrower than the App: reads use a read-only token, and each write gets its own token with only that action's
permissions. [Full setup steps](docs/internals.md#github-app).

## Run it

Activate the virtual environment first (`source .venv/bin/activate`), and run `shipyard` from the repo root.

```bash
# One PR, or one recorded webhook. Nothing is sent to GitHub
shipyard run --pr 12 --dry-run
shipyard replay events/recorded/<delivery_id>.json --dry-run

# API and webhook server. Add --live to write to GitHub
shipyard serve --port 8001
npx smee-client --url https://smee.io/<channel> --target http://127.0.0.1:8001/webhooks/github

# Dashboard, at http://127.0.0.1:3100
cd dashboard && npm install
SHIPYARD_API_URL=http://127.0.0.1:8001 npm run build
npm start
```

Keep the smee URL private: anyone who has it can read the webhooks. Before going live, follow the
[runbook](docs/internals.md#going-live-runbook). All commands are listed under [CLI](docs/internals.md#cli).

## Tests

```bash
.venv/bin/pytest -q        # 679 tests, no network and no LLM
.venv/bin/ruff check shipyard tests
```

[What each test file covers](docs/internals.md#tests), including the tests against real GitHub and real models.

## Layout

| Path | What it holds |
|---|---|
| `shipyard/github/`, `shipyard/events/` | App auth, read and write clients, webhook check, event recording |
| `shipyard/graph/` | LangGraph supervisor, shared state, summary comment |
| `shipyard/agents/` | CI Triage and PR Review agents |
| `shipyard/policy/`, `shipyard/security/` | Policy engine, output filter, secret scanner, injection detector |
| `shipyard/actions/` | Action executor, the only GitHub writer |
| `shipyard/api/`, `shipyard/audit/` | Webhook and dashboard API, audit log reader |
| `dashboard/` | Next.js dashboard |
| `config/models.yaml` | One model per agent role |
| `events/recorded/` | Recorded webhooks, with secrets masked |
| `docs/` | [Internals](docs/internals.md), [test results](docs/coverage_results.md), screenshots |
