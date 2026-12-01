# Agent cookbook

Recipes for driving TestLookup from an AI agent — Claude Code, Claude Desktop, Cursor, or any MCP-capable client — through the [MCP server](cli-sdk-mcp.md#the-mcp-server). The server's tools cover the read path (runs, failures, flakiness, release gates), the **write path** — an agent can complete a triage loop end-to-end: investigate a failure, correct a wrong AI classification, propose a quarantine, file the Jira ticket, and re-route the failure to the right engineer — the **Investigator agent** (start and poll shadow-mode investigations), and the **fix-outcome learning loop** (`record_fix_outcome`) that lets a coding agent's merged fix teach the classifier. The complete list of tools, resources and prompts is in [mcp/README.md](../mcp/README.md).

Everything here is **local-first**: the MCP server talks to *your* TestLookup backend on *your* network. Your test data never leaves your infrastructure — the recipes work fully offline against a default `AI_OFFLINE_MODE=true` deployment with no LLM configured at all (the agent on your side does the reasoning; TestLookup supplies the data and the actions).

## Connecting your agent

The server lives in the repo's `mcp/` directory and supports two transports:

- **stdio** — the client launches `python mcp/server.py` as a subprocess. Use for desktop clients and IDEs on the same machine.
- **SSE** — `python mcp/server.py --transport sse` listens on port **8002** (`https://your-host/sse` behind the ingress). Use for networked agents and CI. Each client must attach its own TestLookup bearer token.

Stdio authenticates to the backend as the user in `TESTLOOKUP_USERNAME` / `TESTLOOKUP_PASSWORD` (JWT auto-login, transparent re-auth on expiry). Network SSE has no configured service identity: each client supplies its own access token. **Create a dedicated user for each agent** and give it exactly the role its job needs — see [Security model](#security-model-rbac-and-audit) below.

### Claude Code

Add to your project's `.mcp.json` (or run `claude mcp add`):

```json
{
  "mcpServers": {
    "testlookup": {
      "command": "python",
      "args": ["/absolute/path/to/testlookup/mcp/server.py"],
      "env": {
        "TESTLOOKUP_API_URL": "http://localhost:8000",
        "TESTLOOKUP_USERNAME": "agent-bot",
        "TESTLOOKUP_PASSWORD": "<agent-bot password>"
      }
    }
  }
}
```

### Claude Desktop

Same block under `mcpServers` in `claude_desktop_config.json` (**Settings → Developer → Edit Config**).

### Cursor

Same block in `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global).

### Networked / CI agents (SSE)

```json
{
  "mcpServers": {
    "testlookup": {
      "url": "https://your-host/sse",
      "headers": { "Authorization": "Bearer ${TESTLOOKUP_ACCESS_TOKEN}" }
    }
  }
}
```

The access token is configured per SSE client and must be sent on both `/sse` and `/messages/`. Reconnect after rotating it. The server refuses an absent, expired, revoked, or cross-session token.

| Variable | Default | Purpose |
|---|---|---|
| `TESTLOOKUP_API_URL` | `http://localhost:8000` | Backend URL |
| `TESTLOOKUP_USERNAME` / `TESTLOOKUP_PASSWORD` | — | Local stdio login only |
| `TESTLOOKUP_REQUEST_TIMEOUT` | `120.0` | HTTP timeout (seconds) |

## Security model: RBAC and audit

The MCP server holds **no privileges of its own** — every tool call becomes a REST call authenticated as the stdio user or the network caller's bearer token, and the backend enforces role and project membership server-side exactly as it does for the web UI:

- Quarantine writes (propose / approve / reject / release / promote) require **QA_LEAD+**; direct defect submission in TestLookup requires **QA_ENGINEER+**; reassignment requires **QA_LEAD/ADMIN on the failure's project**. An agent logged in as a VIEWER simply gets a 403 — the tools surface the backend's verdict rather than working around it.
- Every write lands in the audit trail under the agent's user id (quarantine transitions write settings-audit entries; corrections write `ai_feedback` rows; defects record their creator), so "what did the agent do last night?" is answerable from **Settings → Audit**.
- Humans stay in the loop by design: `propose_quarantine` files a *proposal* for QA Lead review (it cannot quarantine directly), `create_defect` is always read-only and hands off to the authenticated TestLookup creation form, and `promote_ready_quarantines` defaults to a dry-run.

Modern and legacy MCP clients receive the same normal `pending_human_review` result from `create_defect`; neither receives a server-initiated prompt. Even if a client can synthesize an acceptance, TestLookup ignores it because only the signed-in application's **Create Jira issue** submission can reach Jira or a defect webhook.

---

## Recipe 1 — Triage the latest run

> **Prompt:** "Last night's CI run for *payments-service* is red. Triage it: what actually broke, what's just flaky, and who should look at each real failure?"

**What fires:**

1. `list_projects` → resolve the project id.
2. `list_test_runs` → find the latest run.
3. `get_run_intelligence` — AI summary, clusters, risk score in one call.
4. `get_failure_clusters` — group the failures by root cause.
5. `get_flaky_tests` / `list_quarantine_requests` — separate known-flaky from real.
6. For each real failure: `get_assignment_options` → `assign_failure` to route it to the suite owner or the engineer you name.

**Outcome:** a cluster-by-cluster verdict ("1 product bug, 2 infra failures, 3 known-flaky") and the real failures sitting in the right people's [Inboxes](../frontend/src/content/guide/inbox.md).

## Recipe 2 — Investigate a cluster and correct a bad classification

> **Prompt:** "Dig into the `ConnectionResetError` cluster in run #482. The AI labelled it INFRASTRUCTURE but I think the new connection-pool change is a product bug — verify and fix the classification."

**What fires:**

1. `get_failure_clusters` / `get_deep_findings` on the run — the cluster's representative errors.
2. `get_test_case` (with `include_steps=True`) — the exact failing assertion and stack trace.
3. `trigger_ai_analysis` — fresh root-cause pass if the evidence is stale.
4. `correct_classification(project_id, fingerprint, corrected_category="PRODUCT_BUG", comment=...)` — overrides the verdict.

**Outcome:** the analysis row now says PRODUCT_BUG, the stale verdict is evicted from the analysis cache so similar failures aren't mislabelled, and the correction is stored as a human label for the ML classifier's next training run, nightly or **Train now** ([how the ML classifier learns](ai-features.md#how-the-ml-classifier-learns)).

## Recipe 3 — Quarantine a flaky test and file the Jira ticket

> **Prompt:** "`test_checkout_retries` has flipped 6 times this week. Propose it for quarantine with the flip history as rationale, and file a Jira bug so it doesn't get lost."

**What fires:**

1. `get_flaky_tests` / `get_test_step_flips` — gather the flip evidence.
2. `propose_quarantine(project_id, fingerprint, reason="flipped 6x over 40 runs this week, step 'submit order' is the flicker point")` — files a **proposal**; the test stays in rotation until a QA Lead approves.
3. `approve_quarantine(request_id)` — *if* your agent user is a QA Lead and you tell it to approve; otherwise the proposal waits in the [review queue](flaky-tests.md#the-quarantine-workflow).
4. `create_defect(project_id, fingerprint=..., dry_run=True)` — shows you the prefilled Jira summary/description and whether an open ticket already exists (dedup).
5. `create_defect(..., dry_run=False)` — returns `pending_human_review`, the normalized proposal, and a TestLookup locator; it still sends no Jira or webhook write.
6. Sign in to TestLookup from that locator, open **Create Jira issue**, compare the fresh application preview, and submit there. The application applies deduplication, so it may add a recurrence comment instead of filing a duplicate.

**Outcome:** the test is out of your release signal (once approved), and a person can create a deduplicated Jira ticket through TestLookup's normal reviewed flow. MCP cannot file it unattended, and client prompt acceptance is never approval.

## Recipe 4 — Release-readiness Q&A before a deploy

> **Prompt:** "We want to release 2.9.0 at 3pm. Is run #519 safe? If it's a conditional go, what exactly is the condition — and is anything in the failure list quarantined?"

**What fires:**

1. `check_run_release_readiness(run_id)` — GO / CONDITIONAL_GO / NO_GO with risk score and blocking issues.
2. `check_release_readiness(project_id)` — the wider project-window rollup.
3. `get_decision_trail(run_id)` — *why* the AI reached each verdict, engine by engine.
4. The `testlookup://projects/{id}/quarantine-manifest` resource — which failures are quarantine-excused.
5. `get_dashboard_metrics` / `get_test_trends` — trend context ("worse than yesterday?").

**Outcome:** a sourced go/no-go answer you can paste into the release channel — this recipe is read-only by design. See [Release gates](release-gates.md) for how the verdict is computed.

## Recipe 5 — Weekly flaky-debt review

> **Prompt:** "It's Friday. Review our flaky debt: what's quarantined and stale past its SLA, what's ready to come back, and release the ones that have proven themselves. Then make sure quarantine-lifecycle notifications are on."

**What fires:**

1. `get_quarantine_stats` + `list_quarantine_requests(live_only=True)` — the current debt, including `stale` (past the SLA) and `ready_to_promote` (hit the consecutive-pass threshold) flags.
2. The `testlookup://projects/{id}/quarantine-manifest` resource — the same lifecycle flags as CI sees them.
3. `promote_ready_quarantines(project_id, dry_run=True)` — lists the promotion candidates with their pass streaks. **Review this with the human.**
4. `promote_ready_quarantines(project_id, dry_run=False)` — releases them (max 10 per call, each reported individually); or `release_quarantine(request_id, reason)` for hand-picked ones.
5. For stale entries: `list_defects`, then use the `create_defect` review handoff and submit in TestLookup to make sure each has an owner and a ticket.
6. `get_transition_policy` → `set_transition_policy(project_id, enabled_events=[..., "test.quarantine_stale", "test.ready_to_unquarantine"])` — so next week's review starts from notifications instead of a manual sweep.

**Outcome:** recovered tests back in rotation, stale quarantines escalated with tickets, and the team subscribed to the lifecycle events that keep the debt visible. Background: [Quarantine policy and CI gating](flaky-tests.md).

## Recipe 6 — Investigate a regression end-to-end

> **Prompt:** "Run #612 went red after the 14:20 deploy. Run the Investigator on it, tell me what it concludes, and act on the verdict — but show me before you change anything."

**What fires:**

1. `start_investigation(run_id)` — launches the shadow-mode hypothesis-loop Investigator. The tool's failure modes are answers, not errors: a **409** means one is already running (its id is in the detail — poll that instead), a **403** means the project's agent policy has the Investigator disabled (a QA Lead can enable it), a **429** means today's investigation budget is spent.
2. Poll `get_investigation(investigation_id)` until the status is terminal — you get the five hypothesis boards (infra / commit onset / environment drift / known-flaky / regression) filling in with confidence scores and evidence as they are weighed.
3. Read the verdict: `primary_cause`, `confidence`, a narrative, and `recommended_actions`. The `testlookup://runs/{run_id}/investigation` resource carries the same detail as passive context for follow-up questions.
4. **The Investigator never acts — you do**, via the existing write tools, with the human confirming:
   - verdict `known_flaky` → `propose_quarantine` with the investigation's evidence as the reason;
   - verdict `regression` → `create_defect(..., dry_run=True)` for the preview, then request the review handoff and let the human submit in TestLookup before assigning the failure;
   - verdict `infra`/`environment` → `correct_classification` on any failure the fast path mislabelled as a product bug.
5. `list_investigations(project_id)` — the project's recent investigations, for "did we already investigate this yesterday?" checks (the full governance ledger lives in the UI's agent pages).

**Outcome:** a budgeted, auditable diagnosis (every investigation is logged in the agent-runs ledger with its prompt versions and spend) and human-approved actions taken on it — the agent boundary stays exactly at the shadow line.

## Recipe 7 — Fix a flaky test and close the loop

> **Prompt:** "Use the `fix_this_flaky_test` prompt for fingerprint `a1b2c3d4e5f60718` in *payments-service* — I want it actually fixed, not parked."

This is the packaged **`fix_this_flaky_test` prompt** (pass `project_id` + `fingerprint`); it walks any MCP agent through the whole loop, or you can drive the phases yourself:

1. **Evidence:** `get_flaky_tests` → `get_test_case(include_steps=True)` on a failing occurrence → `get_test_step_flips` (the flickering step is usually the bug). If a recent red run exists, `start_investigation` → `get_investigation` for the hypothesis-weighed verdict.
2. **History:** `list_quarantine_requests` + `get_defects` — earlier quarantines or a "resolved" ticket that recurred mean the previous diagnosis didn't hold.
3. **Containment:** `propose_quarantine` with the flip evidence (a proposal for QA Lead review — the test stays in rotation until approved), unless it's already quarantined.
4. **The actual fix (your coding agent's job, outside TestLookup):** reproduce in a loop, fix the root cause — await/poll over sleeps, isolate shared state, pin nondeterministic inputs; no blind retries — and merge through normal review.
5. **Close the loop:** once merged and verified green, `record_fix_outcome(project_id, fingerprint, outcome="fixed", reference="org/repo#734")`. If the fix didn't hold, record `not_fixed` or `reverted` — the negative signal is just as valuable. The outcome lands as an `ai_feedback` row (source `fix_outcome`) that the [feedback label system](../architecture/AI_EVALUATION.md) buckets as **human_indirect**: it informs the next classifier training cycle but never outranks an explicit human correction.
6. If the diagnosis category itself was wrong, also `correct_classification`; when the test has proven stable, `release_quarantine` (or let pass-streak promotion return it).

**Outcome:** the test is genuinely fixed, the quarantine debt shrinks instead of growing, and the classifier learned from a verified real-world outcome — the fix loop feeds the triage loop.

---

## Tips

- **Start every session with `health_check`** — it verifies connectivity and reports per-dependency backend health.
- **Fingerprints are the lingua franca.** Failure, flaky, and quarantine tools all identify tests by the stable fingerprint (`sha256(class::test)[:16]`) shown in their output — pass it between tools verbatim.
- **Prefer dry runs in prompts.** Phrasing like "show me what you *would* release" maps onto the tools' `dry_run` parameters and keeps the human-approval step meaningful.
- **Write-tool results are structured.** Failures come back as `{ok: false, status_code, detail}` with the backend's real reason (role missing, state conflict, validation) — an agent can read `detail` and tell you exactly what it wasn't allowed to do.
