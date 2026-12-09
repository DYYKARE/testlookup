"""
TestLookup — MCP Server
==========================

Exposes tools, resources, and prompt templates to MCP clients
(AI Desktop Clients, IDEs, CI pipelines).

Tool Domains:
  - Auth & Health (login, health_check)
  - Projects (list, get, create, metrics)
  - Runs & Test Cases (list, get, filter)
  - Run Intelligence (show, refresh, summary)
  - Deep Investigation (trigger, status, clusters, findings)
  - Global Search (keyword + entity-type filtering)
  - Reports (release readiness, share links)
  - Metrics & Analytics (dashboard, trends, flaky, categories, chart data)
  - AI Analysis (trigger root-cause analysis)
  # Tier 2 item 7 additions — enterprise surface parity
  - Decision Trail (explain why the AI made every stage + per-test decision)
  - Compliance Packs (signed audit ZIPs for regulated releases)
  - Flaky Quarantine (review queue, approve, reject — QA Lead workflow)
  - LLM Cost Budget (workspace overview, per-project usage + quota)
  - Defects (list by project with severity + Jira link)
  - Governance (release gate policies, saved views, digest subs,
                ownership rules, feature flags + status check)
  # PMF US-14.1 — write path (agents close the triage loop)
  - Quarantine writes (propose, release, bulk-promote ready tests)
  - Defect creation (one-click Jira / webhook with dry-run preview)
  - Classification corrections (feedback → training signal)
  - Failure assignment (reassign + valid-assignee lookup)
  - Notification policy (transition-policy get/set)
  # MCP-first agent workflows
  - Investigator agent (start/poll/list shadow-mode investigations)
  - Fix-outcome learning loop (record merged/reverted fix outcomes)
  # Architecture E8.4 — human review gate
  - Review queue (list AI reports awaiting review; read-only, no accept/reject)
  # W34 STRAT-11
  - Test management (authored test cases: list, get with steps + history; read-only)

Transport: stdio (default) or SSE
Auth:      stdio uses configured credentials; SSE requires each caller's bearer token

Usage:
    python server.py                    # stdio (Desktop Client)
    python server.py --transport sse    # SSE on port 8002

MCP Client config:
    {
      "mcpServers": {
        "testlookup": {
          "command": "python",
          "args": ["/path/to/mcp/server.py"],
          "env": {
            "TESTLOOKUP_API_URL": "http://localhost:8000",
            "TESTLOOKUP_USERNAME": "your-user",
            "TESTLOOKUP_PASSWORD": "your-pass"
          }
        }
      }
    }
"""

from __future__ import annotations

import sys
import os
from importlib.metadata import version as package_version

# Ensure mcp/ directory is on the path when run directly
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.mcpserver import MCPServer  # mcp 2 (W46): FastMCP was renamed MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

import client as api
from config import settings
from token_verifier import TestLookupTokenVerifier, build_auth_settings
from untrusted import MarkedTools
from untrusted import SERVER_INSTRUCTIONS as UNTRUSTED_CONTENT_INSTRUCTIONS
from tool_telemetry import ToolTelemetry

from tools import auth, projects, runs, metrics, analytics, analysis, release
from tools import intelligence, deep, search, reports
# Tier 2 item 7 — enterprise surface parity.
from tools import decision_trail, compliance_pack, quarantine, billing, defects, governance
# PMF US-14.1 — write-path tools so agents can close the triage loop.
from tools import assignments, feedback, notifications
# Investigator over MCP.
from tools import investigations
from tools import reviews
from tools import agent_actions
from tools import agents
from tools import activity
from tools import test_management
from resources import registry
from prompts import templates

# mcp 2 (W46) takes the SSE transport's security settings per run / per app, not at construction, and a call that
# omits them gets NO DNS-rebinding protection and no host / origin allowlist. Every SSE path in this server goes
# through ``sse_app()`` or ``run_sse()`` below, which always pass TRANSPORT_SECURITY.
SSE_HOST = "0.0.0.0"
TRANSPORT_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[
        value.strip()
        for value in settings.mcp_allowed_hosts.split(",")
        if value.strip()
    ],
    allowed_origins=[
        value.strip()
        for value in settings.mcp_allowed_origins.split(",")
        if value.strip()
    ],
)

