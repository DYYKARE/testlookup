"""Async MongoDB client using Motor."""
from typing import Optional

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from app.core.config import settings

_client: Optional[AsyncIOMotorClient] = None


def get_mongo_client() -> AsyncIOMotorClient:
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(
            settings.MONGO_URI,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=10000,
            maxPoolSize=settings.MONGO_MAX_POOL_SIZE,
            minPoolSize=settings.MONGO_MIN_POOL_SIZE,
            socketTimeoutMS=settings.MONGO_SOCKET_TIMEOUT_MS,
            maxIdleTimeMS=settings.MONGO_MAX_IDLE_TIME_MS,
        )
    return _client


def get_mongo_db() -> AsyncIOMotorDatabase:
    """Return the Motor database handle. **Synchronous — do not await it.**

    Motor's client and database objects are built eagerly; only the QUERIES
    are awaitable. ``await get_mongo_db()`` therefore raises

        TypeError: object AsyncIOMotorDatabase can't be used in 'await'
        expression

    at runtime, and nothing catches it: it surfaced as a bare 500 from
    ``DELETE /api/v1/runs/{run_id}`` with no traceback in the structured logs.
    Four call sites had it. The confusing part is that
    ``await get_mongo_db()[coll].find_one(...)`` IS correct — there the await
    binds to ``find_one``, not to this function.
    """
    return get_mongo_client()[settings.MONGO_DB]


def reset_mongo_client() -> None:
    """Drop the cached Motor client so the next caller builds one on its loop.

    ``AsyncIOMotorClient`` binds to the event loop that is running when it is
    created. A Celery task that builds its own loop, uses Mongo, then closes
    that loop leaves this cache holding a client whose loop is gone — and the
    *next* task on the same worker child gets ``RuntimeError: Event loop is
    closed`` on its first Mongo call.

    Synchronous on purpose: it runs before a task's loop exists. Motor's
    ``close()`` is itself synchronous, and is best-effort here because a client
    whose loop has already closed can raise while shutting down — a noisy
    teardown must not fail the task that is about to start.
    """
    global _client
    if _client is not None:
        try:
            _client.close()
        except Exception:  # noqa: BLE001 — teardown of an already-dead loop
            pass
        _client = None


async def close_mongo() -> None:
    global _client
    if _client is not None:
        _client.close()  # Motor's close() is synchronous (returns None, not a coroutine)
        _client = None


