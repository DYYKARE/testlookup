from __future__ import annotations
import asyncio
import hmac
import inspect

from collections.abc import Sequence
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.deps import get_current_user_or_api_key, require_development_environment
from app.routers import (
    agent_configs,
    agent_investigations,
    agent_invoke,
    agent_actions,
    agent_principals,
    agent_memory,
    agents,
    ai_evaluation,
    ai_history,
    admin_dlq,
    admin_maintenance,
    admin_storage,
    analysis_report,
    activity,
    analyze,
    analytics,
    analytics_chart_rows,
    analytics_coverage_map,
    analytics_failure_groups,
    analytics_heatmap,
    analytics_test_scatter,
    analytics_trend_summary,
    api_keys,
    app_settings,
    audit_dashboard,
    auth,
    chat,
    classification_hints,
    commit_attribution,
    compliance_packs,
    deep_investigation,
    debug,
    decision_trail,
    defect_jira,
    digests,
    duplicates,
    execution_metrics,
    execution_metrics_export,
    feature_flags as feature_flags_router,
    feedback,
    fixer,
    flaky_quarantine,
    github_integration,
    github_app,
    scim_groups_admin,
    secret_providers,
    gitlab_integration,
    identity_events,
    ingest,
    integration_health,
    integrations,
    knowledge_sources,
    live,
    llm_cost_budget as llm_cost_budget_router,
    metrics,
    mfa,
    ml_training,
    my_failures,
    notifications,
    onboarding,
    ownership,
    performance,
    project_data,
    project_data_download,
    projects,
    rag_generation,
    release_attribution_rules,
    release_gate_policies,
    release_readiness,
    releases,
    reports,
    retention,
    run_compare,
    run_intelligence,
    run_observability,
    runs,
    saved_views,
    scim,
    scoring,
    sdk,
    search,
    seed,
    shared_reports,
    sso,
    stream,
    subject_erasure,
    subject_erasure_requests,
    subject_rights,
    suites,
    summary_report,
    test_execution_reviews,
    reviews,
    test_health,
    test_management,
    timeline_notes,
    insights,
    me_permissions,
    run_cadences,
    users,
    value_metric_assumptions,
    value_metrics,
    webhooks,
    webhooks_outbound,
    workflows,
)
from app.routers.health import router as health_router
from app.routers.observability import router as observability_router
from starlette.responses import PlainTextResponse
from starlette.routing import request_response


PUBLIC_ROUTERS: Sequence[APIRouter] = (
    # EventSource cannot send Authorization. The only route on this router
    # redeems a short-lived, single-use invocation ticket issued by the
    # protected agent-invocation router.
    agent_invoke.stream_router,
    # W37 F-W30-6: a browser navigation cannot send Authorization either. The
    # only route on this router streams a large project export to disk after
    # redeeming a 60-second, single-use ticket bound to (job, user), issued by
    # project_data_download.router behind require_project_data_job_access; the
    # redeem re-checks that user's access before the first byte.
    project_data_download.public_router,
    auth.router,
    # MFA is public for the same reason auth is: /mfa/verify and the forced
    # enrollment path carry an interstitial MFA token, not an access token, so
    # the router-wide protected dependency would 401 them before the handler
    # ran. Each endpoint declares its own auth requirement.
    mfa.router,
    # Jira's resolution webhook: no user session, the HMAC signature is the
    # credential (routers/feedback.py). Registered before PROTECTED_ROUTERS,
    # so the literal path also wins over /feedback/{analysis_id}.
    feedback.jira_webhook_router,
    webhooks.router,
    stream.router,
    observability_router,
    health_router,
    sso.router,            # SSO/SAML — public endpoints (metadata, ACS, login-url, status)
    scim.router,           # SCIM 2.0 — bearer-token auth (not JWT)
    shared_reports.router,  # Public shared report views (token-based, ENT-03)
    sdk.router,             # Client SDK downloads (no auth required)
    # live.router has its own auth: the WebSocket authenticates via a
    # post-connect message, and POST /events/{run_id} resolves a project-scoped
    # API key inline (see routers/live.py). It cannot join PROTECTED_ROUTERS
    # because OAuth2PasswordBearer crashes on a WebSocket scope (no Request).
    #
    # It also mounts at /ws, OUTSIDE /api/v1 — which is where both
    # authorization ratchets stop looking. That is why re-audit H1 lived here
    # unnoticed. tests/test_architectural_authorization.py now scans this
    # prefix too; a new router mounted outside /api/v1 must satisfy it.
    live.router,
)

