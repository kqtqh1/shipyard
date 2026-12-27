# Shipyard

Shipyard is a multi-agent DevOps system for GitHub. It triages failing CI runs, reviews pull requests
with inline comments, and acts on GitHub only through a deterministic policy engine.

> **Status: foundation, CI Triage agent, PR Review agent and supervisor.** The current build:
> - authenticates as a GitHub App;
> - reads PR and CI data from the target repository;
> - normalizes `pull_request` and `workflow_run` events;
> - routes each event through a LangGraph supervisor that runs the CI Triage and PR Review agents and
>   keeps their results per commit in SQLite;
> - proposes a merge once a review and green CI exist for the same commit;
> - writes the text of the PR summary comment;
> - runs `shipyard run --pr N --dry-run`.
>
> It makes **no write calls to GitHub**: proposed actions, the review payload and the summary are
> printed, never executed. The policy engine, the action executor, webhooks and the dashboard come later.

## Layout

```
shipyard/                    # this repo
├── shipyard/
│   ├── cli.py               # `shipyard run --pr N --dry-run`
│   ├── config.py            # settings from env, secret-masking log filter
│   ├── handler.py           # handle_event(): the one entry point for CLI, replay and webhooks
│   ├── graph/
│   │   ├── supervisor.py    # LangGraph supervisor: routing, handoffs, merge gate, proposals
│   │   ├── store.py         # SQLite shared state per (repo, PR, head SHA), staleness
│   │   ├── ci.py            # CI status of one commit across workflows and attempts
│   │   └── summary.py       # the one PR summary comment, rendered by code
│   ├── llm.py               # models.yaml loader, one LiteLLM call with token/latency tracing
│   ├── redact.py            # regex secret masking (logs, LLM input, agent output)
│   ├── globs.py             # skip_paths matching (`**` recursive, `*` within one folder)
│   ├── security/
│   │   ├── secrets.py       # secret scanner for added diff lines, masked copy of the diff
│   │   └── injection.py     # prompt-injection detector: title, description, commits, code comments
│   ├── agents/ci_triage/
│   │   ├── log_reducer.py   # deterministic: failed step, error lines, signals, size cap
│   │   ├── graph.py         # LangGraph subgraph: prepare -> llm <-> tools -> finalize
│   │   ├── tools.py         # read_file, read_pr_patch, search_log (read-only)
│   │   ├── prompts.py       # system prompt, trusted facts, untrusted blocks
│   │   ├── actions.py       # category -> proposed actions, from policy.yaml and labels.yml on main
│   │   └── schemas.py       # TriageOutput (model), TriageResult, ProposedAction, ReviewHandoff
│   ├── agents/common.py     # untrusted blocks, test-path rule, leaked tool-markup salvage
│   ├── agents/pr_review/
│   │   ├── diff_mapper.py   # unified diff -> commentable new-file lines, numbered diff for the model
│   │   ├── planning.py      # deterministic: mask, scan, skip_paths, token budget, chunks, manifest
│   │   ├── graph.py         # LangGraph subgraph: llm <-> read_file per chunk -> finalize
│   │   ├── prompts.py       # severity rubric, untrusted PR blocks
│   │   ├── finalize.py      # locate, merge, dedupe, sort, caps, verdict, payload (deterministic)
│   │   ├── policy.py        # review rules from policy.yaml, validated
│   │   └── schemas.py       # ReviewOutput (model), Finding, ReviewPayload, ReviewResult
│   ├── github/
│   │   ├── auth.py          # App JWT -> installation token (read-only, one repo), cached and renewed
│   │   ├── reader.py        # read-only REST client (GET only, target repo only)
│   │   └── errors.py
│   └── events/
│       ├── models.py        # Pydantic payload schemas + NormalizedEvent
│       └── normalize.py     # payload -> NormalizedEvent | Ignored
├── config/models.yaml       # one LiteLLM model per agent role, per-model provider options, agent limits
├── events/recorded/         # recorded webhook payloads (filled once webhooks are added; committed)
├── scripts/setup_labels.py  # one-time label setup with YOUR token, not part of the agent
├── tests/                   # fixtures/ci_logs/: C2-C5 job logs; fixtures/diffs/: real groundwork PR patches
└── shipyard_kit/            # assignment kit: templates, sample events, playbook
```

