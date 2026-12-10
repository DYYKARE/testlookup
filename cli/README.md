# testlookup-cli

**TestLookup CLI: QA intelligence from your terminal.**

Upload test reports, inspect runs and failures, read AI analysis, and gate a CI
job on real (non-quarantined) failures without leaving the shell. The CLI talks
to a TestLookup server over its REST API. The only state it keeps is a saved
connection profile.

## Install

The CLI is not published to a package registry. It needs Python 3.11 or newer.

**From your deployment.** A TestLookup deployment serves the CLI as a wheel,
without a login. Ask it for the file name, then install that file:

```bash
curl -s https://testlookup.example.com/api/v1/sdk/cli/info
# {"available": true, "version": "0.4.0", "filename": "testlookup_cli-0.4.0-py3-none-any.whl", ...}
pip install https://testlookup.example.com/api/v1/sdk/cli/testlookup_cli-0.4.0-py3-none-any.whl
```

`"available": false` means the deployment was built without the wheel (images
built by CI and `k3ssetup/deploy-k3s.sh` include it).

**From source.** Install it from a clone of the repository:

```bash
git clone https://github.com/test-intelligence/testlookup.git
cd testlookup
python -m venv .venv && . .venv/bin/activate   # optional, recommended
pip install ./cli
testlookup --help
testlookup --version
```

The package is `testlookup-cli`; it installs one console script, `testlookup`.

## Connect and authenticate

There are two ways to authenticate. Use a login on a workstation and an API key
in CI.

**Interactive login (JWT).** `auth login` posts your username and password to
`/api/v1/auth/login`, stores the returned access and refresh tokens in a
profile, and makes that profile active. When the server answers 401, the CLI
refreshes the access token once with the refresh token and saves the new one.

```bash
testlookup auth login --url http://localhost:8000      # prompts for username and password
testlookup auth whoami                                 # active profile, URL, auth type
testlookup doctor                                      # profile, reachability, auth in one verdict
```

In a script, give the password on stdin with `--password-stdin` (it needs
`--username`). `--password` / `-p` still works but prints a warning: other
users of the machine and CI logs can see a command line.

```bash
printenv TL_PASSWORD | testlookup auth login --url https://testlookup.example.com -u ci --password-stdin
```

When the server URL is plain `http://` and the host is not this machine, the
CLI prints one warning before it sends a password, token or API key: anyone on
the network path can read them. Use an `https://` URL.

**API key (CI).** Set `TESTLOOKUP_URL` and `TESTLOOKUP_API_KEY` and do not run
`auth login` on the runner. The key is sent as the `X-API-Key` header. Create a
key in the web UI under **Settings → API Keys**, or with
`testlookup keys create --name ci` while logged in (the raw key is shown once).

```bash
export TESTLOOKUP_URL=https://testlookup.example.com
export TESTLOOKUP_API_KEY=qai_your_api_key_here
testlookup doctor
```

Accepting or rejecting an AI report review needs a signed-in user: `reviews
accept` and `reviews reject` refuse to run with an API key.

`doctor` checks, in order, that a server URL is resolved, that the server
answers `GET /health/version` (and reports its version and build), and that the
credentials are accepted (an authenticated `GET /api/v1/projects`). It exits 1
only when a check fails outright; a reachable server with no credentials is a
warning, so it also works as a CI preflight. `health` reports the server's own
view of its dependencies (`GET /health/ready`) and exits non-zero unless the
status is `ready`.

## Configuration

| Setting | Where it comes from |
|---|---|
| Profile name | `--profile <name>` on a command, else `TESTLOOKUP_PROFILE`, else the `active_profile` file written by `auth login`, else `default` |
| Saved profiles | `profiles.json` in the per-user config directory: `~/.config/testlookup/` on Linux, `~/Library/Application Support/testlookup/` on macOS, `%LOCALAPPDATA%\testlookup\testlookup\` on Windows. Written owner-only (0600) on POSIX. |
| Server URL | The saved profile's `url`. If the selected profile is not saved: `TESTLOOKUP_URL`, default `http://localhost:8000` |
| Credentials | The saved profile's tokens (from `auth login`). If the selected profile is not saved: `TESTLOOKUP_API_KEY` (sent as `X-API-Key`); without it, requests are unauthenticated |

Resolution is all-or-nothing per profile: when the selected profile name exists
in `profiles.json`, the CLI uses it and ignores `TESTLOOKUP_URL` and
`TESTLOOKUP_API_KEY`. The environment variables are the fallback for a profile
name that has not been saved, which is the normal case on a CI runner. On a
machine that already has a saved `default` profile, select an unsaved name (for
example `TESTLOOKUP_PROFILE=env`) to use the environment variables instead.
When a saved profile is used while `TESTLOOKUP_API_KEY` or `TESTLOOKUP_URL` is
set, the CLI prints one warning on stderr naming the ignored variables (stdout,
and so `-o json`, is unchanged).
There is no global `--url` option; `auth login --url` sets the URL of the
profile it saves.