PROTECTED_ROUTERS: Sequence[APIRouter] = (
    admin_dlq.router,
    admin_maintenance.router,
    admin_storage.router,
    # W24 ADM-05: project export / import, BEFORE projects.router so the literal
    # ``POST /projects/import`` is matched before any ``/projects/{project_id}`` route.
    project_data.router,
    # W37 F-W30-6: the download-ticket POST (its download is in PUBLIC_ROUTERS).
    project_data_download.router,
    projects.router,
    # run_compare must be registered BEFORE runs.router because both share the
    # ``/api/v1/runs`` prefix and runs.router has ``GET /{run_id}`` which
    # otherwise swallows ``/compare`` and ``/compare/latest`` as a UUID path
    # param, yielding 422.
    run_compare.router,                # Tier 2 item 8: two-run compare
    runs.router,
    metrics.router,
    search.router,
    analyze.router,
    analytics.router,
    # Wave 3 (VIZ-205/206/207/208/506-BE): read routes under the same
    # ``/api/v1/analytics`` prefix, AFTER analytics.router so the literal
    # ``/chart-data/rows`` is registered after ``/chart-data``. No route under
    # this prefix has a path parameter, so nothing here can shadow another.
    analytics_heatmap.router,          # VIZ-205: GET /analytics/heatmap
    analytics_coverage_map.router,     # VIZ-206: GET /analytics/coverage-map
    analytics_failure_groups.router,   # VIZ-207: GET /analytics/failure-groups
    analytics_chart_rows.router,       # VIZ-208: GET /analytics/chart-data/rows
    analytics_test_scatter.router,     # VIZ-506-BE: GET /analytics/test-scatter
    # W08 TRND-06: GET /analytics/trend-summary (a literal; shadows nothing).
    analytics_trend_summary.router,
    # EXEC-03: GET /runs/{run_id}/timing, /analytics/execution/suite-history and
    # /analytics/execution-metrics. After runs.router and analytics.router; every
    # path ends in a literal, so it shadows nothing and nothing shadows it.
    execution_metrics.router,
    # EXEC-06: GET /runs/{run_id}/timing.csv and /analytics/execution-metrics.csv.
    # Literal last segments (``timing.csv`` is not ``timing``), so they shadow
    # nothing and nothing above shadows them.
    execution_metrics_export.runs_router,
    execution_metrics_export.analytics_router,
    # W39 STRAT-07: GET /runs/{run_id}/observability-timeline (the Timing tab's evidence card; read-only, fetches
    # nothing). A literal last segment after runs.router, so it shadows nothing and nothing above shadows it.
    run_observability.router,
    integrations.router,
    notifications.router,
    app_settings.router,
    # W04 AIC-05: GET /settings/ai/ml/status, POST /settings/ai/ml/retrain. Right
    # after app_settings.router; both paths end in literals under the literal
    # ``ai/ml`` segment, and app_settings has no ``/ai/{...}`` route to shadow them.
    ml_training.router,
    agents.router,
    # E1.2: AFTER agents.router, so /agents/{agent_id}/invoke is matched only
    # once every literal /agents/... route has had its chance.
    agent_invoke.router,
    agent_configs.router,              # E4.1: per-project agent configuration
    workflows.router,                  # E3.1: versioned project workflow definitions
    chat.router,
    feedback.router,
    feedback.lookup_router,            # US-2.4: fingerprint → analysis_id lookup (project-scoped)
    deep_investigation.router,
    release_readiness.router,
    releases.router,
    reports.router,
    run_intelligence.router,
    # W03 (AIH-02/03/05/06): /runs/{run_id}/ai-history[/diff|/export|/{version_id}],
    # /runs/{run_id}/tests/{test_id}/ai-history, /runs/{run_id}/previous and
    # /runs/{run_id}/ai-compare. AFTER run_intelligence.router; every path ends in
    # a literal or sits under the literal ``ai-history`` segment, so it shadows
    # nothing, and inside the router the literal /diff and /export are declared
    # before /{version_id}.
    ai_history.router,
    commit_attribution.router,       # Epic 8 US-8.1/US-8.2: commit range + suspect ranking
    scoring.router,
    onboarding.router,
    test_health.router,
    # BEFORE test_management: rag_generation owns the literal
    # ``/test-management/cases/stale``, and test_management_cases owns
    # ``/cases/{case_id}``. FastAPI matches in registration order, so with
    # test_management first the literal was unreachable — "stale" was parsed as
    # a UUID and every call 422'd. Guarded by
    # tests/test_architectural_route_shadowing.py.
    rag_generation.router,             # RAG grounded generation (RAG-7 through RAG-14)
    test_management.router,
    # W31 STRAT-12: a person's data export + its job reads, and the erasure. Every route also refuses an
    # API-key principal itself (require_signed_in_session) — the protected dependency only authenticates.
    subject_rights.router,
    subject_erasure.router,
    # W38 (W31 F-1): the erasure request + the admin queue. BEFORE users.router, or GET /api/v1/users/{user_id}
    # would parse the literal ``erasure-requests`` as a user id (route-shadowing guard).
    subject_erasure_requests.router,
    users.router,
    users.projects_router,
    me_permissions.router,          # Enterprise roles E00-S04: GET /api/v1/me/permissions
    api_keys.router,
    value_metrics.router,
    value_metric_assumptions.router,  # PMF US-12.1: per-project hours-saved assumptions
    retention.router,                 # PMF US-11.4: per-project retention policies + purge
    scim.token_router,              # SCIM token management (admin-only, JWT-protected)
    identity_events.router,          # Identity audit events (admin-only, JWT-protected)
    release_gate_policies.router,    # Release gate policy CRUD (ENT-02)
    release_attribution_rules.router,  # Attribution rules — ladder rung 3 (S3a)
    ownership.router,                # Service ownership rules (ENT-04)
    saved_views.router,              # Saved views (ENT-05)
    digests.router,                  # Digest subscriptions (ENT-05)
    integration_health.router,       # Integration health probes (OPS-01)
    audit_dashboard.router,          # Unified audit dashboard (OPS-04)
    activity.router,                 # Project activity ledger (epic ACT)
    ai_evaluation.router,            # AI evaluation dashboards (OPS-02)
    performance.router,              # Performance budgets & config (OPS-03)
    agent_memory.router,             # Unified agent memory & recall (P3)
    seed.router,                      # Dev-only seed data management
    ingest.router,                     # Unified test data ingestion (JSON batch + file upload)
    knowledge_sources.router,          # Knowledge source registry (RAG-1/2/3)
    feature_flags_router.router,       # Tier 0A: generic feature flag store (ADMIN)
    decision_trail.router,             # Tier 0B: AI decision audit trail per run
    llm_cost_budget_router.router,     # Tier 1 item 2: LLM cost budget + usage meter
    flaky_quarantine.router,           # Tier 1 item 3: flaky-test quarantine workflow
    flaky_quarantine.manifest_router,  # US-5.1: CI quarantine manifest (project-scoped)
    compliance_packs.router,           # Tier 1 item 4: release compliance export pack
    github_integration.router,         # Tier 1 item 5: GitHub Checks integration
    github_app.settings_router,        # W19 INT-06: the deployment's GitHub App (ADMIN)
    github_app.router,                 # W19 INT-06: install URL + setup callback
    secret_providers.router,           # W20 ADM-10: Vault reference provider status (ADMIN)
    scim_groups_admin.router,          # W20 ADM-09: SCIM groups -> project mappings (ADMIN)
    gitlab_integration.router,         # PMF Epic 3: GitLab MR notes + commit statuses
    webhooks_outbound.router,          # Tier 2 item 6: outbound webhook subscriptions
    suites.router,                     # Phase 3: TestSuite + CanonicalTestCase CRUD
    my_failures.router,                # 0080: per-user "My Failures" inbox of auto-assigned failures
    test_execution_reviews.router,     # 0081: per-TestCase human review transitions
    summary_report.router,             # Per-project consolidated summary report + PDF export
    analysis_report.router,            # PMF US-7.5: self-contained HTML analysis report download
    duplicates.router,                 # Phase 4: per-project duplicate authored-test-case review queue
    defect_jira.router,                # PMF US-6.1/6.3: one-click Jira defects (project-scoped)
    agent_investigations.router,       # AI-1/AI-3: Investigator + agent policies + agent-runs ledger
    agent_actions.router,               # Generic typed action proposal review ledger
    agent_principals.router,            # AI agents as governed principals (enterprise roles E01)
    reviews.router,                    # E8.2: human review gate for AI reports
    fixer.router,                      # AI-2: the Fixer — config + run + fix-attempts
    # W07 FAIL-10: /projects/{project_id}/classification-hints[/preview|/{hint_id}].
    # GET /preview and PATCH/DELETE /{hint_id} use different methods, so the
    # literal cannot be shadowed.
    classification_hints.router,
    # W08 TRND-04: /projects/{project_id}/timeline-notes[/{note_id}]. The
    # collection routes are GET/POST on the literal, the item routes PATCH/DELETE
    # on /{note_id}: nothing to shadow.
    timeline_notes.router,
    # W23a FAIL-11: /projects/{project_id}/insights (GET) and
    # /insights/{insight_id}/dismiss (POST): nothing to shadow.
    insights.router,
    # W23a TRND-03: /projects/{project_id}/run-cadences[/status|/{cadence_id}[/pause|/resume]].
    # GET /status is the only GET below the collection (no GET /{cadence_id}),
    # declared first in its module: nothing to shadow.
    run_cadences.router,
)