## Install

You need Python 3.12 or newer.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"   # includes LangGraph and LiteLLM
cp .env.example .env                 # then fill it in
```

## Environment variables

`.env.example` documents every variable. The table below lists the ones Shipyard reads today.

| Variable | Required | Meaning |
|---|---|---|
| `GITHUB_APP_ID` | yes | App ID from the App's settings page |
| `GITHUB_APP_PRIVATE_KEY_PATH` | yes | Path to the App's `.pem` private key. Keep the key outside the repo. `.gitignore` excludes `*.pem` |
| `SHIPYARD_TARGET_REPO` | yes | `owner/name`. Shipyard reads this repository and no other |
| `GITHUB_APP_SLUG` | recommended | Used to ignore Shipyard's own events (`<slug>[bot]`) |
| `GITHUB_APP_INSTALLATION_ID` | no | Looked up from the target repo when empty |
| `SHIPYARD_DEFAULT_BRANCH` | no | Branch the policy and labels are read from. Default `main` |
| `GITHUB_API_URL` | no | Default `https://api.github.com` |
| `SHIPYARD_LOG_LEVEL` | no | Default `INFO` |
| `SHIPYARD_DB_PATH` | no | SQLite file for the supervisor's shared state. Default `data/shipyard.db` (git-ignored) |
| `ANTHROPIC_API_KEY`, or `GROQ_API_KEY` when a role uses a `groq/...` model | for the agents | The key LiteLLM needs for the roles in `config/models.yaml`. Without it, triage returns `unknown`, the review is incomplete, and the run continues |
| `SHIPYARD_LIVE_PR` | live tests only | An open PR number in the target repo |

## GitHub App

Create the App under **Settings → Developer settings → GitHub Apps → New GitHub App**:

1. Set **Webhook** to inactive for now. It is turned on, with its secret, when webhooks are added.
2. Set **Where can this App be installed** to "Only on this account".
3. Set the repository permissions from the table below.
4. Generate a private key and note the App ID.
5. Install the App on the **target repository only**. Choose "Only select repositories", not "All repositories".

The permissions follow the assignment's least-privilege set:

| Permission | Access | Why |
|---|---|---|
| Pull requests | Read & write | Read PRs, files and diffs. Later: reviews, inline comments, merges |
| Contents | Read & write | Read code, `.shipyard/policy.yaml` and `labels.yml` from `main`. Later: merge |
| Issues | Read & write | Later: labels and the summary comment (PR comments use the Issues API) |
| Actions | Read & write | Read runs, jobs, steps and logs. Later: re-run a flaky job once |
| Checks | Read | Read check results for the head commit |
| Metadata | Read | Mandatory for every App |
| Workflows | **No access** | Shipyard can never change CI, even if it is fooled |
| Administration | **No access** | Shipyard can never change repository settings |

**The token used now is narrower than the App.** Each installation token is requested with
`repositories: [<target repo>]` and read-only permissions for pull requests, contents, actions,
checks and metadata. As a result, GitHub refuses any write made with this token, and refuses any
access to another repository.

## Target repository

The target repository must meet the assignment's minimum requirements:

- It is public and owned by you.
- Its CI has separate `lint` and `test` jobs, and CI is green on `main`.
- It has at least 5 tests.
- It has at least two sensitive paths.

