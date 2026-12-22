# Shipyard

Shipyard is a multi-agent DevOps system for GitHub. It triages failing CI runs, reviews pull requests
with inline comments, and acts on GitHub only through a deterministic policy engine.

> **Status: initial build (foundation).** The current build does four things:
> - It authenticates as a GitHub App.
> - It reads PR and CI data from the target repository.
> - It normalizes `pull_request` and `workflow_run` events.
> - It runs `shipyard run --pr N --dry-run`.
>
> The initial build makes **no write calls to GitHub**. Agents, the supervisor, the policy engine,
> webhooks and the dashboard come later.

## Layout

```
shipyard/                    # this repo
├── shipyard/
│   ├── cli.py               # `shipyard run --pr N --dry-run`
│   ├── config.py            # settings from env, secret-masking log filter
│   ├── handler.py           # handle_event(): the one entry point for CLI, replay and webhooks
│   ├── github/
│   │   ├── auth.py          # App JWT -> installation token (read-only, one repo), cached and renewed
│   │   ├── reader.py        # read-only REST client (GET only, target repo only)
│   │   └── errors.py
│   └── events/
│       ├── models.py        # Pydantic payload schemas + NormalizedEvent
│       └── normalize.py     # payload -> NormalizedEvent | Ignored
├── config/models.yaml       # one LiteLLM model per agent role (used once the agents are added)
├── events/recorded/         # recorded webhook payloads (filled once webhooks are added; committed)
├── scripts/setup_labels.py  # one-time label setup with YOUR token, not part of the agent
├── tests/
└── shipyard_kit/            # assignment kit: templates, sample events, playbook
```

## Install