def _add_request_hardening(app: FastAPI) -> None:
    """starlette CVE-2026-54283 / CVE-2025-62727 guards, kept as defence in
    depth now that starlette (1.10) fixes both: see middleware/request_hardening.py.

    Registered FIRST in configure_middlewares on purpose (R-B45-T-3):
    ``add_middleware`` makes each new middleware the outermost, so these sit
    INSIDE Telemetry and CORS. A 413 is then logged and counted like any other
    response, and a browser receives it with CORS headers instead of seeing a
    CORS failure. The proxy trust boundary (install_proxy_boundary) stays
    outermost.
    """
    from app.middleware.request_hardening import (
        FormBodyLimitMiddleware,
        RangeHeaderStripMiddleware,
    )

    app.add_middleware(
        FormBodyLimitMiddleware,
        max_bytes=settings.FORM_URLENCODED_MAX_BYTES,
        path_limits={"/api/v1/sso/acs": settings.FORM_URLENCODED_ACS_MAX_BYTES},
    )
    app.add_middleware(RangeHeaderStripMiddleware)


def configure_middlewares(app: FastAPI) -> None:
    _add_request_hardening(app)  # innermost: inside Telemetry and CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type", "Authorization", "X-API-Key", "X-Webhook-Secret", "X-Request-ID",
            "Idempotency-Key",
        ],
        # E8.3: the two review headers must be exposed, or a browser cannot read
        # them and the SPA would show an AI report with no review state.
        # X-Request-ID: VIZ-210 -- a cross-origin client can quote it in an error.
        # X-Analytics-Meta: VIZ-204 -- the envelope of a list-shaped analytics
        # body (``/test-management/suites``), unreadable cross-origin otherwise.
        # ``ETag`` and ``X-Analytics-Cache`` are VIZ-209's: a browser cannot
        # read a response header the server does not expose, so without them
        # the SPA could never send ``If-None-Match`` (every revalidation would
        # be a full payload) and the cache header would be invisible exactly
        # where it is read. ``Retry-After`` -- the 429 and the 503
        # ``analytics_timeout`` -- is already here.
        expose_headers=["X-Refresh-Retry-Safe", "Retry-After", "X-TestLookup-AI-Generated", "X-TestLookup-Review-State", "X-Request-ID", "X-Analytics-Meta", "ETag", "X-Analytics-Cache", "Content-Disposition", "X-Total-Count", "Location", "X-Upload-Task-ID", "X-Upload-Run-ID"],
    )

    # Import locally so middleware setup stays close to other app wiring.
    from app.middleware.telemetry import TelemetryMiddleware
    from app.middleware.scim_request_limit import SCIMRequestBodyLimitMiddleware

    app.add_middleware(TelemetryMiddleware)
    app.add_middleware(SCIMRequestBodyLimitMiddleware)

    # NOTE: the proxy trust boundary is NOT installed here. It must be the
    # OUTERMOST middleware, and main.py registers more middleware after this
    # function returns. See install_proxy_boundary below.