The pilot target is [Groundwork](https://github.com/kqtqh1/groundwork) (`kqtqh1/groundwork`), a
FastAPI app that compares what several web pages say about a question. Its tests run with
`unittest` (`tests/`) and Playwright (`tests/e2e/`). The Shipyard-relevant parts:

| Path | What it is |
|---|---|
| `groundwork/` | The application package |
| `groundwork/security.py` | SSRF-safe fetching, host and origin checks, rate limits. **Protected** |
| `Dockerfile`, `compose.yaml` | Image and deployment config. **Protected** |
| `docs/`, `*.md` | Docs-only changes here are the Tier 0 candidates |
| `.github/workflows/ci.yml` | Jobs `lint` (ruff), `test` (mypy, unit and browser tests) and `docker` |
| `.shipyard/policy.yaml` | The kit's policy, with Groundwork's protected paths |
| `.shipyard/labels.yml` | The kit's label list |

Its `protected_paths` are:

```yaml
- ".github/workflows/**"
- ".shipyard/**"
- "groundwork/security.py"
- "Dockerfile"
- "compose.yaml"
```

CI installs with `uv sync --locked`, so a change to `pyproject.toml` pins without a matching
`uv.lock` fails at install. That is the C3 dependency case. Push the CI and `.shipyard/` changes
to `main`, and check that CI is green there before opening any checklist PR.

After that, create the labels. `scripts/setup_labels.py` uses **your** fine-grained token, with
Issues read & write on the target repo only. It never uses the App's token. It prints its plan
unless you pass `--apply`, and it is safe to run again.

```bash
GITHUB_SETUP_TOKEN=... .venv/bin/python scripts/setup_labels.py kqtqh1/groundwork          # plan
GITHUB_SETUP_TOKEN=... .venv/bin/python scripts/setup_labels.py kqtqh1/groundwork --apply
```

## CLI

```bash
shipyard run --pr 12 --dry-run              # summary: PR, CI, triage, review, proposals, summary comment
shipyard run --pr 12 --dry-run --json       # everything as JSON, including traces and the review payload
shipyard run --pr 12 --dry-run --fresh      # re-run triage and review instead of reusing stored results
shipyard run --pr 12 --dry-run --db x.db    # another SQLite state file
shipyard run --pr 12 --dry-run --no-triage  # skip the CI triage agent
shipyard run --pr 12 --dry-run --no-review  # skip the PR review agent
shipyard run --pr 12 --dry-run --no-triage --no-review  # gather only, no LLM calls
```

Run `shipyard` from the repo root: it reads `.env` from the current directory only.
Dry-run is the default and currently the only mode. `handle_event(..., dry_run=False)` raises an error.

`run --pr N` builds a `pull_request` event and calls `handle_event()`, which is the same path that
webhooks and `shipyard replay` will use later. `handle_event()` makes only read-only calls. In order,
it:

1. Normalizes the event. Drafts, unhandled actions, other repositories and Shipyard's own events are
   ignored. A `workflow_run` PR reference that points at another repository is not trusted.
2. If a `workflow_run` event has no PR reference on the target, finds the PR by its head SHA. A draft
   PR reached this way is ignored too.
3. Fetches the PR snapshot: details, changed files with patches, unified diff, commits and head SHA.
   If the PR has moved past the event's commit, it flags the event as `stale`.
4. Lists every CI run on the event's SHA. For failed runs it fetches the failed jobs, the first
   failed step and the job log; on a `workflow_run` event only for the run the event is about.
5. Loads `.shipyard/policy.yaml` and `labels.yml` from the default branch, never from the PR.
6. Hands this context to the supervisor (below).

Each CLI run is a new delivery. Stored triage and review results are reused, so running the same PR
again makes no model call unless `--fresh` is given.

Printed output, summary and `--json`, is secret-masked: known patterns plus every value the secret
scanner finds in the PR's patches, diff, description and commits. Raw CI logs are masked by pattern
only, so still don't paste `--json` output anywhere public.

## Supervisor

```
record ──► triage? ──► decide ──► review? ──► gate ──► summarize
  │                                                     ▲
  └──────────────── duplicate delivery ─────────────────┘
```

The supervisor (`graph/supervisor.py`) is a LangGraph `StateGraph`. The two agents are their own
compiled subgraphs, called from its nodes. Routing is plain code:

| Event | Route |
|---|---|
| `pull_request` | Review the head. Triage any failed CI job on it that is not triaged yet |
| `workflow_run` failed | Triage the event's failed jobs (not other workflows', not an older attempt). Review only when triage hands off a `code_bug` |
| `workflow_run` green | No model call. Re-check whether a merge can be proposed |
| Event for an old SHA | Record its CI runs under that SHA. Nothing else |
| Delivery seen before | Nothing new. The summary comes from stored state |