mcp = MCPServer(
    name="TestLookup",
    # The initialize reply's serverInfo.version is required by the protocol. mcp 1 filled it with the SDK's version
    # when none was given; mcp 2 sends "" instead, so pass the same value explicitly (W46).
    version=package_version("mcp"),
    token_verifier=TestLookupTokenVerifier(),
    auth=build_auth_settings(),
    instructions=(
        "You are connected to TestLookup, a 360° software testing intelligence platform. "
        "You can query test quality metrics, investigate failures, check release readiness, "
        "view run intelligence with AI summaries, trigger deep analysis pipelines, "
        "search across all entities, and export reports. "
        "Start with `health_check` to verify connectivity, then `list_projects` to discover "
        "available projects. Use `get_run_intelligence` for AI-powered run analysis, "
        "`trigger_deep_analysis` for multi-agent investigation, and `global_search` "
        "to find anything in the system.\n\n"
        f"{UNTRUSTED_CONTENT_INSTRUCTIONS}\n\n"
        "Enterprise-QA surface (Tier 2 item 7): "
        "`get_decision_trail` explains *why* the AI made every pipeline decision for a run. "
        "`list_compliance_packs` and `generate_compliance_pack` manage audit ZIPs for "
        "regulated releases. `list_quarantine_requests`, `approve_quarantine`, and "
        "`reject_quarantine` drive the flaky-test review queue. `get_billing_overview` "
        "shows LLM spend against quotas. `list_defects` + `list_release_gate_policies` + "
        "`list_ownership_rules` expose the governance surface. `check_feature_flag` "
        "resolves a flag for the current caller.\n\n"
        "Write path (US-14.1) — complete the triage loop end-to-end: "
        "`propose_quarantine` files a proposal for QA Lead review (never a direct "
        "quarantine), `release_quarantine` ends one early, and "
        "`promote_ready_quarantines` (dry_run first!) bulk-releases tests that hit "
        "their pass streak. `create_defect` previews a Jira issue or webhook proposal for a "
        "failure signature — call it with dry_run=True and show the human the preview; "
        "MCP never submits it, and a non-preview call returns a "
        "TestLookup locator where a signed-in person can review and submit through the "
        "application's normal controls. `correct_classification` fixes a wrong AI verdict and feeds "
        "the training loop. `assign_failure` (+ `get_assignment_options`) re-routes a "
        "failure to the right engineer. `get_transition_policy` / "
        "`set_transition_policy` manage per-project notification events. All writes "
        "run under YOUR login's server-side RBAC and are audit-logged with that "
        "identity — prefer dry_run variants and confirm destructive actions with the "
        "user first.\n\n"
        "Investigator agent (AI-5): `start_investigation` launches the shadow-mode "
        "hypothesis-loop Investigator for a run (it diagnoses, never acts — 403/409/429 "
        "come back as structured, actionable results), `get_investigation` polls the "
        "detail (hypothesis boards + verdict), `list_investigations` shows a project's "
        "recent ones, and the `testlookup://runs/{run_id}/investigation` resource "
        "carries the latest investigation for a run. Close the learning loop with "
        "`record_fix_outcome` once a fix informed by a diagnosis merges (or is "
        "reverted) — it lands as a human-indirect training signal for the classifier. "
        "The `fix_this_flaky_test` prompt packages the whole flaky-fix workflow.\n\n"
        "Agents (E1.5): `list_agents` and `get_agent` show the agent catalog; "
        "`invoke_agent` runs one invocable agent on a stored test run (a SIDE EFFECT that "
        "spends the project AI budget, so confirm with the user first; reuse the returned "
        "idempotency_key to retry safely) and `get_agent_invocation` polls it.\n\n"
        "Human review (E8.4): AI reports are drafts until a person accepts them. "
        "Report tools end with `review_state` and the AI disclaimer; pass both on to "
        "the user and never present a `pending_review` or `unknown` report as settled. "
        "`list_pending_reviews` shows a project's open queue. Accepting or rejecting "
        "a review is deliberately not available through MCP.\n\n"
        "Agent actions (W15): `list_agent_actions` lists the typed proposals AI agents filed "
        "(`view` pending or decided) with each one's status and outcome. A QA lead approves, "
        "rejects or undoes each action in TestLookup; deciding an agent action is deliberately "
        "not available through MCP.\n\n"
        "Charts (VIZ-211): `get_chart_data` returns a metric over one or two dimensions "
        "exactly as the REST API and the UI's charts draw it, `meta` included. Unlike "
        "the other analytics tools it takes `release_id` and `suite_name`, so use it "
        "for any release- or suite-scoped number; for a long window group by `week` or "
        "pass `top_n`.\n\n"
        "Test management (W34, read-only): `list_managed_test_cases` lists a project's "
        "authored test cases (status, type, priority, suite, owner, automation and "
        "requirement filters; paged) and `get_managed_test_case` returns one with its "
        "steps and, on request, its version history. `list_test_cases` is different: "
        "it reads one run's executed results."
    ),
)