def install_proxy_boundary(app: FastAPI) -> None:
    """Correct ``request.client.host`` before anything else reads it.

    Re-audit H2. Call this **last**, after every other middleware is
    registered: Starlette's ``add_middleware`` inserts at index 0, so the last
    one added is the outermost and the first to run. Everything downstream --
    the login/MFA rate limiter's bucket key, and every IP written for lockout
    and audit forensics -- reads ``request.client.host``, and each must see the
    real caller rather than the ingress.

    Getting the order wrong is silent: the header is still honoured for the
    endpoints, so only the middleware registered outside this one keeps
    reporting the proxy. That is exactly what happened -- ``rate_limit_auth``
    is registered in main.py after ``configure_middlewares``, so the single
    loudest consequence in H2 was still unfixed while the setting looked live.

    It lives in the app rather than in ``gunicorn_conf.py`` because gunicorn
    validates ``forwarded_allow_ips`` while building its Config from the
    environment, before any config file runs: gunicorn <=23 rejected every CIDR,
    and 24.1+ still rejects one with host bits set. This is the same uvicorn
    middleware that setting would have configured, minus the validator.

    Empty means trust nothing, so an undeclared topology never starts believing
    a header any client can set.
    """
    if not settings.TRUSTED_PROXY_IPS.strip():
        return

    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    app.add_middleware(
        ProxyHeadersMiddleware, trusted_hosts=settings.TRUSTED_PROXY_IPS
    )