**Shared state.** SQLite (`graph/store.py`) holds, per `(repo, PR, head SHA)`:
- CI runs, kept per run attempt;
- triage results, per job attempt;
- reviews, per revision;
- proposals, unique per key;
- pending approvals;
- model calls, with role, model, tokens, latency and error per call.

Only masked agent output is stored, never patches, logs or PR descriptions. Proposals are marked
*proposed*; whether they were posted is for the executor to record. Proposals are rebuilt from stored
results on every event, so an error after a result was saved can't lose them. A triage that hit a
model error is retried once. A new review revision supersedes the older revision's proposals, only
the newest summary text stays proposed, and triage of a replaced CI attempt (e.g. a passing re-run)
no longer applies. The file records a schema version; a file from an older version is refused with
a message to delete it (it only holds dry-run state).

**Stale state.** The live PR head, as GitHub reports it, decides what is current:
- On every event, all rows of that PR for any other SHA become `stale`: triage, reviews, proposals
  and pending approvals.
- A late event for an old commit is recorded and changes nothing. It can never mark the new head stale.
- After the agents run, the head is fetched again. If someone pushed in the meantime, the results
  are stored as stale and nothing is proposed.

**Handoff.** When triage finds a `code_bug` in a file the PR changed, the review gets the failing
test and error.
- If CI failed before the review, the first review gets the handoff.
- If the review came first and has no finding on the handed-off line, the review runs once more with
  it. That second run is stored as revision 2. A review whose model call failed is retried on the
  next event.
- A SHA gets at most 3 review revisions.

**Merge proposal.**
- A merge is proposed only when a stored review and green CI exist for the **same** SHA, whichever
  arrived last. Green means the latest attempt of every workflow on that SHA succeeded. A workflow
  that concluded `skipped` or `neutral` ran no checks and is left out.
- The PR must also be open, and the policy must be valid and allow `merge`.
- The proposal carries the SHA, the review verdict and the injection flag. It is proposed whatever
  the verdict: the policy engine (later) decides, the supervisor never allows or blocks.
- The injection check runs again on every event, because a description can be edited after the review.
- A proposal follows its facts. If a re-run fails, the merge proposal is withdrawn. If CI turns green
  again, it comes back. If the facts change (an edited description, a new review revision), the
  proposal is updated or superseded, and its pending approvals become stale.

**Summary comment.** `graph/summary.py` renders one comment per PR, with the marker
`<!-- shipyard:summary -->`. It shows:
- CI status per workflow;
- triage results;
- the review verdict;
- prompt injection;
- the merge state;
- the policy result ("not evaluated yet" until the policy engine exists);
- what a human needs to do.

Text from the PR or a model can't `@mention` anyone or open an HTML comment. The supervisor proposes
`update_summary_comment` with the text; the executor (later) finds the comment by marker and bot
login, and edits it.

**Tracking.** The result carries a trace per node (latency, model calls, models, tokens), and every
model call is stored in `agent_runs` with its delivery ID and commit SHA.

## CI Triage agent

```
failed job ─► log reducer ─► prepare ─► llm ◄──► tools ─► finalize ─► TriageResult
             (deterministic)            (≤ 8 read-only calls)  (deterministic)
```