@mcp.custom_route("/health/live", methods=["GET"])
async def live(_request):  # noqa: ANN001
    """Process liveness; intentionally does not contact a dependency."""
    return JSONResponse({"status": "alive"})


@mcp.custom_route("/health/ready", methods=["GET"])
async def ready(_request):  # noqa: ANN001
    """Readiness follows the backend auth authority used by every handshake."""
    if await api.backend_ready():
        return JSONResponse({"status": "ready"})
    return JSONResponse({"status": "unready"}, status_code=503)

# ── Register Tools ────────────────────────────────────────────────────────────
# Tool modules register through ``MarkedTools``: every tool result then carries the
# untrusted-content statement even when the tool itself marks nothing (untrusted.finalize).
marked_tools = MarkedTools(mcp)
auth.register(marked_tools)
projects.register(marked_tools)
runs.register(marked_tools)
metrics.register(marked_tools)
analytics.register(marked_tools)
analysis.register(marked_tools)
release.register(marked_tools)
# New domains
intelligence.register(marked_tools)
deep.register(marked_tools)
search.register(marked_tools)
reports.register(marked_tools)
# Tier 2 item 7 — enterprise surface parity with the web UI.
decision_trail.register(marked_tools)   # Tier 0B — explain why the AI did X
compliance_pack.register(marked_tools)  # Tier 1-4 — audit ZIP lifecycle
quarantine.register(marked_tools)       # Tier 1-3 — flaky review queue
billing.register(marked_tools)          # Tier 1-2 — LLM cost budget
defects.register(marked_tools)          # defect list reads + one-click Jira create (US-14.1)
governance.register(marked_tools)       # policies, saved views, digests, ownership, flags
# PMF US-14.1 — write-path tools (agents close the triage loop).
feedback.register(marked_tools)         # correct_classification + record_fix_outcome → training signals
assignments.register(marked_tools)      # failure reassignment (my-failures inbox)
notifications.register(marked_tools)    # transition-notification policy get/set
# Investigator agent over MCP (shadow mode).
investigations.register(marked_tools)   # start/poll/list investigations
reviews.register(marked_tools)          # E8.4 review queue (read-only)
agent_actions.register(marked_tools)    # W15 agent-action queue (read-only)
agents.register(marked_tools)           # E1.5 agent catalog + single-agent invocations
activity.register(marked_tools)         # W18 DEV-04 project activity ledger (read-only)
test_management.register(marked_tools)  # W34 STRAT-11 authored test cases (read-only)

# ── Register Resources ────────────────────────────────────────────────────────
registry.register(mcp)

# ── Register Prompts ──────────────────────────────────────────────────────────
templates.register(mcp)

# The pinned SDK exposes one public middleware chain for stdio and SSE.
# Keep request-state/auth semantics and replace its raw diagnostic projection.
tool_observability = ToolTelemetry(settings)
tool_observability.install(mcp)


def sse_app():
    """The SSE ASGI app WITH this server's transport security (the tests and any embedding use this)."""
    app = mcp.sse_app(transport_security=TRANSPORT_SECURITY, host=SSE_HOST)
    if settings.otlp_logs_endpoint:
        from operational_logs import add_operational_logs

        app = add_operational_logs(app, settings.otlp_logs_endpoint, settings.telemetry_environment,
                                   own_provider=tool_observability.own_provider)
    return tool_observability.wrap_lifecycle(app)


def run_sse(port: int) -> None:
    """Serve SSE on ``SSE_HOST:port`` WITH this server's transport security (the image's CMD)."""
    from diagnostics import configure_diagnostic_logging

    configure_diagnostic_logging()
    if settings.otlp_logs_endpoint or settings.otlp_traces_endpoint or settings.otlp_metrics_endpoint:
        import uvicorn

        try:
            uvicorn.run(sse_app(), host=SSE_HOST, port=port, access_log=False, log_config=None)
        finally:
            tool_observability.shutdown()
    else:
        try:
            mcp.run(transport="sse", host=SSE_HOST, port=port, transport_security=TRANSPORT_SECURITY)
        finally:
            tool_observability.shutdown()


def run_stdio() -> None:
    from diagnostics import configure_diagnostic_logging

    configure_diagnostic_logging()
    try:
        mcp.run(transport="stdio")
    finally:
        tool_observability.shutdown()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="TestLookup MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8002,
        help="Port for SSE transport (default: 8002)",
    )
    args = parser.parse_args()

    if args.transport == "sse":
        run_sse(args.port)
    else:
        run_stdio()
