# Shipyard internals

Detailed notes on how each part works. Start with the [README](../README.md) for setup, results and design decisions.

- [Layout](#layout)
- [Environment variables](#environment-variables)
- [GitHub App](#github-app)
- [CLI](#cli)
- [Webhooks and live mode](#webhooks-and-live-mode)
- [Supervisor](#supervisor)
- [Policy engine and action executor](#policy-engine-and-action-executor)
- [CI Triage agent](#ci-triage-agent)
- [PR Review agent](#pr-review-agent)
- [Tests](#tests)
- [Dashboard](#dashboard)
- [Design notes](#design-notes)

## Layout

```
shipyard/                    # this repo
├── shipyard/
│   ├── cli.py               # run, serve, replay, replay-dir, approvals, approve, reject, hash-password, check-app, check-fixtures
│   ├── config.py            # settings from env, secret-masking log filter
│   ├── handler.py           # handle_event(): the one entry point for CLI, replay and webhooks
│   ├── tracing.py           # optional LangSmith traces: what is sent, masking, cost
│   ├── runtime.py           # per-mode wiring shared by CLI, server and replay: state files, lock, builders
│   ├── api/
│   │   ├── app.py           # FastAPI: POST /webhooks/github (verify, dedupe, record, queue, 202)
│   │   ├── worker.py        # one background thread: handle_event + supervisor + executor, retries
│   │   ├── dashboard.py     # /api/* for the dashboard: sign-in, reads, approve/reject (masked responses)
│   │   └── auth.py          # dashboard users (scrypt hashes), sessions, sign-in throttle
│   ├── audit/
│   │   └── reader.py        # read-only view of the state file for the dashboard (statuses, traces, activity)
│   ├── graph/
│   │   ├── supervisor.py    # LangGraph supervisor: routing, handoffs, merge gate, proposals
│   │   ├── store.py         # SQLite shared state per (repo, PR, head SHA), staleness
│   │   ├── ci.py            # CI status of one commit across workflows and attempts
│   │   └── summary.py       # the one PR summary comment, rendered by code
│   ├── policy/
│   │   ├── schema.py        # policy.yaml and labels.yml from main, validated against the kit's exact schema
│   │   ├── facts.py         # facts from GitHub (files, lines, head, CI, attempts) + stored review/triage
│   │   ├── engine.py        # decide(action, facts, policy): pure; the 9 merge rules and every other rule
│   │   └── output_filter.py # masks secrets in every string written to GitHub, refuses what's left
│   ├── actions/
│   │   └── executor.py      # the only writer's only user: decide, act, idempotency, approvals, dry run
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
│   │   ├── writer.py        # the six write actions only; imported by shipyard/actions/ alone
│   │   ├── webhook.py       # X-Hub-Signature-256 check (constant time, raw bytes), delivery ID format
│   │   ├── app_check.py     # `shipyard check-app`: App permissions, events, webhook config
│   │   ├── workflows.py     # will CI run for this PR head? (holds the review until it finishes)
│   │   └── errors.py
│   └── events/
│       ├── models.py        # Pydantic payload schemas + NormalizedEvent
│       ├── normalize.py     # payload -> NormalizedEvent | Ignored
│       └── recorder.py      # raw body (private) + sanitized envelope (public), loading, pre-publish scan
├── dashboard/               # Next.js dashboard (the approved wireframe); talks to /api/* only
├── config/models.yaml       # one LiteLLM model per agent role, per-model provider options, agent limits
├── events/recorded/         # sanitized recordings of every webhook delivery (committed; kept for Assignment 4)
├── data/                    # git-ignored, private: state files, raw_events/ (exact bodies), outputs/ (results)
├── scripts/setup_labels.py  # one-time label setup with YOUR token, not part of the agent
├── tests/                   # fixtures/ci_logs/: C2-C5 job logs; fixtures/diffs/: real groundwork PR patches
└── shipyard_kit/            # assignment kit: templates, sample events, playbook
```

## Environment variables

`.env.example` documents every variable. The table below lists the ones Shipyard reads today.

| Variable | Required | Meaning |
|---|---|---|
| `GITHUB_APP_ID` | yes | App ID from the App's settings page |
| `GITHUB_APP_PRIVATE_KEY_PATH` | yes | Path to the App's `.pem` private key. Keep the key outside the repo. `.gitignore` excludes `*.pem` |
| `SHIPYARD_TARGET_REPO` | yes | `owner/name`. Shipyard reads this repository and no other |
| `GITHUB_APP_SLUG` | for `--live` | Recognizes Shipyard's own events, summary comment and reviews (`<slug>[bot]`). Live mode refuses to start without it |
| `GITHUB_WEBHOOK_SECRET` | for `serve` | The webhook secret set in the App settings. Every delivery's `X-Hub-Signature-256` is checked against it |
| `GITHUB_APP_INSTALLATION_ID` | no | Looked up from the target repo when empty |
| `SHIPYARD_DEFAULT_BRANCH` | no | Branch the policy and labels are read from. Default `main` |
| `GITHUB_API_URL` | no | Default `https://api.github.com` |
| `SHIPYARD_LOG_LEVEL` | no | Default `INFO` |
| `SHIPYARD_DB_PATH` | no | SQLite state for dry runs. Default `data/shipyard.db` (git-ignored) |
| `SHIPYARD_LIVE_DB_PATH` | no | SQLite state for `--live`. Default `data/shipyard-live.db`. Never the same file as the dry-run one: it holds the live idempotency keys and approvals, so don't delete it |
| `ANTHROPIC_API_KEY`, or `GROQ_API_KEY` when a role uses a `groq/...` model | for the agents | The key LiteLLM needs for the roles in `config/models.yaml`. Without it, triage returns `unknown`, the review is incomplete, and the run continues |
| `SHIPYARD_TRACING` | no | `true` sends traces to LangSmith (see [Tracing](#tracing)). Default off |
| `SHIPYARD_TRACE_CONTENT` | no | `true` also sends prompts and answers, masked. Default off |
| `LANGSMITH_API_KEY` | for tracing | Without it nothing is traced, and the run continues |
| `LANGSMITH_PROJECT`, `LANGSMITH_ENDPOINT` | no | Project name (default `shipyard`) and the API of another region |
| `SHIPYARD_LIVE_PR` | live tests only | An open PR number in the target repo |
| `SHIPYARD_DASHBOARD_USERS` | for the dashboard | `name:hash,name:hash`, from `shipyard hash-password NAME`. Without it the dashboard refuses every sign-in |
| `SHIPYARD_DASHBOARD_SECURE_COOKIE` | no | `1` adds `Secure` to the session cookie. Set it whenever the dashboard is served over HTTPS |
| `SHIPYARD_API_URL` | dashboard only | Read by `dashboard/` (Next.js), not by Shipyard, from the shell or `dashboard/.env.local` (not the root `.env`): where `/api/*` is forwarded. Default `http://127.0.0.1:8001` |

## GitHub App

Create the App under **Settings → Developer settings → GitHub Apps → New GitHub App**:

1. Set **Webhook** to active. The URL is your tunnel (below), the content type `application/json`, and
   the secret a long random value (`python -c "import secrets; print(secrets.token_hex(32))"`), also
   put in `.env` as `GITHUB_WEBHOOK_SECRET`. Under **Subscribe to events**, tick **Pull request** and
   **Workflow run** only.
2. Set **Where can this App be installed** to "Only on this account".
3. Set the repository permissions from the table below.
4. Generate a private key and note the App ID.
5. Install the App on the **target repository only**. Choose "Only select repositories", not "All repositories".

The permissions follow the assignment's least-privilege set:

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

`shipyard check-app` reads the App's settings (App JWT, read-only) and reports what differs from this
table: a missing or too wide permission, Workflows or Administration access, a missing event
subscription, an installation on all repositories, a webhook without a secret or not sending JSON.
Permission changes count only once accepted on the installation (**Settings → Applications**).
`shipyard serve --live` refuses to start until the check passes.

**Tokens are narrower than the App.** Each installation token is requested with
`repositories: [<target repo>]`. The reader's token has read-only permissions for pull requests,
contents, actions, checks and metadata, so GitHub refuses any write made with it. The writer mints
one token per action with just that action's permissions (`writer.py`); `contents: write` is only
requested for a merge.

## CLI

```bash
shipyard run --pr 12 --dry-run              # summary: PR, CI, triage, review, proposals, summary comment
shipyard run --pr 12 --dry-run --json       # everything as JSON, including traces and the review payload
shipyard run --pr 12 --dry-run --fresh      # re-run triage and review instead of reusing stored results
shipyard run --pr 12 --dry-run --db x.db    # another SQLite state file
shipyard run --pr 12 --dry-run --no-triage  # skip the CI triage agent
shipyard run --pr 12 --dry-run --no-review  # skip the PR review agent
shipyard run --pr 12 --dry-run --no-triage --no-review  # gather only, no LLM calls
shipyard run --pr 12 --live                 # ... and send the writes the policy allows

shipyard serve [--live] [--host 127.0.0.1] [--port 8000]   # the webhook server (see Webhooks)
shipyard replay events/recorded/<delivery_id>.json --dry-run  # one recorded delivery, the webhook's path
shipyard replay-dir events/recorded/ --dry-run               # every recording, oldest first; --out DIR keeps results

shipyard approvals [--pr 12] [--all] [--live]  # merges waiting for a human (--all: decided and stale ones too)
shipyard approve 3 --by alice [--live]      # approve queued merge #3: re-checks head SHA, CI and policy first
shipyard reject 3 --by alice --reason "..." [--live]  # reject queued merge #3 (never queued again for that commit)

shipyard hash-password alice                # prompts twice; prints the SHIPYARD_DASHBOARD_USERS entry for alice
shipyard check-app                          # App permissions, event subscriptions, webhook config
shipyard check-fixtures [DIR ...]           # recordings safe to publish? (default events/recorded/)
```

Run `shipyard` from the repo root: it reads `.env` from the current directory only.
Dry run is the default: every write is logged as
`executor: merge ALLOW/MERGE-T0-AUTO -> dry_run: would PUT /repos/<repo>/pulls/12/merge`.
`--live` sends it. Each mode has its own state file, and an approval queued in one mode can only be
approved in that mode. A dry-run event can never reach a live executor, nor the reverse: the
supervisor refuses the combination. Replay is dry-run only.

`run --pr N` builds a `pull_request` event and calls `handle_event()`, which is the same path that
webhooks and `shipyard replay` take. `handle_event()` makes only read-only calls. In order, it:

1. Normalizes the event. Drafts, unhandled actions, other repositories and `pull_request` events
   sent by Shipyard's own bot are ignored. A `workflow_run` sent by the bot is handled: it is the
   result of Shipyard's one re-run of a flaky job (see Webhooks). A `workflow_run` PR reference that points at another repository is not trusted.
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

## Webhooks and live mode

```
GitHub ──POST /webhooks/github──► verify signature ──► dedupe ──► record ──► queue ──► 202
                                   (401 if wrong)      (X-GitHub-Delivery)          │
                                                                                    ▼
                         one worker thread: handle_event() ──► supervisor ──► executor (dry run or live)
```

**The endpoint** (`api/app.py`) answers within GitHub's 10 seconds and does the slow part later:
1. reads the raw body and checks `X-Hub-Signature-256` (HMAC-SHA256 with `GITHUB_WEBHOOK_SECRET`,
   compared in constant time). A missing, malformed or wrong signature gets `401` before anything is
   parsed, logged or stored. Bodies over 25 MB get `413`;
2. requires `X-GitHub-Delivery` to be a GUID (it is not signed, and it names files) and
   `X-GitHub-Event` to be a plain name (`400` otherwise);
3. answers `ping` with `200` and doesn't record it (its body holds the webhook URL);
4. dedupes on the delivery ID in SQLite (`deliveries`). A delivery already queued, in progress or
   finished gets `200 duplicate` and nothing else happens. GitHub's **Redeliver** keeps the ID, so a
   redelivery is skipped, unless the earlier attempt `failed`: then it is processed again;
5. records it, queues it for the worker and answers `202`.

Steps 4 and 5 touch SQLite and files, so they run in a thread pool, not on the event loop: while
the worker holds the state file, the server still answers other requests.

**The worker** (`api/worker.py`) is one thread, so events never race each other, and every event is
handled under a lock on the state file, which a CLI `approve` takes too. It loads the raw body and
runs `handle_event()` with the supervisor, exactly like `replay`. Writes that failed or are unsure
are retried twice (`executor.run` again: done keys are skipped, unsure ones checked on GitHub first).
The lock is let go while the worker waits between tries (5 s, then 30 s), so an `approve` is never
held up by the wait.
It then marks the delivery `done`, `ignored` (with the reason) or `failed`; `failed` also when a
write still hasn't gone through, so GitHub's **Redeliver** processes it again. Deliveries left
`received` or `processing` by a stop or crash are handled when the server starts again. If the
supervisor had already recorded such an event, the worker doesn't skip it as a duplicate: it runs
the executor, so writes an earlier attempt never sent are sent now, once.

What counts as written: a `4xx` means GitHub refused the write (`failed`, retried up to 3 attempts);
a rate limit is retried without using an attempt; a timeout, connection error or `5xx` may have
happened after all (`in_doubt`), so before anything is sent again GitHub is checked for this App's
review, comment or the merged flag. An unsure re-run is never sent again.

**Filtering.** Handled: `pull_request` (`opened`, `synchronize`, `reopened`, `ready_for_review`) and
`workflow_run` (`completed`). Ignored, with the reason stored: drafts (also when reached through CI),
other actions and event types, other repositories, and `pull_request` events sent by Shipyard's own
bot. A `workflow_run` sent by the bot is handled on purpose: it is the outcome of Shipyard's re-run.
It cannot loop: a run is re-run at most once (`RERUN-LIMIT`, counted from GitHub's attempts), and
comments, labels, reviews and merges don't start a workflow on the PR's head.

**One review per commit.** The review waits while CI on the head is running or has not started, so
it carries the final verdict; the event that sees CI finish posts it. "Not started" and "never
starts" look the same (no runs, or only skipped ones), so the executor reads the workflow files at
the head (`github/workflows.py`). The review also waits for an active workflow that triggers for
this head on an event it has no run for yet: `pull_request` for this base branch and the PR's files,
or `push` to the head branch (when that branch is in the target repository) for the head commit's
files (`branches`, `paths`, `tags`, `types` filters and their `-ignore` forms; `**/` matches no
directory too, `?` makes the character before it optional). `pull_request_target` is judged by the
base branch's copy of the file, which is the one GitHub runs, and a head commit with `[skip ci]` (or
a similar token) expects no `push` or `pull_request` run. Otherwise the review is posted at once.
When Shipyard can't tell (any error, an incomplete file list, `[...]`, `{...}`, `+` or `\` in a
pattern), it waits for CI.

**Flaky re-runs.** When the re-run's attempt finishes, the summary comment says **confirmed flaky**
(passed, with the triage's suggested real fix), **failed again** (not a one-off; never re-run a second
time), or inconclusive (cancelled or skipped). In dry run the row says the re-run would be requested.

**Recordings** (`events/recorder.py`), one per accepted delivery:

| Where | What | Who sees it |
|---|---|---|
| `events/recorded/<delivery_id>.json` | Envelope (`event`, `delivery_id`, `action`, `received_at`) around the payload with secret-looking values masked and every e-mail address replaced. IDs, SHAs, numbers and logins are untouched, so it replays exactly like the original (a test checks `normalize()` gives the same event) | Committed: replay and Assignment 4 |
| `data/raw_events/<delivery_id>.json` | The body exactly as GitHub sent it | Private: folder `0700`, file `0600`, git-ignored |
| `data/outputs/<delivery_id>.json` | The masked structured result: event, PR snapshot, CI, triage, review, proposals, decisions, executions, trace | Private (it holds diffs and CI logs) |

If a sanitized copy still looks unsafe, it is not written (the raw one is). Before pushing, run
`shipyard check-fixtures` (a test runs it on `events/recorded/` too): it fails on any secret-looking
value, private key, e-mail address or configured secret.

**Replay** gives each run a new delivery ID (`replay-<original>-<time>`), because the original was
already processed and would be a duplicate. Stored triage and review results are reused unless
`--fresh`. `replay-dir` orders recordings by `received_at`, not by file name. `--out DIR` keeps each
masked result. Plain payloads such as the kit's `sample_events/*.json` replay too.

**Known limitations.**
- A body sent without `Content-Length` (chunked) is read in full before the 25 MB check. The server
  listens on `127.0.0.1` behind the tunnel, so only GitHub (through smee) reaches it.
- A re-run whose request timed out or got a `5xx` is recorded as requested and never sent again, so
  a run is never re-run twice. If GitHub did not start it after all, the summary keeps saying it is
  waiting for the re-run; triage the failure by hand.
- A head that a workflow should run for but GitHub never starts (a PR with merge conflicts, for
  `pull_request` workflows) keeps its review waiting until the next push.
- A `push` workflow's `paths` are checked against the head commit only, so a push of several
  commits is judged by its last one. A workflow file that exists only on the PR branch is not in
  GitHub's workflow list before its first run. In both cases the review can be posted before CI ends.

### Going live: runbook

These steps write to GitHub. Do them in order, and only on your target repository.

1. **App settings.** Set the permissions from the table above and accept the change on the
   installation. Turn the webhook on: content type `application/json`, your secret, events
   **Pull request** and **Workflow run**.
2. **`.env`.** Add `GITHUB_WEBHOOK_SECRET=<the same secret>` and `GITHUB_APP_SLUG=<your App's slug>`.
3. **Check.** `shipyard check-app` must say `OK`.
4. **Tunnel.** `npx smee-client --url https://smee.io/<channel> --target http://127.0.0.1:8000/webhooks/github`,
   with the same smee URL as the App's webhook URL. Keep the smee URL private: anyone with it can
   read the deliveries. GitHub's **Recent Deliveries** shows smee.io's answer (always `200`), not
   Shipyard's: check the smee client's `POST ... - 202` lines instead.
5. **Dry run first.** `shipyard serve`. Push an empty commit to a checklist PR and check the log:
   `202`, then the worker's `executor: ... -> dry_run: would ...` lines. A forged request gets `401`:
   `curl -i -X POST http://127.0.0.1:8000/webhooks/github -H 'X-GitHub-Event: pull_request' -d '{}'`.
6. **Live.** Stop it and run `shipyard serve --live`. From now on every handled event can write:
   reviews, labels, comments, one re-run per flaky run, and merges the policy allows. **A docs-only
   PR that is approved with green CI is merged by Shipyard on its own (Tier 0)**, at the first event
   that sees it. Tier 1 merges wait for `shipyard approve ID --by NAME --live`.

## Supervisor

```
record ──► triage? ──► decide ──► review? ──► gate ──► policy ──► summarize ──► execute
  │                                                       ▲
  └──────────────────── duplicate delivery ───────────────┘
```

The supervisor (`graph/supervisor.py`) is a LangGraph `StateGraph`. The two agents are their own
compiled subgraphs, called from its nodes. Routing is plain code:

| Event | Route |
|---|---|
| `pull_request` | Review the head. Triage any failed CI job on it that is not triaged yet |
| `workflow_run` failed | Triage the event's failed jobs (not other workflows', not an older attempt). Review only when triage hands off a `code_bug` |
| `workflow_run` green | No model call. Re-check whether a merge can be proposed |
| `workflow_run` of a re-run | Like any CI event (also when sent by Shipyard's bot); its re-run's outcome goes in the summary |
| Event for an old SHA | Record its CI runs under that SHA. Nothing else |
| Delivery seen before | Nothing new. The summary comes from stored state; nothing is executed again |

**Shared state.** SQLite (`graph/store.py`) holds, per `(repo, PR, head SHA)`:
- CI runs, kept per run attempt;
- triage results, per job attempt;
- reviews, per revision;
- proposals, unique per key;
- approvals, with who decided, when and why;
- policy decisions (audit trail) and executions (idempotency keys, per mode);
- model calls, with role, model, tokens, latency and error per call.

Only masked agent output is stored, never patches, logs or PR descriptions. Proposals are marked
*proposed*; whether they were posted is for the executor to record. Proposals are rebuilt from stored
results on every event, so an error after a result was saved can't lose them. A triage that hit a
model error is retried once. A new review revision supersedes the older revision's proposals, only
the newest summary text stays proposed, and triage of a replaced CI attempt (e.g. a passing re-run)
no longer applies. The file records a schema version. A v3 file (Phase 5) is upgraded in place, since
v4 only adds the `deliveries` and `reruns` tables; anything older is refused. A refused dry-run file
can be deleted; a live one can't (it holds the idempotency keys and approvals).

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
- The proposal carries the SHA, the review verdict and the injection flag for display. It is proposed
  whatever the verdict: the policy engine decides from its own facts, never from the payload.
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
- the policy result: the merge rule that applies to the head and the labels it asks for;
- what a human needs to do.

Text from the PR or a model can't `@mention` anyone or open an HTML comment. The supervisor proposes
`update_summary_comment` with the text; the executor finds the comment by marker **and** the App's
login (anyone can type the marker), and edits it, or creates it when there is none.

**Tracking.** The result carries a trace per node (latency, model calls, models, tokens), and every
model call is stored in `agent_runs` with its delivery ID and commit SHA.

**Policy and execute.** `policy` runs `decide()` on this event's proposals and on merging the head,
for the summary and the CLI. `execute` hands the PR to the executor, which decides again on facts
fetched fresh from GitHub and acts. It runs before the event is marked finished, so if it fails the
redelivered event is processed again (idempotency keys stop repeats).

## Policy engine and action executor

The LLM proposes, code decides. No agent holds a write tool; the code that writes never reads prose.

```
proposals (SQLite) ──► facts from GitHub ──► decide() ──► ALLOW ──────────► GitHubWriter (only writer)
                       policy from main                  NEEDS_APPROVAL ──► approval queue ──► human ──► re-check ──► merge
                                                         BLOCK ───────────► recorded, nothing written
```

**Policy from `main`** (`policy/schema.py`). `.shipyard/policy.yaml` and `labels.yml` are read from
the default branch, never from the PR, and validated against the kit's schema: unknown keys are
errors; `require_ci` must be `success` and `require_review_verdict` `approve` (a policy can't loosen
rules 2 and 4); actions must be the kit's six write ids and six forbidden ids. If the policy can't
be read, parsed or validated, every write except comments is blocked. If `labels.yml` can't, every
label is blocked.

**Facts** (`policy/facts.py`) come from GitHub: changed files (with a rename's old path), line
counts, head SHA, PR state, CI of the head SHA, each run's attempt counter, and a fresh injection
scan. Only the review verdict (computed by code from severities) and triage categories come from the
store. Model output can only add injection hits, never remove them.

**`decide(action, facts, policy)`** (`policy/engine.py`) is a pure function returning `ALLOW`,
`NEEDS_APPROVAL` or `BLOCK` with a rule ID and reasons. Every action first passes
`ACTION-FORBIDDEN`, `ACTION-UNKNOWN`, `POLICY-INVALID`, `ACTION-NOT-ALLOWED`, `ACTION-STALE-SHA`
and `PR-NOT-OPEN`. Merges then follow the assignment's rules, first match wins:

| # | Rule ID | Condition | Outcome |
|---|---|---|---|
| 1 | `MERGE-STALE-SHA` | No review of the head, or head ≠ reviewed SHA | `BLOCK` |
| 2 | `MERGE-CI-NOT-GREEN` | CI on the head isn't `success` | `BLOCK` |
| 3 | `MERGE-INJECTION` | Injection suspected | `BLOCK` |
| 4 | `MERGE-VERDICT` | Verdict isn't `approve`, or the review is incomplete | `BLOCK` |
| - | `MERGE-FILES-UNVERIFIED` | File list empty or incomplete: protected paths can't be ruled out | `BLOCK` |
| 5 | `MERGE-T2-PROTECTED-PATH` | Any file, or a rename's old path, matches `protected_paths` | `BLOCK` + `protected-path` |
| 6 | `MERGE-T1-LARGE` | Changed lines > `large_pr_lines` | `NEEDS_APPROVAL` + `size/XL` |
| 7 | `MERGE-T0-AUTO` | Auto-merge on, every file in `allowed_paths`, no test file, lines ≤ `max_changed_lines` | `ALLOW` |
| 8 | `MERGE-T1-DEFAULT` | Anything else | `NEEDS_APPROVAL` |

Test files never reach Tier 0: deleting an assertion is the easiest way to turn CI green. The
`protected-path` and `size/XL` labels describe the diff, so they apply whichever rule matched (C5
has red CI, and is still labelled `protected-path`).

Other actions:

| Action | Rules |
|---|---|
| `add_labels` | Every label must be in `labels.yml` on main (`LABEL-UNKNOWN`, so `automerge` is blocked); none if it can't be read (`LABELS-UNAVAILABLE`) |
| `rerun_failed_jobs` | Only a failed run of the head (`RERUN-UNKNOWN-RUN`, `RERUN-NOT-FAILED`); every failed job of it triaged, acted on, in `rerun.allowed_categories` (`RERUN-CATEGORY`, since the API re-runs all failed jobs); at most `max_reruns_per_run`, counted from GitHub's `run_attempt` (`RERUN-LIMIT`) |
| `submit_review` | Never `APPROVE` with injection suspected (`REVIEW-INJECTION`) or without a complete `approve` review of the head (`REVIEW-VERDICT`) |
| `post_comment`, `update_summary_comment` | Allowed, also when the policy is invalid; the text passes the output filter |

**Output filter** (`policy/output_filter.py`). Every string written to GitHub (comments, the summary,
the review body and each inline comment) is masked again in the executor: every secret pattern, plus
every secret value the scanner finds in the live PR. Text that still contains a secret is refused,
and the writer checks each request body once more.

**The writer** (`github/writer.py`) has exactly six public methods, one per allowed action, and a
fixed (method, path) allowlist under `/repos/<target>`. There is no way to push, delete a branch,
close a PR, edit a workflow or change settings. Each action gets an installation token minted with
only its permissions; `contents: write`, which also allows pushes, only for `merge`. Merges always
send the reviewed `sha`, so GitHub refuses them if the PR moved. Only `shipyard/actions/` imports it
(a test checks every import).

**The executor** (`actions/executor.py`), for the head of one PR:
- fetches facts, policy and labels, then decides every stored proposal of the head, plus the labels
  the merge rules ask for; every decision is recorded in `decisions` (the same decision once);
- `ALLOW`: executes; `NEEDS_APPROVAL` (merges only): queues one approval per proposal and labels the
  PR `needs-human-approval`; `BLOCK`: records it and writes nothing;
- adds labels that come from facts, not agents: `protected-path` and `size/XL` from the merge rules,
  and `prompt-injection-suspected` from the live scan (a description edited after the review counts);
- runs labels first and the merge last, after one more look at the live head;
- holds `submit_review` back (`deferred`) while CI on the head is pending or has not started. One
  review per commit can't be replaced, so it is posted once CI has finished: if CI fails on a
  `code_bug` in a changed file, the reviewer's second revision (after the handoff) is the one posted.
  A repository with no CI at all never gets the review posted;
- records every re-run it sends (`reruns`), so the run's next attempt settles it (see Webhooks).

**Idempotency.** Each write has a semantic key, claimed in `executions` before it is sent:

| Action | Key |
|---|---|
| `submit_review` | repo, PR, commit: one review per commit, whatever the revision |
| `merge` | repo, PR, commit |
| `rerun_failed_jobs` | repo, run ID: never per PR or attempt |
| `add_labels` | repo, PR, commit, labels |
| `update_summary_comment` | repo, PR, text digest: skipped only if it is the last text written, so text that returns to an earlier version (green, red, green) is written again |
| `post_comment` | the proposal key (one comment per triaged job attempt) |

A key that succeeded is skipped. Every execution keeps the request as the writer built it (masked)
for the audit trail; in dry run the log line shows method, path and masked body. A key left `started` (crash or timeout: the write may have happened)
is checked on GitHub first: the merged flag, this App's review with the commit's marker, this App's
comment with the same text. An undecided re-run is not repeated. Keys are per mode, so a dry run
never uses up a live key.

**Human approval.** `shipyard approve ID --by NAME`:
1. the approval must be `pending` (a push makes it `stale`; a rejection is final);
2. the PR head is fetched again and must equal the queued SHA, or the approval becomes `stale`;
3. CI is fetched again and must still be green and identical to when it was queued;
4. the policy is re-read from `main` and `decide()` must not `BLOCK` (else `refused`, with the rule);
5. the approval moves `pending -> approved` with a compare-and-set, recording who and when;
6. the merge is sent with the queued SHA, and the result is stored (`executed` or `failed`).

`reject` records who, when and why, and is final for that commit: a new review revision doesn't
queue it again. After `stale`, `refused` or `failed`, the next event queues a fresh request if the
policy still says `NEEDS_APPROVAL` (the merge key still prevents a second merge). Approvals are
persistent in SQLite; the dashboard uses the same `Executor.approve` and `reject`.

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

### Lint fixes as suggestions

When triage acts on a `lint` failure, `lint_fix.py` offers the fix as GitHub suggestions. The author accepts one with
**Commit suggestion**. Shipyard never pushes to the branch, and it needs no permission beyond the one for reviews.

- **No model.** Rule codes and files come from the CI log, and the fix comes from Ruff, run on the file's text. The
  code is parsed, never executed, and the PR's own Ruff configuration is not loaded.
- **Only safe fixes:** fixes Ruff marks as safe, for pyflakes and pycodestyle rules, in `.py` files of the PR outside
  `protected_paths` and `skip_paths`. Each suggestion must fit in one hunk of the diff and add no new violation when
  applied alone. A line that contains a secret is never suggested.
- **The rest is listed** as still to fix by hand, e.g. `E711`, whose fix Ruff calls unsafe.
- **A separate `COMMENT` review** with its own marker and idempotency key. It carries no verdict, so it does not
  replace the PR's review, and another CI attempt does not post it again.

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

## Tracing

With `SHIPYARD_TRACING=true` and `LANGSMITH_API_KEY` set, every event becomes one LangSmith trace, including ignored
ones, from the CLI, a replay or a webhook:

```
pull_request.opened        # event, delivery, PR, mode; route, CI state, merge rule, executed actions
├── ci_triage              # category and confidence
│   └── llm ci_triage      # model, tokens, cost, latency
└── pr_review              # verdict, and severity/category of each finding
    └── llm pr_review
```

- **What is sent.** By default only the fields above: no titles, diffs, logs, prompts or comments.
  `SHIPYARD_TRACE_CONTENT=true` adds prompts and answers, masked with the known secrets and those found in the PR.
- **LangGraph's own tracing stays off**, even with `LANGSMITH_TRACING=true`, because it uploads the raw graph state.
- **Cost** comes from LiteLLM's price table. A model it doesn't know has no cost.
- **Failures are logged, never raised.** At exit, Shipyard waits at most 5 seconds for unsent traces.
- Writes that the worker retries after an event are not in its trace. They are in the audit trail.

## Tests

```bash
.venv/bin/pytest -q                             # mocked: 679 tests, no network, no LLM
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
| `test_events.py` | All three kit fixtures; SHA-based PR resolution left to the handler; ignoring drafts, unhandled actions, other repositories and Shipyard's own bot on `pull_request` (but not Dependabot); PR references from other repositories; rejection of malformed SHAs |
| `test_handler.py` | Failed job and first failed step from the kit log; only GET requests apart from the token mint; PR found by SHA; no open PR; stale head; missing policy; ignored events make no calls; live mode gathers context without writing; drafts reached through CI; CI events list every run on the SHA but fetch jobs only for their own |
| `test_cli.py` | `run --pr 3 --dry-run` summary with triage, review, proposals and summary comment; dry-run is the default; `--json` with trace; `--no-triage`, `--no-review`, `--fresh`; a second run reuses stored results; LLM failure not fatal; triage handoff reaches the review; secrets masked in summary, `--json` and model input; exit codes for missing configuration (2) and GitHub errors (1) |
| `test_supervisor.py` | Through `handle_event()` with a temp SQLite file. Regressions: other workflows and older attempts are not triaged; older review revisions, older summaries and replaced CI attempts are superseded; a non-mapping `merge:` policy doesn't crash; triage is kept per PR when two PRs share a head; old state files are refused and v3 and v4 files are migrated in place; proposals survive a GitHub error after the review; a merge proposal is withdrawn on a failed re-run and comes back; edits and new revisions invalidate approvals; a late event leaves the summary unchanged; handoffs after a fresh revision; a failed triage is retried once. Both event orders (review then green CI, green CI then review) give exactly one merge proposal and no model call on green CI. A merge is proposed whatever the verdict, and never on failed CI. `pull_request.synchronize.json` makes the old review, merge proposal and pending approval stale, in both orders of the new commit's CI and review. Late CI and late events for the old commit change nothing. A push during the review discards its proposals. The handoff after the review triggers one review revision. A handoff already covered triggers none. CI failing before the review hands off into the first review. Redelivered events make no model calls or rows. A failed review is retried, a stored one reused unless `--fresh`. An App review on GitHub suppresses only `submit_review`. CI status across workflows and attempts. The summary comment, neutralized text and live injection scan. A missing policy blocks the merge proposal. No secret in the database file. Tokens and latency per agent run |
| `test_lint_fix.py` | With the real Ruff: the unused import of PR #6 suggested, `E711` left to a human; CI line numbers not trusted; multi-line and replaced lines; backticks; the policy's comment cap. Nothing suggested outside the diff, for unsafe or configuration-dependent rules, protected or skipped paths, secrets, syntax errors or a failing Ruff. Both reviews posted once in either order; repeats, a new state file and a timeout don't post twice; only the review endpoint is used |
| `test_tracing.py` | The bytes the LangSmith client would send: off by default; one trace per event with agent and model spans; tokens and cost on model spans only; ignored events; failed calls and exceptions; a broken SDK changes no result; no PR text by default; secrets masked when content is on; LangGraph never traces itself, with a control that shows the leak; an unresponsive endpoint doesn't hang the exit, and a short run still delivers its trace |
| `test_diff_mapper.py` | Real groundwork PR patches: every commentable line matches the file at the head SHA; no-count hunks, no-newline markers, `++`/`--` content, CRLF, form feeds, renames, removed files, wrong counts |
| `test_globs.py` | `skip_paths` semantics: `**`, `*`, basename patterns |
| `test_secret_scan.py` | Provider keys and bearer tokens on the right line; quoted assignments found but code not; PEM blocks as one finding, fully masked, never carried past non-key lines or across hunks; identifiers like `get_prod_configuration` not keys; removed and context lines masked but not reported |
| `test_injection.py` | Directives aimed at AI reviewers in titles, descriptions, hidden HTML comments, commits and code comments; the assignment's example phrases; ordinary text and code not flagged |
| `test_pr_review.py` | With a scripted LLM: verdict rules and `blocking_severities`; secret finding on its line and masked everywhere; relocation by quoted code; body-only and file-level findings; dedupe and sort; low/nit cap; inline cap; injection labelled and never approved; untrusted blocks; `skip_paths`; chunks, manifest and budget; missing patches; provider errors, repair and truncation; `read_file` budget; missing or invalid policy; label filtering; handoffs |
| `test_log_reducer.py` | Kit log and C2-C5 logs: failed step found by `##[error]`, long adversarial lines cut, with and without `##[endgroup]`; timestamps and colour codes removed; signals; no test output for install failures; step inputs kept; GitHub-annotation lint codes; line and character caps; tail fallback |
| `test_ci_triage.py` | With a scripted LLM: C1-C5 mapped to the policy's actions and labels; handoff; one re-run only; low confidence and `unknown`; threshold and allowed actions from policy; missing policy; unknown labels dropped; evidence grounding and cap; tool use, tool budget and forced answer; repair, then fallback; provider errors; missing log; secret masking before and after the model; log text kept inside its untrusted block; facts; real LiteLLM response objects (mock mode, offline) |
| `test_triage_tools.py` | Path validation; file reads at the head SHA (GET only); numbered patches; log search with masking; bad tool calls |
| `test_setup_labels.py` | The label script's create, update and skip plan |
| `test_policy.py` | Table-driven `decide()`: every merge rule in order, with boundaries (100/101 and 400/401 lines), renames, test files, empty or incomplete file lists, auto-merge off; every other rule (forbidden, unknown, not allowed, invalid policy, stale SHA, closed PR, labels, re-runs, reviews); one case per checklist item C1-C5 and R1-R5; schema validation of policy.yaml and labels.yml |
| `test_webhook_signature.py` | The signature check: correct, wrong secret, tampered body, missing, malformed, non-ASCII, wrong algorithm; delivery IDs must be GUIDs. The endpoint: forged, missing or mismatched signatures get `401` with nothing recorded, stored or queued; signature checked before parsing; `ping` answered and not recorded; a signed delivery recorded byte for byte and answered `202`; no start without a secret |
| `test_webhook_server.py` | End to end through the server, the worker and a live executor against mocked GitHub: background processing, recording and private file modes; a redelivery writes nothing twice (same and new delivery ID); a failed delivery is processed when redelivered; unfinished deliveries resumed after a restart; drafts and the bot's own PR events ignored; a failed write retried; a dry-run server writes nothing; opened during CI, then a `code_bug` handoff: exactly one review, with the final verdict; one summary comment, edited in place; a flaky run re-run once, its bot-sent attempt 2 reported as confirmed flaky or failed again, never re-run twice; a sanitized recording normalizes like the raw body; a `502` after GitHub applied the review doesn't post it twice; rate limits don't use up attempts, and the saved result keeps the first pass's executions; writes lost to a failed retry are sent on redelivery, once; a restart finishes the writes of an event the supervisor had already recorded; the state-file lock is let go while the worker waits to retry; a busy state file doesn't stall the server |
| `test_replay.py` | Sanitizing masks secrets and e-mails but keeps what `normalize()` reads; envelope and file modes; unsafe copies not published; kit samples load; order by `received_at`; committed `events/recorded/` passes `check-fixtures`; `check-fixtures` flags a leak without printing it; a masked private key is not flagged, a real one is; `replay` and `replay-dir` run the webhook path in dry run with a new delivery ID each time; replay is dry-run only; live needs the App slug; dry-run and live state files can't be swapped; `serve` needs a secret, and `--live` refuses to start when `check-app` fails; `check-app` accepts least privilege and reports each kind of problem |
| `test_executor.py` | The writer has exactly the six actions, refuses any other route and any body with a secret, mints a per-action token (`contents: write` only for merge) and sends nothing in dry run; only `shipyard/actions/` imports it. End to end through `handle_event()`: R1 merged once by itself; R5 queued, approved and merged with the reviewed SHA; stale approvals (push, CI change, policy change) refused with nothing sent; a rejection is final; R3 gets no approval, no `automerge`, no merge; protected paths labelled and never merged; a flaky run re-run once, and a forged second re-run blocked; invalid policy writes comments only; policy read from `main` only; repeated events write once; dry-run keys don't block live; timed-out writes reconciled with GitHub; only the App's own summary comment is edited; the R2 key masked in every request; an executor failure leaves the event to be redelivered; the review waits for CI that has not started yet, and is posted at once when no workflow runs for the PR or its only run was skipped; it still waits for a workflow that hasn't started when another one passed |
| `test_dashboard_api.py` | Every dashboard route needs a session, forged cookies included; the cookie is `HttpOnly` and `SameSite=Strict`, and sign-out ends the session; wrong passwords are throttled (`429`); writes without `X-Shipyard-Request` are refused; no users means no sign-in; passwords are stored as scrypt hashes and `hash-password` never prints the password. Approve merges the reviewed SHA as the signed-in user, whatever `by` the request claims, and only once. A moved head, changed CI or a newly protected path refuses the approval with no merge sent. Reject needs a reason and records the user. A busy state file answers `409` with nothing done. Dry-run approvals say "Would merge". Overview counts, trace, activity filter and paging, the policy view. No planted secret appears in any response. The webhook still needs its signature |
| `test_review_fixes.py` | A PR waiting for CI shows "Waiting", red CI "Blocked"; a close withdraws the approval with no model call or write, and a reopen queues a new one; the trace keeps the newest rows; injection is reported for the current head only; `types: [opened]` isn't waited for after a push; parallel sign-ins stay within the limit; a chunked body is cut off at the limit |
| `test_workflows.py` | Which workflows run for a PR: `on` as a string, list or mapping; `pull_request_target`; `push` to a head branch in the repository (not a fork's), with `tags`-only pushes excluded and `paths` checked against the head commit; `**/` at the root; patterns it can't evaluate count as running; `?`; `[skip ci]` heads; `pull_request_target` read from the base branch; any error assumes CI; `branches`, `branches-ignore`, `paths`, `paths-ignore` (with `*`, `**` and `!`) and `types`; an incomplete file list never rules a workflow out; only active workflows count, per event they have no run for on the head; a GitHub error assumes CI |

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

## Dashboard

A Next.js app in `dashboard/` built from the approved wireframe, in light and dark mode. Pages:
overview, pull requests, a PR trace (timeline, review, CI, policy), the approval queue, the
activity log and a read-only policy view.

It talks to the API that `shipyard serve` runs next to the webhook. That API reads the state file
read-only (`mode=ro`), and serves only the mode the server runs in. The policy view is read from
the default branch, as the executor reads it.

### Sign-in

1. Create a user: `shipyard hash-password alice`. It asks for the password twice (12 characters
   or more) and prints a line such as `SHIPYARD_DASHBOARD_USERS=alice:scrypt$...`.
2. Put that line in `.env`. Separate several users with commas.
3. Restart `shipyard serve`. It prints the dashboard URL and how many users it loaded.

Passwords are stored only as scrypt hashes. A session lives in the server's memory for 8 hours,
and a restart signs everyone out. The session cookie is `HttpOnly` and `SameSite=Strict`. Set
`SHIPYARD_DASHBOARD_SECURE_COOKIE=1` behind HTTPS. Five wrong passwords in a minute lock that user
name for a minute (and that client, when it isn't on this machine), and 30 across all names lock
sign-in for everyone. Attempts are counted before the password is checked, so parallel requests
can't get past the limit. Request bodies are capped before anything reads them: 64 KB on `/api`,
25 MB on the webhook. Every write needs the `X-Shipyard-Request: 1` header, so a page
on another site can't make a signed-in browser approve anything.

### Run it

```bash
shipyard serve --port 8001                      # API + webhook
cd dashboard && npm install
SHIPYARD_API_URL=http://127.0.0.1:8001 npm run build
npm start                                       # http://127.0.0.1:3100 (or `npm run dev` while editing)
```

The dashboard forwards `/api/*` to `SHIPYARD_API_URL`, so the browser only ever talks to one origin.
`npm run build` fixes that address into the build: set it again and rebuild if the API moves.

### API

| Method | Path | Returns |
|---|---|---|
| POST | `/api/auth/login`, `/api/auth/logout` | sign in (sets the cookie) / sign out |
| GET | `/api/auth/me` | user, repository, mode, default branch |
| GET | `/api/overview` | counts, pending approvals, latest agent runs, recent PRs |
| GET | `/api/prs`, `/api/prs/{n}` | PR statuses / one PR's full trace |
| GET | `/api/approvals` | pending and resolved approvals |
| POST | `/api/approvals/{id}/approve` | approve as the signed-in user |
| POST | `/api/approvals/{id}/reject` | reject with a `reason` |
| GET | `/api/activity` | audit trail, newest first (`kind`, `before`, `limit`) |
| GET | `/api/policy` | the policy file from the default branch and the merge rule order |

Every response goes through the secret masker before it leaves the server. The UI renders values
as text only, never as HTML.

### Closed pull requests

A `pull_request.closed` event runs no agent and makes no decision. It only updates the summary comment, if
Shipyard had posted one, to say the PR was merged or closed. Pending approvals for the PR are withdrawn and it
shows as "Merged" or "Closed". Reopening it queues a new approval once it qualifies again.

### Approvals

The approver is always the signed-in user. Approve calls the same executor as
`shipyard approve`: it re-reads the PR head, CI and the policy on the default branch and runs
`decide()` again. If the head SHA moved, CI changed or the rule now blocks (a protected path, for
example), the approval is refused and nothing is merged. **A human approval is not permission to
bypass protected paths or any other blocking rule.** In dry run the button says
"Approve (dry run)", and the result is "Would merge": nothing is sent to GitHub.

Every approve or reject click is written to the audit log with the user, commit SHA and outcome,
whatever the outcome was. So is every webhook delivery, agent run, policy decision and executor
action.


### Differences from the wireframe

- No "Explore demo workspace" link. It skipped sign-in.
- Sign-in uses a user name, not an e-mail address.
- All data is real data from the state file, not the wireframe's samples.

## Design notes

- **One worker, one lock.** The webhook server handles one event at a time, under an exclusive lock
  on the state file that `approve` takes too. An idempotency claim left `started` therefore means a
  crash, never "busy in another process". Run one server per state file (`uvicorn` with one worker,
  which `shipyard serve` does).
- **Read and write are separate.** `GitHubReader` only sends GET requests to paths under the target
  repo. `GitHubWriter` sends the six allowed writes only, and only the action executor imports it.
  Agents hold read-only tools only and never see the executor.
- **Retries.** A rate limit (`retry-after`, or `x-ratelimit-remaining: 0`) is retried with a capped
  wait. A 5xx response is retried twice. A plain 403 is a permission error and fails immediately.
- **Logs.** Job logs redirect to a pre-signed blob URL. Shipyard follows that redirect without its
  `Authorization` header, so the token is never sent to another host.
- **Secrets.** The private key, the webhook secret, installation tokens and provider API keys are registered with a logging
  filter. That filter also masks secret-looking patterns in every log line. `httpx` and LiteLLM request
  logging is turned off.
- **Model names** live only in `config/models.yaml`, one per role (currently `anthropic/claude-haiku-5-5`;
  the Assignment 4 judge is a different model). `model_params` there holds each model's provider
  options: Haiku gets thinking turned off and no `temperature`; the Groq option
  `groq/openai/gpt-oss-120b` gets `temperature: 0` and low reasoning effort. To switch a role without
  editing the file, set `SHIPYARD_MODEL_<ROLE>`, e.g.
  `SHIPYARD_MODEL_CI_TRIAGE=groq/openai/gpt-oss-120b shipyard run --pr 4 --dry-run`. Check that each
  model ID is current for your provider and supports tool calling.