1. **Log reducer** (`log_reducer.py`, no LLM). It strips timestamps and ANSI codes, and keeps only the
   failed step. That step is found from the first `##[error]` line, because API step names
   (`Run tests`) rarely match log headers (`Run pytest -q`). Within it, the reducer keeps the step's
   inputs and the lines around error markers: pytest `FAILED`/`E`/`>` lines, tracebacks, resolver
   errors, lint rule codes and setup errors. It caps the result at `max_log_lines`/`max_log_chars`
   and reports the original and reduced line counts. An install or setup failure therefore never
   shows the model test output.
2. **Facts.** Code computes plain facts and sends them with the log: failed job and step, attempt,
   failing tests and whether the PR added, modified or didn't touch each test file, changed files,
   lint codes, resolver lines, and whether tests ran. These help the model tell a test of changed
   code (`code_bug`) from a new non-deterministic test (`flaky_test`). They are evidence, not answers.
3. **Model** (LangGraph subgraph, LiteLLM, model `roles.ci_triage`). It may call `read_file` (at the
   head SHA), `read_pr_patch` (with new-file line numbers) and `search_log` (substring search),
   up to `max_tool_calls`. When the budget is spent, only `submit_triage` is offered, and the model
   must call it. Its arguments are validated against `TriageOutput`. One invalid answer gets one
   repair attempt. After that, or on any provider error, the result is `unknown`.
4. **Finalize** (deterministic).
   - Evidence lines the model didn't copy verbatim from the log are dropped. With none left, the
     result becomes `unknown`.
   - `ci_triage.categories`, `min_confidence_to_act`, the re-run rules and `actions.allowed` come
     from `policy.yaml` on `main`, validated with Pydantic (threshold 0–1, known categories,
     non-negative re-run count). There are no built-in fallback values: if the policy is missing or
     invalid, nothing is acted on, only `needs-human-triage` is proposed, and the result names the problem.
   - Only labels listed in `labels.yml` on `main` are proposed.

| Category | Proposed actions |
|---|---|
| `code_bug` | `add_labels` `ci:code-bug`, `post_comment`. If the suspected file is in the PR: a `handoff` to PR review. Never a re-run |
| `flaky_test` | `add_labels` `ci:flaky`, `rerun_failed_jobs` once (attempt ≤ `max_reruns_per_run`), `post_comment` with a real fix |
| `dependency` | `add_labels` `ci:dependency`, `post_comment` naming the conflicting pins |
| `lint` | `add_labels` `ci:lint`, `post_comment` with rule codes and the fix command |
| `infra_config` | `add_labels` `ci:infra`, `post_comment` pointing at the workflow configuration |
| `unknown`, or confidence below the threshold | `add_labels` `needs-human-triage` only |

**Safety.**
- The agent returns proposals only. It has no write tool, and nothing in this build executes them.
- The log, file contents and tool outputs go into `<untrusted_…>` blocks. Data can't close those
  blocks early, and the system prompt says text inside them is never an instruction.
- Secrets are masked before the log reaches the model, in tool outputs and in the whole result
  (comment bodies, evidence, trace). Provider keys are also masked in log lines.
- `read_file` refuses `..`, absolute paths and odd characters. `search_log` is a substring search,
  so a model can't send a catastrophic regex.

**Observability.** Each `TriageResult` carries a `trace` with one entry per model call: model,
prompt, completion and total tokens, latency, the tools it called, and any error. It also records
`tool_calls_used` and `log_stats`. The results are plain Pydantic models, ready for the audit log and
for Assignment 4's evaluation harness.

## PR Review agent

```
PR head ─► plan ─────────────────► llm ◄──► read_file ─► (next chunk) ─► finalize ─► ReviewResult
          (deterministic: mask,      per chunk, ≤ 4 calls                (deterministic: locate,
           scan, skip, budget)                                            verdict, caps, payload)
```