`auth logout` ends the session on the server (`POST /api/v1/auth/logout`, which
also revokes the user's refresh tokens), then removes the stored access token,
refresh token and API key from the profile and keeps its URL. It prints what it
removed. If the server cannot be reached, the stored credentials are still
removed and a warning says the session stays valid on the server until it
expires. Removing a stored API key does not revoke it: use `keys revoke` for
that. For a profile that is not saved (credentials from `TESTLOOKUP_API_KEY`),
`auth logout` changes nothing and says so.

## Command reference

Every group has `--help`, for example `testlookup upload file --help`.

| Group | Subcommands | Purpose |
|---|---|---|
| `auth` | `login`, `logout`, `whoami` | Log in with username and password (saves a JWT profile; `--password-stdin` for scripts), end the session and remove the stored credentials, show the active profile |
| `doctor` | (none; run `testlookup doctor`) | One-shot setup check: profile, server reachability and build, credentials |
| `health` | (none; run `testlookup health`) | Server readiness from `GET /health/ready`, with per-dependency detail |
| `projects` | `list`, `get <project-id>`, `export <project>`, `import <zip>` | List accessible projects, show one project; export a project's settings and test catalog as a signed ZIP (QA lead), import one as a NEW project (admin) (see [Exporting and importing a project](#exporting-and-importing-a-project)) |
| `runs` | `list`, `get <run-id>`, `timing <run-id>` | List runs from the last 30 days (`--days N`, `--days 0` for all time; `--project`, `--status`, `--page`, `--size`), with the window in the table title; show one run; how long a run took and where the time went (see [Execution time](#execution-time)) |
| `tests` | `list <run-id>`, `get <run-id> <test-id>` | List a run's test cases (`--status`, `--suite`, `--page`, `--size`); show one test case, with `--show-steps` to summarise its step tree |
| `search` | (none; run `testlookup search "<query>"`) | Global search across tests, runs, suites, defects and more (`--types`, `--project`) |
| `intelligence` | `show <run-id>`, `refresh <run-id>`, `history <run-id>` | Run intelligence summary (status, pass rate, release recommendation, executive summary); force a refresh; the run's stored AI versions (same as `ai-history`) |
| `ai-history` | (top-level command; `ai-history <run-id>`) | A run's stored AI analysis versions, and the diff of two (`--diff 1..latest`) (see [AI history](#ai-history)) |
| `compare-ai` | (top-level command; `compare-ai <run-id>`) | A run's AI analysis against the previous run's (same suite and branch, or `--baseline`); `--fail-on-verdict-regression` for CI (see [AI history](#ai-history)) |
| `deep` | `start`, `status`, `clusters`, `findings` (each takes `<run-id>`) | Queue a deep investigation, check its pipeline status, list failure clusters and findings |
| `reports` | `pdf <run-id>`, `share <run-id>` | Download a PDF report (`--out`, `--layout executive\|engineering`); create a time-limited share link (`--expires` 1-30 days) |
| `reviews` | `list <project-id>`, `accept <review-id>`, `reject <review-id>` | Human review of AI-generated reports: list the queue (`--state`, `--limit`), accept (`--notes`), reject (`--reason`, `--notes`) |
| `analytics` | `trends`, `chart`, `execution` | The chart data the UI draws, as a table, CSV or JSON (see [Chart data](#chart-data)); a project's execution time per suite and its duration regressions (see [Execution time](#execution-time)) |
| `keys` | `create`, `list`, `revoke <key-id>` | Create a personal API key (`--name`), list keys, revoke one (`--yes` skips the prompt) |
| `upload` | `file <path>`, `dir <directory>` | Upload one report file, or every `.xml`, `.json` and `.trx` file in a directory (see [Uploading results](#uploading-results)) |
| `ci-verdict` | (top-level command) | Quarantine-aware CI gate: exit 0 when every failure in a run is quarantined (see [Gating CI with ci-verdict](#gating-ci-with-ci-verdict)) |
| `compliance-pack` | `verify <zip>`, `list <release>`, `generate <release>`, `download <release> -o <zip>` | Verify a downloaded compliance pack offline: every file against its manifest and the Ed25519 signature (`--public-key`, `--manifest-sha256`, `--require-signature`, `--json`; see [Verifying a compliance pack](#verifying-a-compliance-pack)); list, build (QA lead) and download a release's packs (`--pack` for one id; default the newest) |
| `release` | `gate <release>`, `evidence <release>`, `list` | The release's gate verdict as a CI exit code (`--evaluate`, `--fail-on`, `--fail-open`, `--json`; see [Gating a release](#gating-a-release)); advisory evidence for one build as JSON (see [Advisory release evidence](#advisory-release-evidence)); releases with their standing verdict |
| `quarantine` | `list`, `approve <id>`, `reject <id>`, `release <id>` | The Flaky › Quarantine queue; approve (`--reason`, `--days`), reject, release early (`--reason`) — QA lead |
| `defects` | `jira preview`, `jira create` | Preview or file a failure signature (`--fingerprint` or `--cluster`) as a Jira issue (`--target webhook` emits the outbound event instead) |
| `investigations` | `start <run-id>`, `list`, `show <id>` | Deep investigations: start one for a run, a project's list, one investigation's cause and confidence |
| `activity` | `list`, `show <event-id>`, `types`, `export -o <file>` | A project's activity ledger, newest first, as on its Activity tab (`--since 7d`, `--category`, `--event`, `--release`, `--all` follows the cursor; a page with more says so); one event's before/after diff; the event vocabulary; CSV / NDJSON export (QA lead) |
| `cases` | `list`, `get <id>`, `history <id>`, `export -o <file.xlsx>` | A project's authored test cases from Test Management, read-only: the list (`--status`, `--type`, `--priority`, `--suite`, `--search`, `--owner`, `--automation`, `--requirement`, `--include-archived`; `--all` reads every page, and a page with more says so); one case with its steps (a `TC-` short id resolves with `--project`); its saved versions; the Excel export (see [Test cases](#test-cases)) |

## Common tasks

```bash
# Upload results after a test run (--project is the project UUID)
testlookup upload file results.xml --project "$PROJECT_ID" --build "$BUILD_ID" --wait

# Gate the job on real failures only
testlookup ci-verdict --run "$RUN_ID" --project "$PROJECT_ID"

# Look around
testlookup projects list
testlookup runs list --project "$PROJECT_ID" --status FAILED
testlookup tests list "$RUN_ID" --status FAILED
testlookup tests get "$RUN_ID" "$TEST_ID" --show-steps
testlookup cases list --project "$PROJECT_ID" --status draft --status review_requested
testlookup search "connection reset"
testlookup intelligence show "$RUN_ID"

# Human review of AI reports (accept and reject need `auth login`)
testlookup reviews list "$PROJECT_ID"
testlookup reviews accept "$REVIEW_ID" --notes "checked against the logs"
testlookup reviews reject "$REVIEW_ID" --reason unsupported_claim

# Reports
testlookup reports pdf "$RUN_ID" --out run-report.pdf --layout engineering
testlookup reports share "$RUN_ID" --expires 14
```

## Uploading results

`testlookup upload file <path>` sends one report to `POST /api/v1/ingest/file`.
`testlookup upload dir <directory>` does the same for every `.xml`, `.json` and
`.trx` file directly in that directory (not recursive), one ingestion job per
file, and exits 1 if any file fails.

| Option | Meaning |
|---|---|
| `-p`, `--project` | Project UUID (required) |
| `-b`, `--build` | Build number or identifier (required) |
| `--branch`, `--commit`, `--release` | Git branch, commit SHA, release name |
| `-f`, `--format` | `auto` (default, detected from content), `junit`, `testng`, `allure`, `cypress`, `playwright`, `pytest`, `robot`, `cucumber`, `nunit`, `trx`, `xunit`. An unknown value is rejected before any request. |
| `--ci-provider`, `--repo`, `--pr-number`, `--ci-actor`, `--ci-run-url` | Override the auto-detected CI context |
| `--commit-range-base <ref>` | Pin the base of the collected commit range |
| `--no-commit-range` | Do not collect the commit range from local git |
| `--environment <text>` | The environment the run executed against (`staging`, `prod`, ...); shown on the run and in its configuration drift |
| `--executed-at <ISO 8601>` | When the tests ran (`2026-11-20T23:10:00Z`, `2026-11-20T23:10:00+01:00` or `2026-11-20`; a time without a zone is UTC), sent as the `executed_at` form field. Charts and time windows then place the run on that day instead of the upload day, which matters for a backfill or a report uploaded the morning after. Checked before anything is sent: a value that is not ISO 8601, in the future, or more than 365 days ago (which the server would replace with the upload time) is a usage error (exit 2) |
| `--run-context-root <path>` | Directory whose lockfiles are hashed into the run context (default: the working directory) |
| `--runtime <KEY=VERSION>` | A runtime the tests ran on, e.g. `--runtime java=21.0.2`; repeatable. Beats `TESTLOOKUP_RUNTIME` per key |
| `--image-digest <NAME=sha256:...>` | An image the tests ran in, with its 64-hex digest; repeatable. Replaces `TESTLOOKUP_IMAGE_DIGESTS` |
| `--no-run-context` | Send no run context at all (same as `TESTLOOKUP_RUN_CONTEXT=0`) |
| `--no-ai` | Skip the AI analysis, the suite comparison and the automatic Investigator run of the uploaded run (sends `run_ai=false`) |
| `--wait` / `--no-wait` | Wait until the server has ingested the report and exit non-zero if it refuses it (over the result cap, unparseable, empty). When the upload carried a commit range, it also prints what became of it: `Commit range: stored`, or a warning when the server cut it, could not read it or failed to save it (the results are ingested either way). Default `--no-wait`: the command returns once the upload is accepted. |
| `--wait-timeout <seconds>` | How long `--wait` waits (default 600; for `upload dir` one budget covers every file) |
| `--idempotency-key <key>` | `upload file` only. Reuse the same key with the same account, project, file and metadata after an uncertain response on a receipt-aware server. Accepts 1–128 ASCII letters/digits or `_.:-`, starting with a letter/digit. A key is generated once per upload when omitted. |
| `--profile`, `-o`/`--output` | Profile to use; `table`, `json` or `yaml` output |

Admission 429 responses and 503 responses without an upload receipt retry with
the same key, honouring `Retry-After` (otherwise backing off from 0.5 s), within
five minutes. A 503 carrying an original task/run receipt switches to polling
that task and never sends a second upload. Confirmation polling stays within
the remaining five-minute budget and, with `--wait`, its shorter wait timeout.
If still pending, the command exits nonzero and JSON/YAML retains the original
IDs and state. A terminal processing failure also exits nonzero.

When the HTTP response is lost entirely, the CLI makes no automatic replay. Its
diagnostic includes the generated key. On a receipt-aware server, rerun
`upload file` with `--idempotency-key` and identical file/options to recover that
invocation. Keep the chosen key for that report when retrying from CI. Changed
content with the same key returns 409. A new independent upload uses a new key.
Older servers may ignore this optional header, so check any known receipt
before manually submitting again. See [upload recovery](../docs/operations/upload-client-recovery.md).

An ordinary 202 acceptance preserves the default `--no-wait` behavior. The
accepted upload's JSON carries `run_id` and `task_id`:

```bash
RUN_ID=$(testlookup upload file results.xml -p "$PROJECT_ID" -b "$BUILD_ID" --wait -o json | jq -r '.run_id')
```

## Gating CI with ci-verdict

`testlookup ci-verdict <run-id>` (or `--run <run-id>`, the older spelling,
which still works; two different ids are a usage error) fetches the run's `FAILED` and `BROKEN`
test cases and the project's quarantine manifest
(`GET /api/v1/projects/{project_id}/quarantine/manifest`), then splits the
failures into real and quarantined. A failure counts as quarantined when its
fingerprint (`sha256(class_name::test_name)[:16]`, recomputed by the CLI)
matches a manifest entry, or, failing that, when its exact
`(test_name, suite_name)` pair does. It does not read the release-gate
verdict (GO / NO_GO); `testlookup intelligence show <run-id>` prints the run's
release recommendation, and the MCP `check_run_release_readiness` tool returns
the full decision. For a whole project, the MCP `check_release_readiness` tool
states the verdict `/overview` shows (GREEN / AMBER / RED, decided by the
server from the project's release-gate policy, with the hard caps that fired as
blockers, or "Pending" when the window has no executions); given a
`release_id`, it returns that release's stored gate decision
(`GET /api/v1/releases/{id}/gate`) and its blocking reasons.

| Option | Meaning |
|---|---|
| `--run <run-id>` | Run to judge (required) |
| `-p`, `--project <project-id>` | Project; inferred from the run when omitted |
| `--strict` | Exit 1 on any failure, quarantined ones included |
| `--fail-open` | On an API or network error, exit 0 with a warning instead of 2. It does not apply to a run that is still in progress or empty |
| `--timeout-seconds N` | Wait up to N seconds (polling every 5 s) for an in-progress run to finish. Default 0 does not wait: a run that is still in progress exits 2 |
| `--allow-partial` | Judge the run as it is now, even when it is still in progress or holds zero tests |
| `--profile`, `-o`/`--output` | Profile to use; `table` or `json` (the full partition) |

| Exit code | Meaning |
|---|---|
| `0` | No real failures; quarantined failures do not block (also: an infrastructure error with `--fail-open`) |
| `1` | At least one real (non-quarantined) failure, or any failure with `--strict` |
| `2` | API or network error, or the run was still in progress after `--timeout-seconds`. Fails closed by default. Also: the run is still in progress and no `--timeout-seconds` was given, or the run holds zero tests (nothing was ingested); pass `--allow-partial` to judge such a run anyway |

A run that is still in progress has no failed tests yet, and a run with zero
tests has nothing to judge, so neither counts as a pass. In a pipeline, upload
with `--wait` or give `ci-verdict` a `--timeout-seconds`.

CI recipes for GitHub Actions, Jenkins and GitLab are in
[Flaky tests](../user-guide/flaky-tests.md#gating-ci-on-real-failures-only-testlookup-ci-verdict).

## Chart data

```bash
testlookup analytics trends --project "$PROJECT_ID" --release "$RELEASE_ID" --suite checkout --days 90
testlookup analytics trends --project "$PROJECT_ID" --by suite --format csv > pass-rate-by-suite.csv
testlookup analytics chart --metric duration_p95 --group-by week --group-by environment -o json
```

`analytics trends` is `--metric pass_rate` per UTC day by default; `--by
<dimension>` adds one series per value (the 7 largest plus "other", unless
`--top-n` says otherwise). `analytics chart` takes any `--metric` over one or
two `--group-by` dimensions. Both take `--project` (omit it for every project
you can read), `--days` (default 30, 1-365) and `--top-n`. `--release` and
`--suite` repeat (OR within each, AND across); a release is a UUID or
`unattributed`, and an unreadable release refuses the whole request (exit 4).
Both read `GET /api/v1/analytics/chart-data`, the endpoint MCP's
`get_chart_data` reads too.

`--format` (alias `--output`, `-o`) is `table`, `csv` or `json`. `csv` writes
the UI export's layout (scope as `# Label,value` lines, a gap as an empty cell,
never 0) as UTF-8 with `\n` line ends and no BOM; `table` draws a sparkline per
series. The UI's Trends page draws its catalogue charts from the same endpoint,
but its pass-rate trend card reads `/metrics/trends`, which counts every run
that touched a suite whole, so under `--suite` that card and these commands
differ. The server allows 120 chart-data requests a minute per user.

## Jenkins pilot upload

Bind `TESTLOOKUP_URL` and a Jenkins-managed project-bound
`TESTLOOKUP_API_KEY` in the upload step. Select a dedicated unsaved CLI profile,
or an isolated job config directory, so a saved profile cannot override the
job's endpoint and credential. Set `TL_CI_PROFILE` to the chosen unsaved name.
Use a key unique to the job, build and report within the project, and retain
the same key and original input bytes for an uncertain retry. For a
human-initiated analysis pilot, pass `--no-ai` so this upload only intakes results.

```bash
testlookup upload file results.xml --project "$TL_PROJECT_ID" \
  --build "$BUILD_NUMBER" --commit "$GIT_COMMIT" --environment "$TL_ENVIRONMENT" \
  --idempotency-key "$TL_UPLOAD_KEY" --profile "$TL_CI_PROFILE" --wait --no-ai --output json
```

Run the upload after collecting the report, including when tests fail. Keep the
producer result and the upload step result separate in Jenkins. A successful
upload means TestLookup ingested the report. The stored release gate is read
separately. With a pending receipt, poll the existing task. When the submission
response was lost, a receipt-aware server can resume it with the same account,
project, metadata, file and key. Record any unresolved upload alongside the
original test result.

## Execution time

```bash
testlookup runs timing "$RUN_ID"                         # KPI line, suites, the 10 slowest tests, regressions
testlookup runs timing "$RUN_ID" --slowest 25 --json     # the REST body
testlookup runs timing "$RUN_ID" --fail-on-regression    # CI: exit 7 when the run got slower
testlookup analytics execution --project "$PROJECT_ID" --days 30 --branch main --suite checkout
```

`runs timing` reads `GET /api/v1/runs/{run_id}/timing` and prints a line such
as `Wall clock 9.0 s · Test time 17.4 s · Parallelism 1.9×`: the wall clock is
how long the run took on the clock, the test time is the sum of the test
durations, and parallelism is their ratio. Then the setup / test body /
teardown totals, the suites, the slowest `--slowest` tests (default 10, 1-100)
against their duration baselines, and the run's duration regressions (tests
slower than their baseline, suites slower than their history).

`analytics execution` reads `GET /api/v1/analytics/execution-metrics`, the
endpoint the UI's Trends > Execution time and MCP's `get_execution_metrics`
read. It needs `--project` and takes `--days` (default 30, compared with the
window of the same length before it), `--branch`, `--top` (1-100) and the
repeatable `--release` and `--suite`. It prints the totals, wall clock and
test time p50/p95 per suite with their change, the suite and test duration
regressions, and the slowest tests by p95.

A figure the test report did not carry is `not reported` (or `-` in a table),
never 0: a JUnit file has no timestamps, so a JUnit run has a test time but no
wall clock. A block the server could not judge prints its reason ("not enough
history (4 of 10)"). Both commands take `--json` (or `-o json`) for the REST
body. Slowness never changes the exit code unless you pass
`--fail-on-regression`, which exits `7` when the run has at least one
duration regression and `0` otherwise, including when the run could not be
judged (that is printed as a warning). The per-test CSV is the API's
`GET /api/v1/runs/{run_id}/timing.csv` (the Timing tab's Export CSV).

## AI history

Every AI analysis of a run is kept as a version (a re-analysis no longer
overwrites the last one), and a run's analysis can be compared with the
previous run's:

```bash
testlookup ai-history "$RUN_ID"                       # one row per stored version
testlookup ai-history "$RUN_ID" --diff 1..latest      # what changed between two versions
testlookup compare-ai "$RUN_ID" --fail-on-verdict-regression   # CI: exit 8 when the AI verdict got worse
```

`compare-ai` picks the previous run of the same primary suite on the same
branch (`--baseline <run-id>` overrides it) and prints the verdict change, new
and resolved root causes and the tests whose AI category changed. Without a
reachable LLM the summary is the deterministic one, and it says so.
`--fail-on-verdict-regression` exits `8` only when the verdict got worse; a
comparison it cannot judge prints a warning and exits `0`. Both commands take
`--json` (or `-o json`) for the REST body.

## Verifying a compliance pack

A compliance pack generated since W11 carries `signature.json`: an Ed25519
signature by the deployment's key over the SHA-256 of `manifest.json`, the
pack id and the key id. `compliance-pack verify` checks a downloaded pack with
no server and no network: it reads the ZIP and the deployment's public key
(the PEM from `GET /api/v1/compliance-packs/signing-keys`, the release panel's
**Public key** button, or one a reviewer was given out of band).

```bash
testlookup compliance-pack verify pack.zip --public-key testlookup-compliance-k-1a2b3c4d5e6f7a8b.pem
testlookup compliance-pack verify pack.zip --public-key key.pem --manifest-sha256 "$RECORDED_SHA256"
testlookup compliance-pack verify pack.zip --public-key key.pem --require-signature   # an unsigned pack fails
testlookup compliance-pack verify pack.zip --json                                      # the verification as JSON
```

It checks every file the manifest lists against its SHA-256, refuses any file
the manifest does not list (except `signature.json`), compares the manifest
with `--manifest-sha256` when given (the digest recorded when the pack was
generated, shown in the app and in the download's `X-Manifest-Sha256`
header), and verifies the signature with `--public-key`. It prints one line,
for example `OK: signature valid (key k-1a2b3c4d5e6f7a8b), 12/12 files match`
or `TAMPERED: decision.json does not match the manifest` (one line per file
that does not match).

| Option | Meaning |
|---|---|
| `--public-key <pem>` | The deployment's Ed25519 public key. Without it the files are checked and the signature is not (`signature not checked`, exit 0) |
| `--manifest-sha256 <hex>` | The manifest digest recorded at generation; a different manifest is tampered |
| `--require-signature` | Offline the CLI cannot know a pack WAS signed: with this flag an unsigned pack exits 1. Needs `--public-key` |
| `--json` | Print the verification as JSON |

| Exit code | Meaning |
|---|---|
| `0` | Verified: every file matches and the signature is valid; or the pack is unsigned (tamper-evident only, a pack generated before signing existed); or no `--public-key` was given |
| `1` | Tampered: a file does not match or is not listed, the manifest does not match `--manifest-sha256`, the signature is invalid, or the pack is signed by another key than `--public-key` (both key ids are printed); with `--require-signature`, also an unsigned pack |
| `2` | The input could not be read (not a ZIP, a missing file, a key that is not an Ed25519 PEM), or a usage error |

What a valid signature proves: the deployment's key signed this exact
manifest. The private key is stored encrypted beside the deployment's data, so
it defends against storage-only tampering, not against an actor holding both
the database and `APP_SECRET_KEY`; keep the public key and the recorded digests
off-host for that. The command needs the `cryptography` package (a dependency
of the CLI since W11).

## Exporting and importing a project

`testlookup projects export <project> [-o FILE] [--force] [--no-wait] [--timeout 600]` exports a project's
**settings and test catalog** (suites, managed test cases and their versions, plans, strategies, releases,
gates, policies, integration settings, cadences, workflow definitions and agent configs) as one signed ZIP —
the same file the Project data page downloads. `<project>` is the project's id, name or slug. The command starts
the export (QA lead or admin; a running export of the same project is followed, not restarted), polls it every
2 seconds, then streams the archive to `FILE` (default `./<slug>-settings-catalog-<YYYYMMDD-HHMM>.zip`); an
existing file is never overwritten without `--force`. `--no-wait` prints the job id instead.

Members, API keys and secrets are never in the archive: integration secrets stay on the server and typed
secrets are redacted.

**Run history (0.4.0).** `--history [--days 30|90|365|all] [--max-runs N]` adds the run history of the window
(default 90 days, at most 2000 runs, newest first): runs, test results, AI analyses and their versions, failure
clusters, release decisions and gate history, stored documents (raw Allure results, HTTP exchanges, live events,
run summaries, AI versions, decision reports) and the attachments under each run's result-file prefix, copied byte
for byte and **unscanned** (text rows and documents are scrubbed of secrets). Runs still in progress and AI
pipelines still running are skipped; raw report uploads and pipeline scratch files never travel. The archive is
then schema 2 and may be up to 2 GB; the default file name becomes `./<slug>-project-data-<YYYYMMDD-HHMM>.zip`,
the default `--timeout` 10800 seconds, and the success line reads `Exported <name>: <runs> runs, <rows> rows,
<documents> documents, <attachments> attachments (<size>)`. Without `--history` the request carries no body and
the archive is exactly the catalog export above (schema 1), which an older TestLookup still imports.

`testlookup projects import FILE [--name NAME] [--new-copy] [--no-wait] [--timeout 10800]` creates a **new**
project from an export (admin; nothing is ever merged into an existing project). The file is checked locally
first — a missing file, an empty file, a file over 2 GB or one that is not a ZIP is refused without a request.
A file up to 50 MB is sent in one request; a larger one is sent in **parts of 32 MB** (one part read from disk at
a time, each with its SHA-256 in `X-Part-Sha256`) and then completed. An interrupted upload resumes: re-running
the same command finds the open upload and sends only the parts it lacks (`Resuming upload: 7 of 12 parts already
received`). The default name is
`<source> (imported)`, then `(imported 2)` …; `--name` picks one (refused when an active project already has it).
Re-running the same command with the same file and name creates **one** project — the second run prints
`Already imported as <name>` — because the request carries a deterministic `client_token` (a UUID derived from
the file's SHA-256 and the name); `--new-copy` makes a deliberate second copy. When the import finishes the CLI
prints the new project's name and id, the rows inserted per table, and every skipped / cleared / switched-off
line. An imported project sends nothing: webhooks, team channels, code-host integrations and notification rules
arrive switched off, run cadences arrive paused for 90 days, and authorship maps to people with the same username
here (otherwise it is cleared). A history import keeps every original timestamp, triggers nothing (no AI
analysis, notification, webhook or gate), pauses the new project's retention purge for 90 days and queues one
search rebuild; the CLI adds the history block — runs and their date range, test results, stored documents per
collection, attachments, anything not imported and why, the retention pause, how many imported runs are from the
last 7 days (an all-projects digest can list them) and whether search is being rebuilt. A refusal (a tampered or
newer archive, an invalid row or document, a part sent twice with different content) prints the server's
sentence and exits `1`.

```bash
testlookup projects export "Payment Service" --history --days all -o payment-history.zip
testlookup projects import payment-history.zip                # parts of 32 MB when over 50 MB; re-run to resume
testlookup projects export "Payment Service" -o payment-service.zip
testlookup projects import payment-service.zip                # -> Payment Service (imported)
testlookup projects import payment-service.zip                # -> Already imported as Payment Service (imported)
testlookup projects import payment-service.zip --new-copy     # -> Payment Service (imported 2)
```

## Test cases

`testlookup cases` reads the authored test cases on the Test Management page, read-only (the `tests` group is
a run's results). It calls the routes the page calls, so it lists the same cases in the same order, newest
first. `--project` (an id or the exact name) is required on `list` and `export`, because a non-admin who names
no project gets an empty list.

```bash
# Drafts and review requests in one suite; -o json or -o yaml for every field and the full ids
testlookup cases list --project "Checkout Service" --status draft --status review_requested --suite checkout
# Every case, in pages of 200 (stops after 50 pages, and says so)
testlookup cases list --project "Checkout Service" --all -o json > cases.json
# One case with its steps, by the short id the UI prints; then its saved versions
testlookup cases get TC-1A2B3C --project "Checkout Service"
testlookup cases history TC-1A2B3C --project "Checkout Service"
# The Excel workbook the page's Export button downloads
testlookup cases export --project "Checkout Service" --priority P0 -o checkout-cases.xlsx
```

- `list` takes the list's filters: `--status`, `--type` and `--priority` (repeat them for several; `P0`-`P3`
  are accepted), `--suite`, `--search` (title, description, tags, a `TC-` id prefix or a requirement key),
  `--owner me|<user-id>`, `--automation automated|not_automated`, `--requirement` and `--include-archived`.
  Without `--status`, deprecated and archived cases are left out. `--page` and `--size` (1-200, default 25)
  read one page; a page with more prints `N shown of M, more cases — pass --all, or --page K`.
- `get` and `history` take the case id, or the `TC-` short id with `--project`. A short id is looked up in the
  project's cases (archived ones included) and must match exactly one case id; none or several exits `2` and
  lists the candidates. A deprecated case needs its full id.
- `export` takes only the export's own filters (`--status`, `--type`, `--priority`, `--search`, `--owner`,
  `--automation`, `--requirement`). It has no `--suite`, and without `--status` the workbook holds every status,
  deprecated and archived included.
- A refusal exits with the codes below: `4` for a project or case you cannot read (or a project name that
  matches none or several), `5` for no such case, `2` for an unknown status or priority.

## Release names

Every `--release` and `<release>` takes a release id, `unattributed` (analytics), or the release's exact
**name**, then its exact **version**, case-insensitively; every `--project` takes an id or the project's exact
name. Names are not unique, so a name that matches several releases (or none) exits `4` and lists the
candidates with their ids (or the closest names) — the CLI never picks one.

## Gating a release

`testlookup release gate <release> [--project <name>]` prints the release's stored verdict (the one on its
release page: verdict, pass rate, evidence, blockers) and exits with a stable code, so a pipeline can block on it:

| Code | Meaning |
|---|---|
| `0` | `GO`, or `CONDITIONAL_GO` (unless `--fail-on CONDITIONAL_GO`) |
| `1` | `NO_GO` (or `CONDITIONAL_GO` with `--fail-on CONDITIONAL_GO`) |
| `3` | No verdict to act on: `NOT_EVALUATED` (not enough evidence) or never evaluated |
| `2` | Infrastructure error: network, 5xx, authentication, permission, an unknown or ambiguous release name. Fails closed; `--fail-open` exits `0` with a warning instead |

`--evaluate` records a fresh verdict first (QA lead or a project API key); it then appears in the release's
gate history. `--json` prints `{release_id, gate}`.

```yaml
# GitHub Actions
- name: Release gate
  run: testlookup release gate "2026.10" --project "Checkout Service" --evaluate --fail-on NO_GO
  env:
    TESTLOOKUP_URL: ${{ secrets.TESTLOOKUP_URL }}
    TESTLOOKUP_API_KEY: ${{ secrets.TESTLOOKUP_API_KEY }}
```

```yaml
# GitLab CI
release-gate:
  script:
    - testlookup release gate "2026.10" --project "Checkout Service" --fail-on NO_GO
```

## Advisory release evidence

`testlookup release evidence <release>` compares the release's stored gate decision with the runs that decision names, for one build. It only reads: it never evaluates the gate and adds nothing to the gate history.

```bash
testlookup release evidence "2026.12" --project "Checkout" \
  --commit 1234567890abcdef1234567890abcdef12345678 --environment ci \
  --suite checkout --suite payment --max-age-hours 24
```

`<release>` is an id, a name or a version. These options are all required: `--project` / `-p` (the project that owns the release, by id or exact name), `--commit` (the build's full Git commit hash, 40 or 64 hex characters), `--environment` (the execution environment the upload sent; compared exactly, case included), `--suite` (a suite the build is expected to have run; repeat it, 1 to 100 names) and `--max-age-hours` (how old the decision and its runs may be, 1 to 8760). `--profile` is optional.

It always prints JSON (`schema_version` 1) and exits `0` when the read succeeded, whatever the `status`, so read `status` in the pipeline. Errors use the exit codes in [Output and exit codes](#output-and-exit-codes).

| `status` | Meaning |
|---|---|
| `never_evaluated` | The release has no stored gate decision; `decision` is `null` |
| `insufficient` | The stored verdict is `NOT_EVALUATED`, or the decision names no usable set of runs |
| `review_required` | A decision exists and `issues` lists what does not match, for example `commit_mismatch`, `environment_mismatch`, `stale_run`, `stale_decision`, `required_suites_unproven` |
| `observed_match` | The runs the decision names match the commit and environment, are inside the age limit, and every expected suite has measured results |

`suites` gives each expected suite a `status` (`observed`, `missing`, `unknown`, `skipped_or_quarantined` or `unmeasured`) with its counts, and `matching_run_ids` lists the runs that matched. To block a pipeline on the verdict itself, use `release gate`.

## Output and exit codes

Commands that print data take `-o`/`--output`: `table` (default) or `json`, and
most also accept `yaml`. Exceptions: `reports pdf`, `projects export`,
`activity export`, `compliance-pack download` and `cases export` use `-o` for the output
file path, `analytics trends` and `analytics chart` take `table|csv|json`,
`runs timing`, `analytics execution`, `ai-history` and `compare-ai` take `table|json` (or `--json`),
`activity show`, `activity types`, `compliance-pack verify`, `compliance-pack list`,
`compliance-pack generate`, `defects jira preview`, `defects jira create`,
`investigations start` and `release gate` take a `--json` switch instead of `-o`,
and `intelligence refresh`, `deep start` and `keys revoke` print only a
confirmation. Errors and warnings go to stderr, so `-o json | jq` sees only the
JSON document.

Commands that show AI-generated reports (`intelligence show`) print the
report's review state and the AI disclaimer to stderr. `unknown` means the
server sent no review status: treat the report as an unreviewed draft.

Apart from `ci-verdict`, `release gate` and `compliance-pack verify` (above), failures map to stable exit codes:

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | General error, server error (including 429), unreachable server, or a failed check (`doctor`, `health`, `upload dir`) |
| `2` | Validation error (HTTP 400/422) or a command-line usage error |
| `3` | Authentication failed (HTTP 401) |
| `4` | Permission denied (HTTP 403) |
| `5` | Not found (HTTP 404) |
| `6` | Timed out (HTTP 408/504, or a client-side timeout) |
| `7` | `runs timing --fail-on-regression` only: the run has duration regressions |
| `8` | `compare-ai --fail-on-verdict-regression` only: the AI verdict got worse than the baseline's |

## CI context and commit ranges

`upload` detects CI context from the standard environment variables of GitHub
Actions, GitLab CI, Jenkins, Azure DevOps and CircleCI: the provider,
repository, pull or merge request number, actor and run URL. Branch, build
number and commit SHA are not detected; pass `--build` (required), `--branch`
and `--commit` yourself. Precedence, lowest first: detection, then the
`TESTLOOKUP_CI_PROVIDER`, `TESTLOOKUP_CI_REPO`, `TESTLOOKUP_PR_NUMBER`,
`TESTLOOKUP_CI_ACTOR` and `TESTLOOKUP_CI_RUN_URL` environment variables, then
the matching options.

`upload` also collects the commit range (base..`HEAD`, up to 100 commits with
their changed files) from local git, so failures can be attributed to the
commits that plausibly caused them. Pin the base with `--commit-range-base` or
`TESTLOOKUP_COMMIT_RANGE_BASE`; turn collection off with `--no-commit-range` or
`TESTLOOKUP_COMMIT_RANGE=0`. Both detection and collection are best-effort and
never fail an upload. See
[Getting results in](../user-guide/getting-results-in.md#commit-range-who-changed-what)
for base selection and the shallow-clone caveat.

## Run context (configuration drift)

Since 0.2.0 `upload` sends a **run context** beside the file, so the run page's
**Changes** tab can say *Configuration drift: poetry.lock changed · java 21.0.1
→ 21.0.2* against the baseline build. Nothing is fetched over the network; the
CLI collects it once per command (`upload dir` stamps every file with the same
one):

- **Dependency fingerprints**: the sha256 of the raw bytes of each lockfile
  directly in `--run-context-root` (else `TESTLOOKUP_RUN_CONTEXT_ROOT`, else the
  working directory) — `poetry.lock`, `package-lock.json`, `yarn.lock`,
  `pnpm-lock.yaml`, `requirements.txt`, `pom.xml`, `build.gradle`, `go.sum`,
  `Cargo.lock`, `Gemfile.lock` and the rest of the list in
  [the client README](../client/README.md#run-context-runtime-and-dependency-drift).
  No directory walk; regular files of at most 50 MB.
- **Runtime**: `testlookup-cli` (this CLI's version) plus what you state with
  `--runtime KEY=VERSION` or `TESTLOOKUP_RUNTIME=java=21.0.2,node=20.11.1`. The
  CLI never records its own Python: it is not the runtime your tests ran on.
- **Images**: `--image-digest NAME=sha256:<64 hex>` or `TESTLOOKUP_IMAGE_DIGESTS`.
- **Environment**: only `TZ`, `LANG`, `LC_ALL`, `PYTHONHASHSEED`, `NODE_ENV`,
  `ImageOS`, `ImageVersion`, `RUNNER_OS`, `RUNNER_ARCH`, `CI_RUNNER_VERSION`,
  `CI_SERVER_VERSION` and `BUILD_IMAGE`; a token-shaped value is sent as
  `[REDACTED]`, a `user:password@` URL loses its password, each value is cut to
  200 characters.

A `--runtime` / `--image-digest` entry that is not `KEY=VALUE` with a valid
name and version is named in a warning and left out. If the server refuses the
context (an older server with a different allowlist), the upload is sent again
without it, once, with a warning: results are never lost to metadata. Turn it
off with `--no-run-context` or `TESTLOOKUP_RUN_CONTEXT=0`.

`--environment` labels the run (two uploads with `--environment staging` and
`--environment prod` show `environment staging → prod` as drift), and `--no-ai`
uploads without the AI analysis — a CI job that wants no AI cost.

## Backend error request IDs

HTTP failures include `[request_id=<id>]` in stderr when the response carries a
valid `X-Request-ID`. The ID accepts 1–128 ASCII letters, digits or `._:-`.
Malformed, duplicate and missing headers add no metadata. After authentication
or shedding retries, the final response supplies the failure's ID. A connection
failure without a response has no backend ID.

Successful response bodies and exit codes stay compatible. `doctor --output
json` adds an optional `request_id` to a failed check. Failed or uncertain upload
output can also carry this optional field beside its original task/run receipt.
An upload poll timeout identifies its most recent HTTP poll response when that
response provided a valid ID. This ID identifies the status request, and the
task/run IDs identify the asynchronous processing.

Give support the request ID, approximate time and operation. The reference OTLP
log exporter stores its SHA-256 ASCII digest as `request_id` metadata. Compute
that digest locally and filter it within the selected service, environment and
time range in [Loki](../docs/operations/log-storage.md); retain the existing site
and installation boundaries. Request IDs are diagnostic metadata and confer no
permissions.

## Further reading

- [CLI, SDKs and MCP server](../user-guide/cli-sdk-mcp.md): choosing between the CLI, the reporter SDKs and the MCP server
- [Getting results in](../user-guide/getting-results-in.md#3-cli): the CLI in CI pipelines

## Tests

```bash
python -m pytest cli/tests    # from the repository root
```
