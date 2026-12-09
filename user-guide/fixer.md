# The Fixer — validated flaky-test fixes

The Fixer is a scheduled, budgeted agent that picks your flakiest quarantined
tests, generates a **test-code-only** candidate fix, **validates it by rerunning
the test in a sandbox**, and — only in *suggest* mode — opens a **draft PR**.
It is the air-gapped answer to hosted "auto-fix flaky test" features: nothing is
surfaced unless it was actually validated.

## The one rule

**Zero unvalidated fixes are ever surfaced.** With no runner configured the
Fixer can only run shadow diagnostics; an `error` (infra trouble) is not the
same as a `failed` validation, and **neither opens a PR**. A PR is opened only
from a `validated` result in suggest mode.

## Modes (agent policy `fixer`)

| mode | what it does |
|------|--------------|
| **shadow** (default) | select → diagnose → generate → validate, ledger only, **no PR** |
| **suggest** | shadow + open a **draft** PR for validated fixes |
| **act** | reserved — rejected at the policy layer (the Fixer never merges) |

## Config

`GET/PUT /api/v1/projects/{project_id}/fixer/config` (PUT requires QA Lead):

```json
{
  "enabled": false,
  "mode": "shadow",
  "runner": {"type": "none", "runner_image": null, "command_template": null, "workflow_ref": null},
  "test_globs": ["tests/**", "**/*.spec.*", "**/*.test.*"],
  "budgets": {"max_tests_per_run": 3, "max_attempts_per_test": 2, "validation_reruns": 5, "max_concurrent_open_prs": 2},
  "schedule": "off"
}
```

- **test_globs** — a generated diff may touch ONLY these paths. Anything else is
  rejected structurally *before* any code runs (`rejected_globs`). A diff must
  also be plain text changes: one that renames, copies or changes the mode of a
  file, carries a binary section, creates a symbolic link, or whose file headers
  disagree with each other is rejected the same way, whatever paths it names.
- **budgets** — `validation_reruns` (M) is the number of sandbox reruns; a fix is
  validated only if **all M pass**. `max_concurrent_open_prs` caps how many
  fixer PRs stay open at once.
- **schedule** — `daily` / `weekly` / `off`. Runs also start manually via
  `POST /api/v1/projects/{project_id}/fixer/run`.

## Runners

| type | where it runs | notes |
|------|---------------|-------|
| `none` (default) | — | always errors "no runner configured"; never opens a PR |
| `docker` | the worker | acquire a connection-pinned GitHub archive at the ref, apply the patch, and run each of M attempts in a new ephemeral container before destroying the workspace. CPU/memory/time limits, `--network=none` by default, non-root user, all capabilities dropped, no new privileges, read-only root filesystem (the workspace at `/work` and a `/tmp` tmpfs are writable), and no secret/DB mounts |
| `workflow_dispatch` | GitHub Actions | dispatches a reference workflow on the default branch and polls the run conclusion. The workflow does not receive the patch, so this reruns the test **without** the fix: the attempt is recorded as an error with the reason "baseline only ... fix merit unknown", and no pull request is opened. Use `docker` to have the patch itself run |

For `docker`, set `runner_image` (e.g. `python:3.11`) and `command_template`
(e.g. `pytest -x {test_selector}`). The selector is passed as a single argv
element — never interpolated into a shell string.

Network repositories are acquired from the GitHub or GitHub Enterprise tarball
API. Every request and redirect uses the GitHub integration's connection-pinned
egress checks. The integration credential is sent only to the configured origin
over HTTPS; it is not forwarded to cross-origin archive redirects, and HTTPS
downgrades are refused.

Downloaded archives have compressed-download, total-decoded, entry-count, and
stored-file-size limits. Extraction accepts one repository root containing only
regular files, directories, and symlinks that remain inside that root. It rejects
path traversal, duplicate or colliding paths, sparse files, hard links, special
devices, embedded `.git` metadata, and oversized extended metadata before the
workspace is used.

Because network workspaces are archive snapshots, they contain no Git metadata
or repository history. Validation commands must not depend on `.git`, branches,
tags, prior commits, or other history. Local fixture repositories may still use
local Git, with all network Git protocols disabled.

For `workflow_dispatch`, add the reference workflow at
[`reference/testlookup-fixer-validate.yml`](reference/testlookup-fixer-validate.yml)
to `.github/workflows/` and set `runner.workflow_ref` to its filename.

## Attempts & outcomes

Every candidate produces a `fix_attempts` row you can poll at
`GET /api/v1/projects/{project_id}/fixer/attempts`; a single attempt (with the
patch + validation log digest + ledger link) is at
`GET /api/v1/fixer/attempts/{attempt_id}`. Statuses:

`selected → diagnosing → generating → validating →`
`validated | rejected_globs | failed_validation | pr_opened | error | skipped_budget`

Merged/closed states of fixer PRs are polled on a beat and fed back into the
learning loop (`record_fix_outcome`: merged → `fixed`, closed-unmerged →
`not_fixed`), the same signal a human fix produces.

## Offline

`AI_OFFLINE_MODE` (the default) is a hard gate: no fix is generated, no PR is
opened, and the run records honestly that it did nothing.