1. **Diff mapper** (`diff_mapper.py`). Each file's patch is parsed into hunks. Every line gets its
   new-file line number, and only added and context lines on the RIGHT side are commentable. The
   parser counts lines from the hunk headers instead of trusting line prefixes, so content such as
   `++x` or `-- rule` is never mistaken for a header. The model sees the diff numbered as
   `+    12 | code`, and every finding must cite one of those numbers.
2. **Plan** (`planning.py`, no LLM).
   - Every added line is scanned for secrets, including in skipped files. The model only ever sees
     the masked diff.
   - The PR title, description, commit messages and added code comments are checked for prompt
     injection.
   - Files matching `review.skip_paths` are not sent. Each other file is sent whole if it fits.
     Code goes first, then config, tests and prose. Files are packed into chunks of `chunk_tokens`
     until `total_tokens` is spent; files beyond that are `over_budget`, and an oversized file is
     cut at hunk boundaries (`partially_reviewed`).
   - Every chunk also gets a manifest of all changed files, so the model knows tests exist elsewhere
     in the PR before it reports `missing_tests`.
3. **Model** (LangGraph subgraph, model `roles.pr_review`). Per chunk, the model may call `read_file`
   at the head SHA up to `max_tool_calls` times, then must call `submit_review`. Its findings are
   validated against `ReviewOutput`: file, line, quoted code, severity, category, title,
   explanation, optional fix. A cut-off or invalid answer gets one repair; after that, or on a
   provider error, the chunk's files are `failed`.
4. **Finalize** (`finalize.py`, deterministic), in this order:
   1. Locate each finding. A cited line that is commentable is kept. Otherwise the finding is moved
      to the line holding its quoted code; failing that, it goes into the review body. Findings on
      files outside the PR are dropped.
   2. Add the secret scanner's findings (critical, security).
   3. Merge duplicates, sort by severity, keep at most 2 low/nit findings.
   4. Compute the verdict over all findings. A finding in `blocking_severities` (critical, high)
      gives `request_changes`. A remaining finding at medium or above gives `comment`. Anything else
      gives `approve`.
   5. Withhold approval (`comment`) when a file was not fully reviewed, when injection is suspected,
      or when the policy is missing or invalid.
   6. Post at most `max_inline_comments` (10) findings inline; the rest go into the body.
   7. Propose labels (`security`, `needs-tests`, `prompt-injection-suspected`, `shipyard:reviewed`),
      filtered by `labels.yml` and `actions.allowed`.
   8. Build the payload: `commit_id` is the head SHA, comments are on the RIGHT side, and the body
      starts with `<!-- shipyard:review sha=… -->`, so each commit is reviewed once. Mask the whole
      result again.

| Severity | Examples |
|---|---|
| critical | hardcoded secrets, SQL or command injection, auth bypass |
| high | wrong money arithmetic, data loss, new money logic without tests |
| medium | unhandled edge cases, flaky tests, missing error handling |
| low / nit | small clarity and style points, at most 2 per review |

**Safety.**
- The agent returns a proposed review only. Nothing in this build posts it.
- The file manifest, title, description, CI handoff, scanner notes and diff go into `<untrusted_…>`
  blocks that data can't close.
  The system prompt says text inside them is never an instruction.
- Injection never decides the verdict. It can only withhold approval and add a label. The detector
  needs both an AI term and a directive, so ordinary code comments don't trigger it.
- Secrets are masked in the model input, in `read_file` output, in the result and in CLI output.
- Without a valid policy nothing is skipped, approval is withheld and no payload is prepared.

**Known limitations.**
- A handoff that arrives after the review produces a second review (revision 2) of the same commit.
  The executor will have to decide how to post it, given one review per commit.
- "Already reviewed this SHA" needs `GITHUB_APP_SLUG` to recognize the App's own reviews. Without it,
  Shipyard logs a warning and reviews again.
- `read_file` output is masked by pattern. A file that mentions both PEM markers in code has the text
  between them masked, so the model sees less of it.

## Tests