You need Python 3.12 or newer.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"          # initial build
.venv/bin/pip install -e ".[dev,agents]"   # adds LangGraph, LiteLLM and FastAPI for the agents and webhook server
cp .env.example .env                        # then fill it in
```

## Environment variables

`.env.example` documents every variable. The table below lists the ones the initial build reads.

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

A ready-made target is scaffolded next to this repo in `../payouts-lite`. Locally, `ruff check .`
passes and `pytest -q` reports 10 passing tests across 4 files. It contains:

| Path | What it is |
|---|---|
| `src/payouts/` | Fees (MDR and GST rounded half-up), T+1 settlement and a FastAPI fee-quote endpoint |
| `src/auth/` | HMAC-signed merchant API tokens. **Protected** |
| `migrations/` | SQL migrations. **Protected** |
| `docs/` | Docs-only changes here are the Tier 0 candidates |
| `.github/workflows/ci.yml` | The kit's CI template, unchanged |
| `.shipyard/policy.yaml` | The kit's policy |
| `.shipyard/labels.yml` | The kit's label list |

Its `protected_paths` are:

```yaml
- ".github/workflows/**"
- ".shipyard/**"
- "src/auth/**"
- "migrations/**"
```

To publish it, run these commands. They use your own GitHub account:

```bash
cd ../payouts-lite
git init -b main && git add -A && git commit -m "Initial payouts service"
git remote add origin git@github.com:<you>/payouts-lite.git   # create the empty public repo first
git push -u origin main                                       # then check that CI is green on main
```

After that, create the labels. `scripts/setup_labels.py` uses **your** fine-grained token, with
Issues read & write on the target repo only. It never uses the App's token. It prints its plan
unless you pass `--apply`, and it is safe to run again.

```bash
GITHUB_SETUP_TOKEN=... .venv/bin/python scripts/setup_labels.py <you>/payouts-lite          # plan
GITHUB_SETUP_TOKEN=... .venv/bin/python scripts/setup_labels.py <you>/payouts-lite --apply
```

## CLI

```bash
shipyard run --pr 12 --dry-run          # summary of what Shipyard gathered
shipyard run --pr 12 --dry-run --json   # the full context: PR, files, diff, commits, CI runs, logs, policy
```

Run `shipyard` from the repo root: it reads `.env` from the current directory only.
Dry-run is the default and the only mode in the initial build. `handle_event(..., dry_run=False)` raises an error.

`run --pr N` builds a `pull_request` event and calls `handle_event()`, which is the same path that
webhooks and `shipyard replay` will use later. `handle_event()` makes only read-only calls. In order,
it:

1. Normalizes the event. Drafts, unhandled actions, other repositories and Shipyard's own events are
   ignored.
2. If a `workflow_run` event has no PR reference, finds the PR by its head SHA.
3. Fetches the PR snapshot: details, changed files with patches, unified diff, commits and head SHA.
   If the PR has moved past the event's commit, it flags the event as `stale`.
4. Fetches the CI runs for the head SHA. For each failed run, it fetches the failed jobs, the first
   failed step and the job log.
5. Loads `.shipyard/policy.yaml` and `labels.yml` from the default branch, never from the PR.

The output of `--json` contains the PR body, the diff and the CI logs exactly as GitHub returned
them. Secret masking of PR content is added later, so don't paste this output anywhere public.

## Tests

```bash
.venv/bin/pytest -q                       # mocked: 54 tests, no network
SHIPYARD_LIVE_PR=<n> .venv/bin/pytest -m live   # live: real GitHub App, read-only, 3 tests
```

**Mocked tests.** All GitHub traffic is mocked with `respx`. Requests that no mock matches fail the
test. The tests generate a fresh RSA key and never read `.env`. They use the kit's
`sample_events/*.json` and `job_log.code_bug.txt` directly.

| File | Covers |
|---|---|
| `test_auth.py` | JWT claims and signature; token scoped to one repo with read-only permissions; caching and renewal; installation lookup; errors that don't leak the key; log masking; settings validation |
| `test_github_reader.py` | GET-only with the installation token; pagination through `Link`, including `/repositories/<id>` links; refusal of other hosts; diffs too large to return; retries on rate limits; plain 403 not retried; token refresh on 401; 404s; PR lookup by SHA with fallback; jobs and steps; log redirect fetched without `Authorization`; expired logs; YAML loaded from `main` |
| `test_events.py` | All three kit fixtures; SHA-based PR resolution left to the handler; ignoring drafts, unhandled actions, other repositories and Shipyard's own bot (but not Dependabot); rejection of malformed SHAs |
| `test_handler.py` | Failed job and first failed step from the kit log; only GET requests apart from the token mint; PR found by SHA; no open PR; stale head; missing policy; ignored events make no calls; live mode refused |
| `test_cli.py` | `run --pr 3 --dry-run` summary; dry-run is the default; `--json`; exit codes for missing configuration (2) and GitHub errors (1) |
| `test_setup_labels.py` | The label script's create, update and skip plan |

**Live tests.** `test_live_github.py` runs against the real App and target repository. It mints a
token and checks that GitHub granted only read permissions on the target repo alone, loads the policy and labels from `main`, and runs `run --pr` on a real PR. The tests are
skipped unless `SHIPYARD_LIVE_PR` and the App variables are set.

## Design notes (initial build)

- **Read and write are separate.** `GitHubReader` only sends GET requests to paths under the target
  repo. The writer class arrives with the action executor, which is its only importer. The one POST in
  the initial build mints the installation token, and it lives in `auth.py`.
- **Retries.** A rate limit (`retry-after`, or `x-ratelimit-remaining: 0`) is retried with a capped
  wait. A 5xx response is retried twice. A plain 403 is a permission error and fails immediately.
- **Logs.** Job logs redirect to a pre-signed blob URL. Shipyard follows that redirect without its
  `Authorization` header, so the token is never sent to another host.
- **Secrets.** The private key and installation tokens are registered with a logging filter that
  masks them. `httpx` request logging is turned off.
- **Model names** live only in `config/models.yaml`. The supervisor and agents will read it.
  Check that the model IDs are current for your provider before adding them.