async def ensure_indexes() -> None:
    """
    Create indexes on hot-path Mongo collections.

    Idempotent — safe to call on every startup. Runs in the background so a
    transient Mongo hiccup cannot block the API lifespan. Must be kept in sync
    with the query patterns in ``app/tools/`` and ``app/services/ingestion.py``
    — any new lookup field needs a matching index here.
    """
    db = get_mongo_db()
    specs = [
        # Legacy lookup by test_case_id (the export's by-case read).
        (Collections.REST_API_PAYLOADS, [("test_case_id", 1)], {}),
        # W23d AGT-14: the exchanges GET, both tools and the run-keyed
        # retention purge (services/http_exchange_store.py).
        (
            Collections.REST_API_PAYLOADS,
            [("test_run_id", 1), ("test_case_id", 1), ("seq", 1)],
            {"name": "rest_payloads_run_case"},
        ),
        # W23d AGT-14: the cross-run drift baseline (same project, method and
        # endpoint template, newest runs first).
        (
            Collections.REST_API_PAYLOADS,
            [("project_id", 1), ("method", 1), ("endpoint", 1), ("run_created_at", -1)],
            {"name": "rest_payloads_drift"},
        ),
        # Hot path: tools/fetch_stacktrace.py
        (Collections.RAW_ALLURE_JSON, [("test_case_id", 1)], {}),
        # W25d HYG-02: no spec for execution_logs / ocp_pod_events /
        # raw_testng_xml — nothing ever wrote them, and create_index CREATES an
        # absent collection, so a spec here would re-create them at every start
        # (backend/scripts/drop_dead_mongo_collections.py drops the empty ones).
        # AI analysis audit — lookup per test case.
        (Collections.AI_ANALYSIS_PAYLOADS, [("test_case_id", 1)], {}),
        # Run summaries keyed by run_id.
        (Collections.RUN_SUMMARIES, [("test_run_id", 1)], {"unique": True}),
        (
            Collections.DECISION_EVIDENCE_SNAPSHOTS,
            [("project_id", 1), ("test_run_id", 1), ("pipeline_run_id", 1)],
            {"unique": True},
        ),
        (
            Collections.DECISION_REPORTS,
            [("test_run_id", 1), ("report_version", 1)],
            {"unique": True},
        ),
        (
            Collections.DECISION_REPORT_ATTEMPTS,
            [("test_run_id", 1), ("attempted_at", -1)],
            {},
        ),
        # Live event timeline — session_id + seq.
        (Collections.LIVE_EXECUTION_EVENTS, [("session_id", 1), ("seq", 1)], {}),
        # Retention purge: both server-derived fields are required so one
        # project's client run-id collision can never select another's audit.
        (
            Collections.LIVE_EXECUTION_EVENTS,
            [("project_id", 1), ("session_id", 1)],
            {"name": "live_events_project_session"},
        ),
        # AIH-01: immutable run-level AI versions (run_summary + analysis_digest).
        # Version allocation is max+1 per (run, kind); the unique key turns a
        # lost race into a DuplicateKeyError the writer retries.
        (
            Collections.AI_RUN_VERSIONS,
            [("test_run_id", 1), ("kind", 1), ("version", 1)],
            {"unique": True},
        ),
        # The public id is only ever looked up together with its run, so a
        # version id of another run can never resolve (IDOR by construction).
        (
            Collections.AI_RUN_VERSIONS,
            [("test_run_id", 1), ("version_id", 1)],
            {"unique": True},
        ),
        # Idempotency key: a replayed pipeline (broker redelivery) hits this
        # and returns the existing doc. Partial, so backfill rows with no
        # pipeline are not constrained by it.
        (
            Collections.AI_RUN_VERSIONS,
            [("test_run_id", 1), ("kind", 1), ("pipeline_run_id", 1), ("content_sha256", 1)],
            {"unique": True, "partialFilterExpression": {"pipeline_run_id": {"$type": "string"}}},
        ),
        # Retention sweep / project-wide reads.
        (Collections.AI_RUN_VERSIONS, [("project_id", 1), ("generated_at", -1)], {}),
        (Collections.PIPELINE_EVENT_LOG, [("pipeline_run_id", 1), ("timestamp", 1), ("_id", 1)], {}),
        (Collections.PIPELINE_EVENT_LOG, [("test_run_id", 1)], {}),
    ]
    for coll, keys, kwargs in specs:
        try:
            await db[coll].create_index(keys, background=True, **kwargs)
        except Exception as exc:  # pragma: no cover — non-fatal
            # Never let index creation block startup; the query path still works.
            import logging
            logging.getLogger("db.mongo").warning(
                "Failed to create index on %s %s: %s", coll, keys, exc,
            )


# Collection name constants
class Collections:
    # (W25d HYG-02: raw_testng_xml / execution_logs / ocp_pod_events are gone — nothing ever wrote them;
    # backend/scripts/drop_dead_mongo_collections.py names them as literals.)
    RAW_ALLURE_JSON = "raw_allure_json"
    REST_API_PAYLOADS = "rest_api_payloads"
    AI_ANALYSIS_PAYLOADS = "ai_analysis_payloads"
    RUN_SUMMARIES = "run_summaries"           # Generated by SummaryAgent
    DECISION_EVIDENCE_SNAPSHOTS = "decision_evidence_snapshots"
    DECISION_REPORTS = "decision_reports"
    DECISION_REPORT_ATTEMPTS = "decision_report_attempts"
    LIVE_EXECUTION_EVENTS = "live_execution_events"  # Sanitized events from live runner
    AI_RUN_VERSIONS = "ai_run_versions"       # AIH-01: immutable run_summary / analysis_digest versions
    PIPELINE_EVENT_LOG = "pipeline_event_log"
