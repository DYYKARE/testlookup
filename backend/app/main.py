"""
TestLookup — FastAPI Application Entry Point
"""
import asyncio
from contextlib import asynccontextmanager
from typing import Any, Optional

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.backoff import NoBackoff
from redis.retry import Retry
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.bootstrap import (
    configure_metrics,
    configure_middlewares,
    install_proxy_boundary,
    register_routers,
)
from app.core.config import settings
from app.core.demo_mode import install_demo_mode
from app.core.request_path import routed_path
from app.middleware.commit_before_response import CommitBeforeResponseMiddleware
from app.middleware.request_hardening import (
    RequestBodyLimitMiddleware,
    ResponseSecurityHeadersMiddleware,
    StrictTransportSecurityMiddleware,
)
from app.core.http_client import close_http_client
from app.core.logging_config import configure_logging
from app.core.startup_gc import freeze_startup_heap
from app.core.analytics_errors import (
    AnalyticsQueryError,
    analytics_query_error_handler,
    http_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from app.db.mongo import close_mongo, ensure_indexes as ensure_mongo_indexes
from app.db.postgres import close_db, verify_server_connection_budget
from app.db.redis_client import close_redis

# ── Structured logging ────────────────────────────────────────
configure_logging()
logger = structlog.get_logger(__name__)

# ── Distributed tracing (OpenTelemetry) ──────────────────────
if settings.OTEL_ENABLED:
    from app.core.tracing import setup_tracing  # noqa: PLC0415

    setup_tracing(
        service_name=settings.OTEL_SERVICE_NAME,
        service_version=settings.APP_VERSION,
        environment=settings.APP_ENV,
        otlp_endpoint=settings.OTEL_EXPORTER_OTLP_ENDPOINT,
    )

# ── Prometheus metrics (initialise counters) ─────────────────
if settings.METRICS_ENABLED:
    from app.core.metrics import app_info  # noqa: PLC0415

    app_info.labels(
        version=settings.APP_VERSION,
        env=settings.APP_ENV,
        llm_provider=settings.LLM_PROVIDER,
    ).set(1)

# ── Rate limiter (login brute-force protection) ───────────────
#: How long one rate-limit call may wait for Redis, to connect and to answer.
#: slowapi's Redis client is synchronous, so this is time the event loop is
#: held: short, and one attempt (redis-py's own defaults are 5 s and retries).
RATE_LIMIT_REDIS_TIMEOUT_SECONDS = 0.5


def _rate_limit_storage_kwargs() -> dict[str, Any]:
    """Where the limiter counts: the ``Limiter`` arguments for shared storage, or none.

    With counters in process memory every worker of every pod counts alone, so
    "10 sign-ins a minute" was 10 x workers x pods. In production and staging
    the counters therefore live in Redis (``RATE_LIMIT_SHARED_STORAGE`` =
    "auto"; "on" and "off" force the choice). Development keeps them in
    memory: a local run and the unit tests have no Redis to wait for.

    ``in_memory_fallback_enabled``: when Redis cannot be reached slowapi marks
    the store dead, counts in memory with the same limits, and probes Redis
    again with a growing pause (1 s, 2 s, 4 s ...). A Redis outage therefore
    brings back the per-worker ceiling; it never turns the limit off.
    """
    mode = settings.RATE_LIMIT_SHARED_STORAGE
    shared = mode == "on" or (mode == "auto" and settings.APP_ENV in ("production", "staging"))
    if not shared:
        return {}
    return {
        "storage_uri": settings.REDIS_URL,
        "storage_options": {
            "socket_connect_timeout": RATE_LIMIT_REDIS_TIMEOUT_SECONDS,
            "socket_timeout": RATE_LIMIT_REDIS_TIMEOUT_SECONDS,
            "retry": Retry(NoBackoff(), 0),
        },
        "in_memory_fallback_enabled": True,
    }


def _build_limiter() -> Limiter:
    """The application's one limiter. A Redis URL it cannot use never stops startup."""
    kwargs = _rate_limit_storage_kwargs()
    if kwargs:
        try:
            return Limiter(key_func=get_remote_address, default_limits=[], **kwargs)
        except Exception as exc:  # noqa: BLE001 - an unsupported URL scheme, a missing driver
            # Never the URL itself: it can carry the Redis password.
            logger.warning(
                "rate_limit_shared_storage_unusable",
                error=type(exc).__name__,
                consequence="rate limits are counted per worker process",
                fix="check REDIS_URL, or set RATE_LIMIT_SHARED_STORAGE=off to silence this",
            )
    return Limiter(key_func=get_remote_address, default_limits=[])


limiter = _build_limiter()


async def _warn_about_refused_notification_destinations() -> None:
    """Log each configured Slack, Teams or SMTP destination offline mode refuses.

    Re-audit H10 (code review): at startup, rather than at the first
    notification that never arrives. Runs in the background because it
    resolves host names, and a slow resolver must not hold startup up.
    """
    try:
        from app.services.notification.egress import offline_destination_warnings

        for message in await offline_destination_warnings():
            logger.warning("offline_notification_destination_refused", message=message)
    except Exception as exc:  # noqa: BLE001 -- a diagnostic must never break startup
        logger.warning("offline_destination_check_failed", error=str(exc))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle hooks."""
    logger.info(
        "TestLookup starting",
        version=settings.APP_VERSION,
        env=settings.APP_ENV,
    )

    # AI_OFFLINE_MODE must cover model WEIGHTS, not just inference. ChromaDB's
    # default embedder fetches 79 MB from AWS S3 on first use; installed here so
    # a sealed deployment degrades instead of dialling out.
    try:
        from app.services.local_embedder_guard import install_offline_embedder_guard

        install_offline_embedder_guard()
    except Exception as exc:  # noqa: BLE001 — never block startup on the guard
        logger.warning("embedder_guard_install_failed", error_type=type(exc).__name__)

    # Validate production secrets — fail fast on misconfig (production AND staging)
    secret_warnings = settings.validate_production_secrets()
    for warning in secret_warnings:
        logger.warning("security_check_failed", message=warning)
    critical_warnings = settings.critical_security_failures()
    if critical_warnings:
        raise RuntimeError(
            f"Refusing to start in {settings.APP_ENV} with {len(critical_warnings)} critical "
            f"security issue(s): {'; '.join(critical_warnings)}"
        )

    # Development (the default when APP_ENV is unset) must not accept the
    # published placeholder secrets silently: name each one, and refuse to
    # start on a placeholder JWT_SECRET_KEY unless the operator opted in.
    for warning in settings.development_secret_warnings():
        logger.warning("insecure_development_secret", message=warning)
    development_refusal = settings.development_startup_refusal()
    if development_refusal:
        raise RuntimeError(development_refusal)

    # The graded configuration report: its counts in the log on every start,
    # and a refusal only when the operator asked for the strict baseline.
    from app.core import security_posture

    posture = security_posture.report(settings)
    logger.info("security_posture", baseline=posture["baseline"], **posture["summary"])
    refused = security_posture.strict_refusals(settings)
    if refused:
        raise RuntimeError(
            "Refusing to start: SECURITY_BASELINE=strict and "
            + "; ".join(f"{c.id}: {c.summary}" for c in refused)
        )

    if settings.APP_ENV == "production":
        capacity = await verify_server_connection_budget()
        logger.info("PostgreSQL fleet connection budget verified", **capacity)

    # Ensure MongoDB indexes exist — centralized spec lives in app/db/mongo.py
    # so new collections/lookups only need to be registered in one place.
    try:
        await ensure_mongo_indexes()
        logger.info("MongoDB indexes verified")
    except Exception as e:
        logger.warning("Failed to create MongoDB indexes", error=str(e))

    # Process source events once, then independently consume the ordered fan-out
    # stream in every API process so local WebSocket/SSE clients all see them.
    from app.streams.live_consumer import LiveEventStreamConsumer
    from app.streams.live_fanout import LiveFanoutSubscriber
    _consumer = LiveEventStreamConsumer()
    _fanout = LiveFanoutSubscriber()
    await _fanout.initialize()
    _consumer_task = asyncio.create_task(_consumer.run(), name="live-event-consumer")
    _fanout_task = asyncio.create_task(_fanout.run(), name="live-fanout-subscriber")
    _offline_check_task = asyncio.create_task(
        _warn_about_refused_notification_destinations(), name="offline-destination-check"
    )
    logger.info("Live event stream consumer started")

    # W17b ADM-06: slow-query capture on this process's engine + the flusher that adds this
    # process's latency and slow-query counts to Redis (Settings > Performance reads them).
    _perf_task = None
    if settings.METRICS_ENABLED:
        from app.db.postgres import get_engine
        from app.services.observed_performance import flush_loop, install_slow_query_hook

        install_slow_query_hook(get_engine().sync_engine)
        _perf_task = asyncio.create_task(flush_loop(), name="observed-performance-flush")

    # Last start-up step: freeze the import-time heap so full GC collections
    # stop re-walking ~700k long-lived objects (180-260 ms each, the p95 tail
    # of large analytics responses). Once per worker; see app/core/startup_gc.py.
    freeze_startup_heap()

    yield  # Application runs here

    # Shutdown consumer
    _consumer_task.cancel()
    _fanout_task.cancel()
    _offline_check_task.cancel()
    if _perf_task is not None:
        _perf_task.cancel()
    await asyncio.gather(
        _consumer_task, _fanout_task, _offline_check_task,
        *([_perf_task] if _perf_task is not None else []),
        return_exceptions=True,
    )
    logger.info("Live event stream consumer stopped")

    # Shutdown DB connections and pooled outbound HTTP client
    await close_db()
    await close_mongo()
    await close_redis()
    await close_http_client()
    logger.info("TestLookup shutdown complete")


# ── Application factory ───────────────────────────────────────
app = FastAPI(
    title="TestLookup",
    description="360° AI-Powered Software Testing Intelligence Platform",
    version=settings.APP_VERSION,
    # The API reference lives at /api-docs, not /docs.
    #
    # /docs belongs to the in-app user documentation (frontend DocsPage). The
    # ingress used to route /docs to this service, so Swagger UI shadowed it:
    # the sidebar's "Documentation" link worked (client-side routing never hits
    # the server) while any direct link, bookmark or refresh of /docs landed on
    # Swagger instead. A page you can only reach by not linking to it is not
    # reachable documentation.
    # API_DOCS_ENABLED=false turns the three reference routes off.
    # The two HTML pages are served by app/routers/api_docs.py (mounted below)
    # from assets shipped in the image. FastAPI's own pages load Swagger UI and
    # ReDoc from a public CDN, on the origin that holds the session tokens.
    docs_url=None,
    redoc_url=None,
    # Under the /api-docs prefix on purpose. The ingress routes /api/,
    # /webhooks/, /ws/, /health/ and /api-docs to this service (never /metrics);
    # everything else falls through to the SPA. A bare /openapi.json therefore
    # returned the frontend's HTML, so Swagger UI rendered its shell and could
    # never load the spec -- broken from outside the cluster for as long as the
    # rule has existed. Serving the spec under the same routed prefix as the UI
    # keeps the two together and reachable.
    openapi_url="/api-docs/openapi.json" if settings.API_DOCS_ENABLED else None,
    lifespan=lifespan,
)

if settings.API_DOCS_ENABLED:
    from app.routers import api_docs as _api_docs

    app.include_router(_api_docs.router)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
# SCIM routes keep their protocol envelope and every other route FastAPI's
# default; only endpoints marked ``@analytics_error_contract`` get the VIZ-210
# body ``{code, message, request_id, ...}``. Each handler falls through to the
# SCIM one (which falls through to FastAPI's) for an unmarked route.
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(AnalyticsQueryError, analytics_query_error_handler)


async def _vault_reference_error_handler(request, exc):  # W20 ADM-10: a malformed "vault:" reference in any secret field
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=400, content={"detail": str(exc)})


from app.services.secret_providers.vault import VaultReferenceError  # noqa: E402

app.add_exception_handler(VaultReferenceError, _vault_reference_error_handler)
# Last resort: a JSON body with the request id for analytics routes, Starlette's
# plain "Internal Server Error" everywhere else. Never a trace.
app.add_exception_handler(Exception, unhandled_exception_handler)
# Commit before the response is sent. Registered FIRST of all on purpose: the
# first middleware registered is the innermost, and this one has to run in the
# endpoint's own task. See app/middleware/commit_before_response.py.
app.add_middleware(CommitBeforeResponseMiddleware)
# The body-size limit for every content type. Registered BEFORE
# configure_middlewares on purpose: add_middleware makes each new middleware
# the outermost, so the first one registered is the innermost. Its 413 then
# passes through CORS and Telemetry like any other response.
app.add_middleware(
    RequestBodyLimitMiddleware,
    max_bytes=settings.REQUEST_BODY_MAX_BYTES,
    upload_max_bytes=settings.REQUEST_BODY_UPLOAD_MAX_BYTES,
)
configure_middlewares(app)
configure_metrics(app)
register_routers(app)


# ── Auth rate limits (P5-8: covers login + register) ────────────────────────
# Rate limit config: path → (production limit, error message)
_AUTH_RATE_LIMITS: dict[str, tuple[str, str]] = {
    "/api/v1/auth/login": (
        "10/minute",
        "Too many login attempts. Try again in a minute.",
    ),
    # Public demo sign-in (404 unless DEMO_MODE). It mints a session without a
    # password, so a script could otherwise fill the token tables in a loop.
    "/api/v1/auth/demo-login": (
        "10/minute",
        "Too many demo sign-ins. Try again in a minute.",
    ),
    "/api/v1/auth/register": (
        "5/minute",
        "Too many registration attempts. Try again in a minute.",
    ),
    # S4-audit S7: the refresh endpoint mints new access tokens from a refresh
    # token, so an unthrottled it is a refresh-token-grinding / token-mint
    # amplification vector. 30/min is well above any legitimate client's
    # refresh cadence (an access token lives JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
    # 30 minutes by default, so a client refreshes about twice an hour) while
    # still blocking automated abuse.
    "/api/v1/auth/refresh": (
        "30/minute",
        "Too many token refresh attempts. Try again in a minute.",
    ),
    # ── MFA (0117) ─────────────────────────────────────────────────────────
    # The second leg of login is a 6-digit-code oracle, so it needs its own
    # ceiling. Per-account lockout (users.failed_login_attempts) is the real
    # control — global, durable, and unaffected by which worker serves the
    # request — but an IP limit still blunts distributed guessing against many
    # accounts at once.
    "/api/v1/auth/mfa/verify": (
        "12/minute",
        "Too many verification attempts. Try again in a minute.",
    ),
    "/api/v1/auth/mfa/enroll/start": (
        "6/minute",
        "Too many enrollment attempts. Try again in a minute.",
    ),
    "/api/v1/auth/mfa/enroll/confirm": (
        "8/minute",
        "Too many enrollment attempts. Try again in a minute.",
    ),
    # ── Signed-in routes that check the password or a second factor ────────
    # A stolen access token must not turn these into an unlimited password or
    # 6-digit-code oracle. Wrong guesses also count toward the per-account
    # lockout (see the handlers); this is the per-address ceiling.
    "/api/v1/auth/change-password": (
        "10/minute",
        "Too many password change attempts. Try again in a minute.",
    ),
    "/api/v1/auth/mfa/disable": (
        "10/minute",
        "Too many attempts to turn off MFA. Try again in a minute.",
    ),
    "/api/v1/auth/mfa/recovery-codes": (
        "10/minute",
        "Too many recovery code requests. Try again in a minute.",
    ),
    # The browser's error reports arrive without a credential, so the address
    # is the only brake on how much one client can make the server log.
    "/api/v1/observability/frontend": (
        "60/minute",
        "Too many telemetry reports. Try again in a minute.",
    ),
    # ── Invitations + password reset (W17b ADM-01/02) ──────────────────────
    # New unauthenticated routes: account creation and password replacement by
    # token. 32-byte tokens are not guessable; the ceilings stop scripted
    # probing and (with the per-mailbox Redis counter) reset-mail flooding.
    "/api/v1/auth/invitations/preview": (
        "10/minute",
        "Too many invitation checks. Try again in a minute.",
    ),
    "/api/v1/auth/invitations/accept": (
        "10/minute",
        "Too many invitation attempts. Try again in a minute.",
    ),
    "/api/v1/auth/password/forgot": (
        "5/minute",
        "Too many reset requests. Try again in a minute.",
    ),
    "/api/v1/auth/password/reset": (
        "10/minute",
        "Too many reset attempts. Try again in a minute.",
    ),
    # ── SSO: the public routes ─────────────────────────────────────────────
    # None takes a credential. Each parks a key in Redis or parses up to 1 MB
    # of XML, and a refused sign-in after a valid signature writes an audit
    # row. One sign-in uses each path once, so 60 a minute per address leaves
    # room for an office behind one address signing in together.
    # /login-url and /oidc/login are GETs: see _AUTH_RATE_LIMITED_GETS.
    "/api/v1/sso/login-url": (
        "60/minute",
        "Too many sign-in attempts. Try again in a minute.",
    ),
    "/api/v1/sso/oidc/login": (
        "60/minute",
        "Too many sign-in attempts. Try again in a minute.",
    ),
    "/api/v1/sso/acs": (
        "60/minute",
        "Too many sign-in attempts. Try again in a minute.",
    ),
    "/api/v1/sso/exchange": (
        "60/minute",
        "Too many sign-in attempts. Try again in a minute.",
    ),
}

# The middleware below throttles POSTs. These entries of _AUTH_RATE_LIMITS are
# GET routes that start a sign-in, so their GETs are throttled as well.
_AUTH_RATE_LIMITED_GETS: frozenset[str] = frozenset({
    "/api/v1/sso/login-url",
    "/api/v1/sso/oidc/login",
})


def _auth_rate_limit_key(request: Request) -> str:
    """Bucket key: client address **plus the path**.

    Without the path, every entry in ``_AUTH_RATE_LIMITS`` shares one counter
    per client: slowapi derives its storage key from ``key_func`` plus the
    limit string, so two paths only landed in different buckets when their
    limit strings happened to differ. That held by accident for 10/5/30 and
    would have broken silently the moment two entries were given the same
    limit. Making the path part of the key removes the coupling.

    Where the counters live is ``_rate_limit_storage_kwargs``: Redis in
    production and staging, so the ceiling is one figure for every worker and
    pod; process memory in development, and as the fallback while Redis is
    unreachable (then these are per-worker ceilings again). Per-account
    lockout (``users.failed_login_attempts`` / ``locked_until``, migration
    0117) stays the account-protection control: it is in Postgres and does
    not depend on Redis at all.
    """
    return f"{get_remote_address(request)}|{routed_path(request)}"


def _build_auth_limiters(source: Optional[Limiter] = None) -> dict[str, tuple]:
    """Build one decorated callable per rate-limited path, **once**.

    This used to be done inside the middleware, per request. That was a real
    defect, not a style issue: ``Limiter.limit`` registers its limits under
    ``f"{func.__module__}.{func.__name__}"``, and re-decorating a fresh local
    function on every request kept *appending* to the same
    ``_route_limits["app.main._limited"]`` list. Request N therefore evaluated
    N limits and recorded N hits against the same counter, so the effective
    ceiling collapsed quadratically — an IP was permanently 429'd off
    ``/auth/login`` after roughly four or five attempts against a nominal
    10/minute, and the registration list grew without bound for the life of
    the process. Building once fixes both.

    Each path gets a distinct ``__name__`` so the per-path registrations do
    not share a bucket at slowapi's level either (the key function already
    separates them at the storage level; this keeps the two consistent).

    ``source`` is the limiter to register on; the application's own by
    default. A test passes another to stand for a second worker process.
    """
    built: dict[str, tuple] = {}
    for path, (prod_limit, error_msg) in _AUTH_RATE_LIMITS.items():
        limit = "200/minute" if settings.APP_ENV == "development" else prod_limit

        async def _limited(request: Request):
            pass

        _limited.__name__ = "auth_rate_limit_" + path.strip("/").replace("/", "_")
        decorated = (source or limiter).limit(limit, key_func=_auth_rate_limit_key)(_limited)
        built[path] = (decorated, error_msg)
    return built


_AUTH_LIMITERS: dict[str, tuple] = _build_auth_limiters()


@app.middleware("http")
async def rate_limit_auth(request: Request, call_next):
    """Apply rate limits to authentication endpoints.

    Production: login 10/min, register 5/min, MFA verify 12/min.
    Development: 200/min for all (no friction during dev).
    """
    path = routed_path(request)
    entry = _AUTH_LIMITERS.get(path)
    throttled = request.method == "POST" or (request.method == "GET" and path in _AUTH_RATE_LIMITED_GETS)
    if throttled and entry:
        limited, error_msg = entry
        try:
            await limited(request)
        except RateLimitExceeded:
            return JSONResponse(
                status_code=429,
                content={"detail": error_msg},
            )
    return await call_next(request)


# Public read-only demo (DEMO_MODE). Registered after rate_limit_auth, so it
# runs before it: a refused write never spends an auth rate-limit token. Inert
# unless settings.DEMO_MODE is true. See app/core/demo_mode.py.
install_demo_mode(app)

# The browser security headers on every answer. Registered just before HSTS,
# so it sits directly inside it: outside every middleware that can answer on
# its own (a 429, a refusal and a CORS preflight carry the headers too).
app.add_middleware(ResponseSecurityHeadersMiddleware)

# Strict-Transport-Security on https responses. Second to last: outside every
# middleware that can answer on its own (the rate limiter's 429, the demo
# refusal, a CORS preflight), and INSIDE the proxy trust boundary below, which
# is what decides whether the request arrived over https.
app.add_middleware(StrictTransportSecurityMiddleware)


# ── The proxy trust boundary goes on LAST ───────────────────────────────────
# Starlette's add_middleware inserts at index 0, so the last registration is
# the outermost and runs first. rate_limit_auth above buckets on
# request.client.host, so it has to run INSIDE this one or it keeps counting
# every external caller as the ingress -- re-audit H2's headline consequence.
# Anything added below this line will sit outside the correction.
install_proxy_boundary(app)


# Note: the legacy ``GET /health`` shim was retired in item #10 cleanup —
# K8s probes should target ``/health/live`` (liveness) and ``/health/ready``
# (readiness). See ``backend/app/routers/health.py`` for the current contract.


@app.get("/", tags=["System"])
async def root():
    return JSONResponse({
        "name": settings.APP_NAME,
        "version": settings.APP_VERSION,
        # The API reference. /docs is the in-app user documentation, served by
        # the frontend.
        "api_docs": "/api-docs",
        "user_docs": "/docs",
    })