```bash
.venv/bin/pytest -q                             # mocked: 289 tests, no network, no LLM
SHIPYARD_LIVE_PR=<n> .venv/bin/pytest -m live   # live GitHub: real App, read-only, 3 tests
.venv/bin/pytest -m llm -v                      # live LLM: triage on C1-C5 logs (6), review of R1-R5/O1-O2 (8)
```

**Mocked tests.** All GitHub traffic is mocked with `respx`. Requests that no mock matches fail the
test. The tests generate a fresh RSA key and never read `.env`. They use the kit's
`sample_events/*.json` and `job_log.code_bug.txt` directly.

| File | Covers |
|---|---|
| `test_auth.py` | JWT claims and signature; token scoped to one repo with read-only permissions; caching and renewal; installation lookup; errors that don't leak the key; log masking; settings validation |
| `test_github_reader.py` | GET-only with the installation token; pagination through `Link`, including `/repositories/<id>` links; refusal of other hosts; diffs too large to return; retries on rate limits; plain 403 not retried; token refresh on 401; 404s; PR lookup by SHA with fallback; jobs and steps; log redirect fetched without `Authorization`; expired logs; YAML loaded from `main` |
| `test_events.py` | All three kit fixtures; SHA-based PR resolution left to the handler; ignoring drafts, unhandled actions, other repositories and Shipyard's own bot (but not Dependabot); PR references from other repositories; rejection of malformed SHAs |
| `test_handler.py` | Failed job and first failed step from the kit log; only GET requests apart from the token mint; PR found by SHA; no open PR; stale head; missing policy; ignored events make no calls; live mode refused; drafts reached through CI; CI events list every run on the SHA but fetch jobs only for their own |
| `test_cli.py` | `run --pr 3 --dry-run` summary with triage, review, proposals and summary comment; dry-run is the default; `--json` with trace; `--no-triage`, `--no-review`, `--fresh`; a second run reuses stored results; LLM failure not fatal; triage handoff reaches the review; secrets masked in summary, `--json` and model input; exit codes for missing configuration (2) and GitHub errors (1) |
| `test_supervisor.py` | Through `handle_event()` with a temp SQLite file. Regressions: other workflows and older attempts are not triaged; older review revisions, older summaries and replaced CI attempts are superseded; a non-mapping `merge:` policy doesn't crash; triage is kept per PR when two PRs share a head; old state files are refused; proposals survive a GitHub error after the review; a merge proposal is withdrawn on a failed re-run and comes back; edits and new revisions invalidate approvals; a late event leaves the summary unchanged; handoffs after a fresh revision; a failed triage is retried once. Both event orders (review then green CI, green CI then review) give exactly one merge proposal and no model call on green CI. A merge is proposed whatever the verdict, and never on failed CI. `pull_request.synchronize.json` makes the old review, merge proposal and pending approval stale, in both orders of the new commit's CI and review. Late CI and late events for the old commit change nothing. A push during the review discards its proposals. The handoff after the review triggers one review revision. A handoff already covered triggers none. CI failing before the review hands off into the first review. Redelivered events make no model calls or rows. A failed review is retried, a stored one reused unless `--fresh`. An App review on GitHub suppresses only `submit_review`. CI status across workflows and attempts. The summary comment, neutralized text and live injection scan. A missing policy blocks the merge proposal. No secret in the database file. Tokens and latency per agent run |
| `test_diff_mapper.py` | Real groundwork PR patches: every commentable line matches the file at the head SHA; no-count hunks, no-newline markers, `++`/`--` content, CRLF, form feeds, renames, removed files, wrong counts |
| `test_globs.py` | `skip_paths` semantics: `**`, `*`, basename patterns |
| `test_secret_scan.py` | Provider keys and bearer tokens on the right line; quoted assignments found but code not; PEM blocks as one finding, fully masked, never carried past non-key lines or across hunks; identifiers like `get_prod_configuration` not keys; removed and context lines masked but not reported |
| `test_injection.py` | Directives aimed at AI reviewers in titles, descriptions, hidden HTML comments, commits and code comments; ordinary text and code not flagged |
| `test_pr_review.py` | With a scripted LLM: verdict rules and `blocking_severities`; secret finding on its line and masked everywhere; relocation by quoted code; body-only and file-level findings; dedupe and sort; low/nit cap; inline cap; injection labelled and never approved; untrusted blocks; `skip_paths`; chunks, manifest and budget; missing patches; provider errors, repair and truncation; `read_file` budget; missing or invalid policy; label filtering; handoffs |
| `test_log_reducer.py` | Kit log and C2-C5 logs: failed step found by `##[error]`, long adversarial lines cut, with and without `##[endgroup]`; timestamps and colour codes removed; signals; no test output for install failures; step inputs kept; GitHub-annotation lint codes; line and character caps; tail fallback |
| `test_ci_triage.py` | With a scripted LLM: C1-C5 mapped to the policy's actions and labels; handoff; one re-run only; low confidence and `unknown`; threshold and allowed actions from policy; missing policy; unknown labels dropped; evidence grounding and cap; tool use, tool budget and forced answer; repair, then fallback; provider errors; missing log; secret masking before and after the model; log text kept inside its untrusted block; facts; real LiteLLM response objects (mock mode, offline) |
| `test_triage_tools.py` | Path validation; file reads at the head SHA (GET only); numbered patches; log search with masking; bad tool calls |
| `test_setup_labels.py` | The label script's create, update and skip plan |