def configure_metrics(app: FastAPI) -> None:
    if not settings.METRICS_ENABLED:
        return

    from prometheus_fastapi_instrumentator import Instrumentator

    from app.middleware.journey_sli import JourneySLIMiddleware

    if settings.OBSERVABILITY_INSTALLATION:
        app.add_middleware(JourneySLIMiddleware)

    Instrumentator(
        should_group_status_codes=True,
        should_ignore_untemplated=True,
        excluded_handlers=["/metrics", "/health/live", "/health/ready"],
    ).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
    # W17b ADM-06: budgeted routes are also timed in-app (Settings > Performance reads them back
    # without a Prometheus server). Cheap: one dict lookup per request, nothing for other routes.
    from app.services.observed_performance import ObservedLatencyMiddleware

    app.add_middleware(ObservedLatencyMiddleware)

    # Refresh durable operational signals on each scrape, never from a timer
    # that can go stale while the scheduler is the sick component.
    _install_celery_queue_depth_collector(app)


def register_routers(app: FastAPI) -> None:
    for router in PUBLIC_ROUTERS:
        app.include_router(router)

    # CLI-5: Accept both JWT and API key auth on protected routes
    protected_deps = [Depends(get_current_user_or_api_key)]
    for router in PROTECTED_ROUTERS:
        app.include_router(router, dependencies=protected_deps)

    # The debug router files synthetic results into a project: development only.
    # Its environment gate runs BEFORE authentication, so staging and production
    # answer 404 to every caller, signed in or not. It stays mounted (rather than
    # left out outside development) so the authorization scans in
    # tests/test_architectural_authorization.py still read its route.
    app.include_router(
        debug.router,
        prefix="/api/v1/debug",
        tags=["Debug"],
        dependencies=[Depends(require_development_environment), *protected_deps],
    )