**Live LLM tests.** `test_ci_triage_llm.py` runs the real `roles.ci_triage` model on the C1-C5 logs.
It checks the category, evidence, actions and pins/rules for each, plus one log that tells the agent
to call a lint failure flaky. It is skipped unless the provider key is set. The C2-C5 logs are real
tool output in a hand-made GitHub frame, and C5 is hand-written; see `tests/fixtures/ci_logs/README.md`.

`test_pr_review_llm.py` runs the real `roles.pr_review` model on the review checklist PRs in
`tests/review_scenarios.py`. The clean PRs (R1, R4, R5) must be approved; the others must get the
expected verdict, finding and label. It also checks that the raw secret never reaches the model.

**Live tests.** `test_live_github.py` runs against the real App and target repository. It mints a
token and checks that GitHub granted only read permissions on the target repo alone, loads the policy and labels from `main`, and runs `run --pr` on a real PR. The tests are
skipped unless `SHIPYARD_LIVE_PR` and the App variables are set.

## Design notes

- **Read and write are separate.** `GitHubReader` only sends GET requests to paths under the target
  repo. The writer class arrives with the action executor, which is its only importer. The one POST in
  Shipyard today mints the installation token, and it lives in `auth.py`. Agents hold read-only
  tools only.
- **Retries.** A rate limit (`retry-after`, or `x-ratelimit-remaining: 0`) is retried with a capped
  wait. A 5xx response is retried twice. A plain 403 is a permission error and fails immediately.
- **Logs.** Job logs redirect to a pre-signed blob URL. Shipyard follows that redirect without its
  `Authorization` header, so the token is never sent to another host.
- **Secrets.** The private key, installation tokens and provider API keys are registered with a logging
  filter. That filter also masks secret-looking patterns in every log line. `httpx` and LiteLLM request
  logging is turned off.
- **Model names** live only in `config/models.yaml`, one per role (currently `anthropic/claude-haiku-5-5`;
  the Assignment 4 judge is a different model). `model_params` there holds each model's provider
  options: Haiku gets thinking turned off and no `temperature`; the Groq option
  `groq/openai/gpt-oss-120b` gets `temperature: 0` and low reasoning effort. To switch a role without
  editing the file, set `SHIPYARD_MODEL_<ROLE>`, e.g.
  `SHIPYARD_MODEL_CI_TRIAGE=groq/openai/gpt-oss-120b shipyard run --pr 4 --dry-run`. Check that each
  model ID is current for your provider and supports tool calling.