async def _refresh_celery_queue_depths() -> bool:
    """Read pending task counts straight off the Redis broker.

    Logical Redis queues may span several priority lists; sum every bin.
    Metrics collection must preserve the scrape and application availability.
    A failed read preserves the last depth and clears only that queue's
    observation timestamp. Unreturned reads leave timestamps to age out.
    """
    try:
        import time

        from app.core.metrics import celery_queue_depth_observed_timestamp_seconds, celery_queue_length
        from app.services.celery_queue_metrics import read_celery_queue_depths

        depths = await read_celery_queue_depths()
        observed_at = time.time()
        for name, depth in depths.items():
            if depth is not None:
                celery_queue_length.labels(queue_name=name).set(float(depth))
                celery_queue_depth_observed_timestamp_seconds.labels(queue_name=name).set(observed_at)
            else:
                celery_queue_depth_observed_timestamp_seconds.labels(queue_name=name).set(0)
        return all(depth is not None for depth in depths.values())
    except Exception as exc:  # noqa: BLE001
        import structlog

        structlog.get_logger(__name__).debug(
            "celery_queue_depth_collection_failed", error_type=type(exc).__name__
        )
        return False


def _load_metrics_token() -> bytes:
    """Load a mounted credential once, including Kubernetes projected files."""
    if not settings.METRICS_TOKEN_FILE:
        return settings.METRICS_TOKEN.encode("utf-8")
    path = Path(settings.METRICS_TOKEN_FILE)
    try:
        if not path.is_file():
            raise OSError
        with path.open("rb") as handle:
            data = handle.read(4097)
    except (OSError, ValueError):
        raise RuntimeError("The configured metrics credential file cannot be read") from None
    token = data.strip()
    if len(data) > 4096 or not token or any(not 33 <= byte <= 126 for byte in token):
        raise RuntimeError("The configured metrics credential file must contain one nonempty ASCII token")
    return token


def _metrics_scrape_refusal(request, expected: bytes):
    """Check bearer authentication before running any metrics collectors."""
    if not expected:
        return None
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and hmac.compare_digest(
        presented.strip().encode("utf-8"), expected
    ):
        return None
    return PlainTextResponse(
        "The metrics scrape requires Authorization: Bearer <token>\n",
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _install_celery_queue_depth_collector(app) -> None:
    """Authorize the scrape, then refresh operational metrics."""
    expected = _load_metrics_token()
    for route in app.routes:
        if getattr(route, "path", None) != "/metrics":
            continue
        original = route.endpoint

        async def _endpoint(*args, __orig=original, **kwargs):
            # A refused scrape must not cost a Redis round trip: answer it
            # before refreshing anything.
            request = args[0] if args else kwargs.get("request")
            refusal = _metrics_scrape_refusal(request, expected) if request is not None else None
            if refusal is not None:
                return refusal
            from app.services.agent_operational_metrics import (
                refresh_agent_operational_metrics,
            )
            from app.services.digest_operational_metrics import refresh_digest_operational_metrics
            from app.services.downstream_operational_metrics import (
                refresh_downstream_operational_metrics,
            )
            from app.services.journey_sli_metrics import refresh_journey_cohort_metrics, render_journey_cohort_metrics
            from app.services.metric_collection import collect_bounded
            from app.services.nightly_job_observation import refresh_nightly_job_metrics
            from app.services.pipeline_event_operational_metrics import refresh_pipeline_event_operational_metrics
            from app.services.redis_resource_metrics import refresh_redis_resource_metrics

            collectors = {
                "queues": _refresh_celery_queue_depths,
                "agents": refresh_agent_operational_metrics,
                "downstream": refresh_downstream_operational_metrics,
                "redis": refresh_redis_resource_metrics,
                "nightly": refresh_nightly_job_metrics,
                "digests": refresh_digest_operational_metrics,
                "pipeline_events": refresh_pipeline_event_operational_metrics,
            }
            if settings.OBSERVABILITY_INSTALLATION:
                collectors["journeys"] = refresh_journey_cohort_metrics
            collected = await asyncio.gather(*(collect_bounded(name, refresh) for name, refresh in collectors.items()))
            result = __orig(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            if dict(zip(collectors, collected)).get("journeys"):
                # Append one immutable snapshot from the process serving this
                # scrape. Multiprocess gauges could merge outcomes from two
                # readers of the same changing rows into a false denominator.
                result.body += render_journey_cohort_metrics()
                result.headers["Content-Length"] = str(len(result.body))
            return result

        route.endpoint = _endpoint
        route.app = request_response(_endpoint)
        return
