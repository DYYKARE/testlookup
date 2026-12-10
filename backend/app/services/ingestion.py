"""
Background ingestion service.
Parses Allure JSON and TestNG XML from MinIO S3 and routes data
to PostgreSQL (structured metrics) and MongoDB (raw payloads).
"""
import asyncio
import hashlib
import json
import structlog
import uuid
from datetime import datetime, timezone
from typing import Any, Optional, cast

from sqlalchemy import Integer, func, select, update

from app.core.config import settings
from app.db.storage import get_storage_provider
from app.db.mongo import Collections, get_mongo_db
from app.db.postgres import AsyncSessionLocal
from app.models.postgres import (
    LaunchStatus,
    TestAttachment,
    TestCase,
    TestCaseHistory,
    TestRun,
    TestStatus,
    TestStep,
    TestStepRun,
)
from app.models.schemas import SentinelFile
from app.services.allure_parser import parse_allure_result
from app.services.report_timings import ReportTimings, case_timing_columns, empty_timings, merge_timings
from app.services.run_status import terminal_run_status
from app.services.testng_parser import parse_testng_xml_with_timings
from app.services.upload_limits import TooManyResults, enforce_result_limit, refuse_before_parsing

logger = structlog.get_logger("services.ingestion")


class DropObjectTooLarge(Exception):
    """One object of a dropped build is larger than a report file may be.

    Not a parse error: a file that cannot be parsed is logged and skipped, and
    this must never be skipped, or the run would be stored without the results
    the oversized file held and still read as complete.
    """

    code = "object_too_large"


def _drop_object_limit() -> int:
    """The per-object size cap of the bucket-drop path. 0 or less means no cap."""
    return int(settings.INGEST_DROP_MAX_OBJECT_BYTES)


def _refuse_oversized_object(key: str, size: int) -> None:
    limit = _drop_object_limit()
    if limit > 0 and size > limit:
        raise DropObjectTooLarge(
            f"{key} is {size:,} bytes; one file of a dropped build may be at most "
            f"{limit:,}. Split the report into smaller files, or ask an admin to "
            "raise INGEST_DROP_MAX_OBJECT_BYTES."
        )


def _refuse_oversized_listing(objects: list[dict]) -> None:
    """Refuse the build on the listing's sizes, before anything is downloaded."""
    for obj in objects:
        _refuse_oversized_object(str(obj["Key"]), int(obj.get("Size") or 0))

# asyncpg rejects statements with more than 32,767 bind parameters. Keep
# fingerprint prefetch predicates comfortably below that ceiling, including
# the run-id predicate bound alongside each IN list.
FINGERPRINT_PREFETCH_CHUNK_SIZE = 10_000


def _chunked(values: list[str], size: int = FINGERPRINT_PREFETCH_CHUNK_SIZE):
    """Yield bounded, non-empty slices for driver-safe IN predicates."""
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


async def _prefetch_test_cases(
    db,
    test_run_id: uuid.UUID,
    fingerprints: list[str],
) -> dict[str, TestCase]:
    """Load run-scoped cases in bounded queries, keyed by fingerprint."""
    existing_by_fp: dict[str, TestCase] = {}
    unique_fingerprints = list(dict.fromkeys(fingerprints))
    for fingerprint_chunk in _chunked(unique_fingerprints):
        existing_rows = (
            await db.execute(
                select(TestCase).where(
                    TestCase.test_run_id == test_run_id,
                    TestCase.test_fingerprint.in_(fingerprint_chunk),
                )
            )
        ).scalars().all()
        existing_by_fp.update({row.test_fingerprint: row for row in existing_rows})
    return existing_by_fp


def make_test_fingerprint(test_name: str, class_name: Optional[str]) -> str:
    """Create a stable hash identifying a unique test across runs."""
    key = f"{class_name or ''}::{test_name}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


#: How concerning each outcome is when one report names the same test more
#: than once. Higher wins. Ties keep the later entry, which preserves the
#: previous last-one-wins behaviour for combinations that were never harmful.
#:
#: The ordering says: a failure must never be hidden by a later pass, and a
#: skip should not be reported as a pass either — claiming coverage that did
#: not run is the same class of misreport, just smaller.
_DUPLICATE_STATUS_PRECEDENCE = {
    "failed": 3,
    "broken": 2,
    "skipped": 1,
    "passed": 0,
    "unknown": 0,
}


def collapse_duplicate_cases(results: list[dict]) -> list[dict]:
    """Collapse repeated tests within ONE report, worst outcome winning.

    A single report may legitimately name the same test more than once —
    parameterised cases that share a name, and above all **retry frameworks**,
    which emit the failing attempt and the passing retry as sibling
    ``<testcase>`` elements.

    Persistence is keyed on ``(test_run_id, test_fingerprint)``, which is the
    right idempotency key for re-ingesting a file but also means the last
    occurrence overwrote every earlier one. Measured on the live deployment
    with three same-named cases:

        failure listed first -> run reported PASSED, 0 failures
        failure listed last  -> run reported FAILED, 1 failure

    Identical inputs, opposite verdicts, decided by document order. The
    fail-then-pass shape is exactly what a retry emits, so the signal most
    worth keeping was the one most reliably dropped.

    Collapsing here rather than in ``_upsert_test_case`` keeps that upsert's
    semantics intact: a *separate* re-ingest of the same run still overwrites,
    so a corrected report can still flip a verdict. Only duplicates **within
    one payload** are merged.

    Returns a new list in first-appearance order; the input is not mutated.
    """
    winners: dict[str, dict] = {}
    order: list[str] = []

    for case in results:
        fp = make_test_fingerprint(
            case.get("test_name", ""), case.get("class_name")
        )
        incumbent = winners.get(fp)
        if incumbent is None:
            winners[fp] = case
            order.append(fp)
            continue

        def _rank(c: dict) -> int:
            return _DUPLICATE_STATUS_PRECEDENCE.get(
                str(c.get("status", "unknown")).lower(), 0
            )

        # `>=` keeps the later entry on a tie — the prior behaviour.
        if _rank(case) >= _rank(incumbent):
            winners[fp] = case

    return [winners[fp] for fp in order]


async def process_sentinel(sentinel: SentinelFile, minio_prefix: str) -> None:
    """
    Main ingestion entry point — called after sentinel file upload.

    1. Find and parse all Allure JSON result files
    2. Parse TestNG XML if available
    3. Upsert structured data to PostgreSQL
    4. Store raw payloads to MongoDB
    5. Resolve the OpenShift namespace of a run that names a pod but no
       namespace (stored with the run); the pod metadata itself is fetched by
       the ``enrich_run_ocp_metadata`` worker task AFTER the commit, so no
       OpenShift call runs inside this transaction (W10 INT-03)
    6. Update test run aggregates
    """
    logger.info(f"Starting ingestion: project={sentinel.project_id} build={sentinel.build_number}")

    async with AsyncSessionLocal() as db:
        try:
            # ── Get or create test run ─────────────────────
            run = await _upsert_test_run(db, sentinel, minio_prefix)

            # ── OpenShift namespace of a run that names only a pod (INT-03) ──
            # The chain run -> project -> saved default -> environment,
            # resolved with DB reads on this session (no HTTP) and STORED with
            # the run, so the analysis and the run diff read the same value.
            if (getattr(run, "ocp_pod_name", None) or "").strip() and not (
                getattr(run, "ocp_namespace", None) or ""
            ).strip():
                from app.core.integration_values import valid_namespace
                from app.services.integration_config_service import resolve_runtime_integrations

                ocp_cfg = await resolve_runtime_integrations(db, run.project_id)
                resolved_namespace = ocp_cfg.namespace_for(None)
                if valid_namespace(resolved_namespace):
                    run.ocp_namespace = resolved_namespace
                else:
                    logger.info(
                        "ocp_namespace_unresolved",
                        run_id=str(run.id),
                        source=ocp_cfg.ocp_namespace_source,
                    )
            storage = get_storage_provider()

            # ── Process Allure results ─────────────────────
            allure_prefix = f"{minio_prefix}allure/"
            allure_objects = await storage.list_objects(allure_prefix)
            result_files = [obj for obj in allure_objects if obj["Key"].endswith("-result.json")]

            logger.info(f"Found {len(result_files)} Allure result files")

            # The HTTP upload routes cap one report at 50 MB and
            # INGEST_MAX_RESULTS_PER_UPLOAD results; this path had neither, so
            # whoever can write to the bucket could make a worker read and
            # hold any amount. Allure is one result per file, so both caps are
            # checked on the listing, before any download.
            enforce_result_limit(len(result_files))
            _refuse_oversized_listing(result_files)

            # Parallel S3 fetches bounded by semaphore to prevent resource exhaustion
            sem = asyncio.Semaphore(settings.INGESTION_S3_CONCURRENCY)

            async def _fetch_allure(obj: dict) -> Optional[tuple]:
                async with sem:
                    try:
                        content = await storage.get_object_content(obj["Key"])
                        # The listing gave the size the store reported; this
                        # is the same check on what was actually read.
                        _refuse_oversized_object(obj["Key"], len(content))
                        result_data = json.loads(content)
                        parsed = parse_allure_result(result_data, str(run.id), obj["Key"])
                        if parsed:
                            return parsed, result_data
                    except DropObjectTooLarge:
                        raise
                    except Exception as e:
                        logger.warning(
                            "allure_parse_failed",
                            object_key=obj["Key"],
                            error=str(e),
                        )
                return None

            allure_results = await asyncio.gather(*[_fetch_allure(obj) for obj in result_files])

            parsed_cases = []
            mongo_docs = []
            for item in allure_results:
                if item:
                    parsed, result_data = item
                    parsed_cases.append(parsed)
                    mongo_docs.append((parsed, result_data))

            # Batch store raw JSON to MongoDB
            if mongo_docs:
                await _store_raw_allure_batch(mongo_docs)

            # ── Process TestNG XML ─────────────────────────
            testng_prefix = f"{minio_prefix}testng/"
            testng_objects = await storage.list_objects(testng_prefix)
            xml_files = [obj for obj in testng_objects if obj["Key"].endswith(".xml")]
            _refuse_oversized_listing(xml_files)

            async def _fetch_testng(obj: dict) -> tuple[list, ReportTimings]:
                async with sem:
                    try:
                        content = await storage.get_object_content(obj["Key"])
                        _refuse_oversized_object(obj["Key"], len(content))
                        xml_text = content.decode("utf-8")
                        # A cheap count first: a file several times over the
                        # result cap is refused without being parsed.
                        refuse_before_parsing(xml_text, "testng")
                        return parse_testng_xml_with_timings(xml_text, str(run.id))
                    except (DropObjectTooLarge, TooManyResults):
                        raise
                    except Exception as e:
                        logger.warning(
                            "testng_parse_failed",
                            object_key=obj["Key"],
                            error=str(e),
                        )
                        return [], empty_timings()

            testng_parsed = await asyncio.gather(*[_fetch_testng(obj) for obj in xml_files])
            testng_results = [cases for cases, _ in testng_parsed]
            # EXEC-01: each XML file's run/suite timing, merged for the run.
            # Allure results carry their own start/stop on each result dict.
            report_timings = merge_timings([timing for cases, timing in testng_parsed if cases])
            # Dedup by fingerprint (test_name + class_name), NOT bare test_name:
            # two distinct tests with the same method name in different classes
            # are different tests and must both survive — the same multi-class
            # case the per-run fingerprint already distinguishes everywhere else.
            existing_fps = {
                make_test_fingerprint(p["test_name"], p.get("class_name"))
                for p in parsed_cases
            }
            for xml_cases in testng_results:
                for case in xml_cases:
                    fp = make_test_fingerprint(case["test_name"], case.get("class_name"))
                    if fp not in existing_fps:
                        parsed_cases.append(case)
                        existing_fps.add(fp)

            # The exact check, on everything the build holds (Allure and
            # TestNG together), before a single row is written.
            enforce_result_limit(len(parsed_cases))

            # ── Upsert test cases to PostgreSQL ────────────
            # Prefetch existing rows in ONE query and pass them through so
            # _upsert_test_case skips its per-row SELECT. Without this the
            # MinIO/sentinel path was an N+1 — one SELECT per parsed case
            # before each INSERT (a 1000-test upload = 1000 extra round
            # trips). Mirrors the prefetch in
            # ingestion_pipeline.ingest_test_results.
            case_fps = [
                make_test_fingerprint(c.get("test_name", ""), c.get("class_name"))
                for c in parsed_cases
            ]
            existing_by_fp = await _prefetch_test_cases(db, run.id, case_fps)
            for case_data, fingerprint in zip(parsed_cases, case_fps):
                test_case = await _upsert_test_case(
                    db, case_data, run,
                    existing=existing_by_fp.get(fingerprint),
                    fingerprint=fingerprint,
                    existing_was_prefetched=True,
                )
                # Preserve the existing same-batch retry behavior. A second
                # occurrence must update the row just inserted by the first,
                # rather than attempt a duplicate unique-key insert.
                existing_by_fp[fingerprint] = test_case

            # This path is atomic: any per-row exception escapes to the outer
            # transaction handler and rolls the entire sentinel ingest back.
            # A committed sentinel run therefore accepted every parsed row.
            run.ingestion_attempted_tests = len(parsed_cases)
            run.ingestion_rejected_tests = 0
            run.ingestion_complete = True
            run.ingestion_rejection_reasons = None

            # ── Update run aggregates ──────────────────────
            await _update_run_aggregates(db, run.id)
            # EXEC-02: this path finalizes inline (not through finalize_run),
            # so it records the suite executions itself, from the XML reports'
            # run and suite timing. A savepoint keeps a failure here from
            # poisoning the ingest; the structlog logger takes kwargs only.
            try:
                from app.services.suite_execution_service import upsert_for_run

                async with db.begin_nested():
                    await upsert_for_run(db, run.id, report_timings)
            except Exception as suite_exec_err:
                logger.warning(
                    "sentinel_suite_executions_failed",
                    run_id=str(run.id),
                    error=str(suite_exec_err),
                )
            # EXEC-05: the duration check finalize_run runs, after the suite rows.
            try:
                from app.services.duration_regression_service import evaluate_duration_regressions

                async with db.begin_nested():
                    await evaluate_duration_regressions(db, run.id)
            except Exception as duration_err:
                logger.warning(
                    "sentinel_duration_regressions_failed",
                    run_id=str(run.id),
                    error=str(duration_err),
                )

            # ── Sync suite membership traceability (TS-2) ──
            # NOTE: this module binds a STRUCTLOG logger (line 32).
            # structlog's BoundLogger.warning is ``(event, **kwargs)`` —
            # positional %s args raise TypeError mid-call, which would
            # escape the except and 500 the ingest. Every log inside an
            # except block on this hot post-ingest path uses kwargs.
            # W25d HYG-04: only while the legacy model is written (the flag
            # ``suite_membership_legacy_writes``, seeded ON); a failing flag
            # read lands in the same except as a failing sync.
            try:
                from app.services.suite_membership_cutover import sync_legacy_if_active
                await sync_legacy_if_active(db, run.project_id, run.id)
            except Exception as sync_err:
                logger.warning("suite_membership_sync_failed", error=str(sync_err))

            # ── Auto-tag test cases and run (TG-5/6) ─────
            try:
                from app.services.auto_tagging_service import auto_tag_test_cases, auto_tag_test_run
                await auto_tag_test_cases(db, run.id)
                await auto_tag_test_run(db, run.id)
            except Exception as tag_err:
                logger.warning("auto_tagging_failed", error=str(tag_err))

            # ── Link to release (explicit name wins; falls back to whichever
            # release was ACTIVE WHEN THE RUN EXECUTED — migration 0150) ──
            try:
                from app.services.release_linker import link_run_or_default
                result = await link_run_or_default(
                    db=db,
                    project_id=run.project_id,
                    release_name=sentinel.release_name,
                    test_run_id=run.id,
                    executed_at=run.start_time,
                )
                if result and result[1]:
                    logger.info(
                        "auto_release_created",
                        release_name=result[0].name, run_id=str(run.id),
                    )
            except Exception as rel_err:
                logger.warning(
                    "release_linking_failed",
                    run_id=str(run.id), error=str(rel_err),
                )

            from app.models.postgres import Project as _Project
            from app.services.run_downstream_outbox import stage_finalize_operations

            project_result = await db.execute(
                select(_Project).where(_Project.id == run.project_id)
            )
            project = project_result.scalar_one_or_none()
            if project is None:
                raise RuntimeError("sentinel project disappeared before outbox staging")
            await stage_finalize_operations(
                db,
                run=run,
                project=project,
                run_ai=True,
                ready=True,
            )
            await db.commit()
            from app.services.cache_service import invalidate_analytics_cache

            await invalidate_analytics_cache(str(run.project_id))
            logger.info(f"Ingestion complete: {len(parsed_cases)} test cases processed")

            # W10 INT-03: the OpenShift pod lookup runs in a worker task after
            # the commit (reads, then HTTP with no session open, then its own
            # write) -- it used to run inside this transaction. Best-effort,
            # like the live notification below; offline mode sends nothing.
            if (
                (getattr(run, "ocp_pod_name", None) or "").strip()
                and (getattr(run, "ocp_namespace", None) or "").strip()
                and not settings.AI_OFFLINE_MODE
            ):
                try:
                    from app.worker.tasks import enrich_run_ocp_metadata

                    enrich_run_ocp_metadata.delay(run_id=str(run.id))
                except Exception as enrich_err:
                    logger.warning(
                        "ocp_enrichment_enqueue_failed",
                        run_id=str(run.id),
                        error_type=type(enrich_err).__name__,
                    )

            # Publish through Redis so every API process can reach its local
            # WebSocket/SSE clients (this code may run in a worker process).
            try:
                from app.streams.live_fanout import publish_live_notification
                await publish_live_notification(str(sentinel.project_id), {
                    "type": "run_completed",
                    "run_id": str(run.id),
                    "build_number": run.build_number,
                    "total_tests": run.total_tests,
                    "passed_tests": run.passed_tests,
                    "failed_tests": run.failed_tests,
                    "pass_rate": run.pass_rate,
                    "status": getattr(run.status, "value", run.status),
                })
            except Exception as ws_err:
                logger.debug(f"WS broadcast skipped: {ws_err}")

        except Exception as e:
            await db.rollback()
            logger.error(f"Ingestion failed for run {sentinel.build_number}: {e}", exc_info=True)
            raise


def _pod_scope_from_report(project: Any, sentinel: SentinelFile) -> tuple[Optional[str], Optional[str]]:
    """The ``(pod, namespace)`` a report may store on a new run.

    A project with its own saved OpenShift namespace accepts only that
    namespace. A report naming another one has BOTH values dropped: the pod
    belongs to the namespace it was named with, so keeping it would have the
    server look up a pod of the same name in the project's namespace instead.
    The refusal is logged; nothing is stored and no lookup is queued.

    A project with no saved namespace keeps the earlier behaviour.
    """
    from app.services.ocp_enrichment import NAMESPACE_REFUSED_EVENT, outside_saved_namespace

    saved = getattr(project, "ocp_namespace", None)
    if outside_saved_namespace(saved, sentinel.ocp_namespace):
        logger.warning(
            NAMESPACE_REFUSED_EVENT,
            project_id=str(project.id),
            build_number=str(sentinel.build_number)[:255],
            reported_namespace=str(sentinel.ocp_namespace).strip()[:255],
            project_namespace=str(saved).strip(),
            action="pod and namespace not stored; no OpenShift lookup for this run",
        )
        return None, None
    return sentinel.ocp_pod_name, sentinel.ocp_namespace


async def _upsert_test_run(db, sentinel: SentinelFile, minio_prefix: str) -> TestRun:
    """Idempotent upsert of a test run record."""
    # Before the run is matched or stored: a credential a CI system put into a
    # label must not become the run's name, nor the key a re-upload matches on.
    from app.services.ingestion_sanitization import RUN_LABEL_FIELDS, scrub_run_label  # noqa: PLC0415

    scrubbed = {
        field: scrub_run_label(getattr(sentinel, field))
        for field in RUN_LABEL_FIELDS
        if isinstance(getattr(sentinel, field, None), str)
    }
    changed = {field: value for field, value in scrubbed.items() if value != getattr(sentinel, field)}
    if changed:
        sentinel = sentinel.model_copy(update=changed)
    from app.models.postgres import Project

    # Resolve UUIDs and slugs separately. PostgreSQL attempts to coerce the
    # right-hand side of ``Project.id == value`` to UUID before evaluating an
    # OR expression, so a valid slug such as ``auth-service`` would otherwise
    # fail with asyncpg.DataError instead of reaching the slug branch.
    identifier = str(sentinel.project_id).strip()
    try:
        project_uuid = uuid.UUID(identifier)
    except (ValueError, AttributeError, TypeError):
        project_uuid = None

    if project_uuid is not None:
        result = await db.execute(select(Project).where(Project.id == project_uuid))
        project = result.scalar_one_or_none()
        if project is None:
            # Keep the historical fallback for the unusual case where a
            # project slug itself happens to look like a UUID.
            result = await db.execute(select(Project).where(Project.slug == identifier))
            project = result.scalar_one_or_none()
    else:
        result = await db.execute(select(Project).where(Project.slug == identifier))
        project = result.scalar_one_or_none()
    if not project:
        raise ValueError(f"Project not found: {sentinel.project_id}")

    # Check if run already exists (idempotent)
    result = await db.execute(
        select(TestRun).where(
            TestRun.project_id == project.id,
            TestRun.build_number == sentinel.build_number,
            TestRun.jenkins_job == sentinel.jenkins_job,
        )
    )
    run = result.scalar_one_or_none()

    if not run:
        ocp_pod_name, ocp_namespace = _pod_scope_from_report(project, sentinel)
        run = TestRun(
            project_id=project.id,
            build_number=sentinel.build_number,
            jenkins_job=sentinel.jenkins_job,
            trigger_source=sentinel.trigger_source,
            ingestion_source="file",
            branch=sentinel.branch,
            commit_hash=sentinel.commit_hash,
            ocp_pod_name=ocp_pod_name,
            ocp_namespace=ocp_namespace,
            minio_prefix=minio_prefix,
            status=LaunchStatus.IN_PROGRESS,
            start_time=datetime.now(timezone.utc),
        )
        db.add(run)
        await db.flush()

    return cast(TestRun, run)


async def _upsert_test_case(
    db,
    case_data: dict,
    run: TestRun,
    *,
    existing: Optional[TestCase] = None,
    fingerprint: Optional[str] = None,
    existing_was_prefetched: bool = False,
) -> TestCase:
    """Upsert a test case — idempotent on (run_id, test_fingerprint).

    ``existing`` and ``fingerprint`` may be supplied by the caller to skip the
    per-row SELECT. ``existing_was_prefetched`` distinguishes a known miss from
    a caller that did not perform a lookup. Its default preserves the inline
    lookup for direct callers.
    """
    # Every transport reaches this write: PostgreSQL text cannot hold U+0000,
    # and one NUL would reject (and so drop) the whole result.
    from app.services.ingestion_sanitization import strip_nul_bytes  # noqa: PLC0415

    case_data = strip_nul_bytes(case_data)
    if fingerprint is None:
        fingerprint = make_test_fingerprint(
            case_data.get("test_name", ""),
            case_data.get("class_name"),
        )

    if existing is None and not existing_was_prefetched:
        result = await db.execute(
            select(TestCase).where(
                TestCase.test_run_id == run.id,
                TestCase.test_fingerprint == fingerprint,
            )
        )
        existing = result.scalar_one_or_none()

    status_map = {
        "passed": TestStatus.PASSED,
        "failed": TestStatus.FAILED,
        "broken": TestStatus.BROKEN,
        "skipped": TestStatus.SKIPPED,
        "unknown": TestStatus.UNKNOWN,
    }
    status = status_map.get(case_data.get("status", "unknown").lower(), TestStatus.UNKNOWN)

    # One policy for file, JSON, and live transports. This returns a copy so
    # callers may safely reuse their normalized parser payload.
    from app.services.ingestion_sanitization import (  # noqa: PLC0415
        display_names,
        sanitize_test_result_payload,
    )
    _safe_case = sanitize_test_result_payload(case_data)
    # What is stored and shown as the test's names; the fingerprint above was
    # made from the names as uploaded and stays the row's identity.
    _names = display_names(case_data)
    _safe_error = _safe_case.get("error_message")

    def _bounded_source_metadata(value):
        """Redact and cap source metadata before persistence/indexing."""
        if not isinstance(value, (list, dict)):
            return None
        from app.services.redaction_service import redact_dict  # noqa: PLC0415
        bounded = value[:100] if isinstance(value, list) else dict(list(value.items())[:100])
        return _redact_dict_or_list(bounded, redact_dict)

    # EXEC-01: start / finish / phase split / worker, bounded for their columns
    # and all None for a format that carries none (``timing_source`` too). Read
    # from ``case_data``, not the sanitized copy: the sanitizer redacts any
    # non-JSON value, and a parser's ``started_at`` is a datetime.
    timing = case_timing_columns(case_data)

    if existing:
        existing.status = status
        existing.duration_ms = case_data.get("duration_ms")
        # Same rule as duration_ms: the row describes the latest write, so a
        # re-ingest without timing clears the timing it no longer reports.
        for column, value in timing.items():
            setattr(existing, column, value)
        existing.error_message = _safe_error
        source_uuid = case_data.get("source_uuid") or case_data.get("allure_uuid")
        if source_uuid is not None:
            existing.source_uuid = str(source_uuid)[:255]
        for field in ("source_history_id", "source_test_case_id"):
            value = case_data.get(field)
            if value is not None:
                setattr(existing, field, str(value)[:255])
        parser_version = case_data.get("parser_version")
        if parser_version is not None:
            existing.parser_version = str(parser_version)[:100]
        parser_format = case_data.get("parser_format") or case_data.get("framework")
        if parser_format is not None:
            existing.parser_format = str(parser_format)[:100]
        for field in ("source_parameters", "source_links", "source_labels", "source_extensions", "component_names"):
            value = case_data.get(field)
            if value is not None:
                setattr(existing, field, _bounded_source_metadata(value))
        if case_data.get("service_name") is not None:
            existing.service_name = str(case_data["service_name"])[:255]
        tc = existing
    else:
        tc = TestCase(
            test_run_id=run.id,
            test_fingerprint=fingerprint,
            test_name=_names["test_name"] if _names["test_name"] is not None else "Unknown",
            full_name=_names["full_name"],
            suite_name=_names["suite_name"],
            class_name=_names["class_name"],
            package_name=_names["package_name"],
            status=status,
            duration_ms=case_data.get("duration_ms"),
            severity=case_data.get("severity"),
            feature=_names["feature"],
            story=_names["story"],
            epic=_names["epic"],
            owner=case_data.get("owner"),
            tags=_safe_case.get("tags", []),
            error_message=_safe_error,
            minio_s3_prefix=case_data.get("minio_s3_prefix"),
            has_attachments=bool(case_data.get("attachments")),
            source_uuid=(str(case_data.get("source_uuid") or case_data.get("allure_uuid"))[:255]
                         if (case_data.get("source_uuid") or case_data.get("allure_uuid")) is not None else None),
            source_history_id=(str(case_data["source_history_id"])[:255]
                               if case_data.get("source_history_id") is not None else None),
            source_test_case_id=(str(case_data["source_test_case_id"])[:255]
                                 if case_data.get("source_test_case_id") is not None else None),
            parser_format=(str(case_data.get("parser_format") or case_data.get("framework"))[:100]
                           if (case_data.get("parser_format") or case_data.get("framework")) is not None else None),
            parser_version=(str(case_data["parser_version"])[:100]
                            if case_data.get("parser_version") is not None else None),
            source_parameters=_bounded_source_metadata(case_data.get("source_parameters")),
            source_links=_bounded_source_metadata(case_data.get("source_links")),
            source_labels=_bounded_source_metadata(case_data.get("source_labels")),
            source_extensions=_bounded_source_metadata(case_data.get("source_extensions")),
            service_name=(str(case_data["service_name"])[:255] if case_data.get("service_name") is not None else None),
            component_names=_bounded_source_metadata(case_data.get("component_names")),
            **timing,
        )
        db.add(tc)

    await db.flush()

    # Record history — exactly ONE row per (test_case, run). On the update
    # path (a retry's extra Allure ``-result.json`` for the same fingerprint,
    # or a same-build re-ingest under a different minio_prefix), refresh the
    # existing row's final status/duration instead of inserting a duplicate.
    # Duplicates have no unique-key guard and would inflate the per-fingerprint
    # run count that flaky detection + historical-recurrence scoring divide by,
    # mis-classifying flaky tests. Only probe for an existing row when the
    # TestCase already existed (a brand-new TestCase can't have history yet);
    # autoflush makes a history row added earlier in THIS ingest visible here.
    hist_existing: Optional[TestCaseHistory] = None
    if existing is not None:
        hist_existing = (
            await db.execute(
                select(TestCaseHistory).where(
                    TestCaseHistory.test_case_id == tc.id,
                    TestCaseHistory.test_run_id == run.id,
                )
            )
        ).scalar_one_or_none()

    if hist_existing is not None:
        hist_existing.status = status
        hist_existing.duration_ms = case_data.get("duration_ms")
    else:
        db.add(TestCaseHistory(
            test_case_id=tc.id,
            test_run_id=run.id,
            test_fingerprint=fingerprint,
            status=status,
            duration_ms=case_data.get("duration_ms"),
        ))

    # ── Per-run granular metadata + latest-run-only step/attachment snapshot ──
    raw_steps = case_data.get("steps")
    # Producer payloads are untrusted. Missing, null, scalar, or mixed values
    # are sparse report data, not an ingestion error. Keep only node dicts so
    # counts and persistence cannot be inflated by malformed values.
    raw_steps = (
        [node for node in raw_steps if isinstance(node, dict)]
        if isinstance(raw_steps, list)
        else []
    )
    raw_attachments = case_data.get("attachments")
    raw_attachments = (
        [att for att in raw_attachments if isinstance(att, dict)]
        if isinstance(raw_attachments, list)
        else []
    )
    tc.retry_count = case_data.get("retry_count")
    tc.is_flaky_run = case_data.get("is_flaky") if case_data.get("is_flaky") is not None else None
    tc.stack_trace = _safe_case.get("stack_trace") or None
    tc.step_count = len(raw_steps) if "steps" in case_data else None
    tc.steps_present = bool(raw_steps)
    tc.has_attachments = bool(raw_attachments)

    # Preserve the existing snapshot semantics: a sparse report does not erase
    # a previously captured canonical snapshot. The per-run row still records
    # the explicit false/zero availability above, so callers can distinguish
    # sparse current data from a populated report without a destructive write.
    if raw_steps or raw_attachments:
        await _persist_step_snapshot(
            db, run, fingerprint, case_data, tc,
            steps=raw_steps, attachments=raw_attachments,
        )

    return cast(TestCase, tc)


async def _persist_step_snapshot(
    db,
    run: TestRun,
    fingerprint: str,
    case_data: dict,
    tc: TestCase,
    *,
    steps: list,
    attachments: list,
) -> None:
    """Materialise the LATEST-RUN-ONLY granular snapshot for a logical test.

    Anchored to the project-scoped ``CanonicalTestCase`` (one snapshot per
    ``(project_id, test_fingerprint)``). On every ingest we DELETE the prior
    snapshot's steps + attachments for this anchor and INSERT the new ones —
    delete-then-insert overwrite — so the snapshot always reflects the latest
    run. Everything is staged inside the caller's ingestion-pipeline
    transaction; this function NEVER commits (router owns the commit).

    Idempotent on re-ingest of the same run: the delete clears any rows a prior
    pass for this fingerprint inserted, so re-running yields the same final set.
    """
    from app.services.test_suite_service import get_or_create_canonical  # noqa: PLC0415
    from app.services.privacy_service import sanitize_for_persistence as _sanitize  # noqa: PLC0415
    from sqlalchemy import delete as _sql_delete  # noqa: PLC0415

    from app.services.ingestion_sanitization import display_names  # noqa: PLC0415

    # The same display names the per-run row stores; ``fingerprint`` is the identity.
    _names = display_names(case_data)
    canonical = await get_or_create_canonical(
        db,
        run.project_id,
        run.id,
        test_fingerprint=fingerprint,
        test_name=_names["test_name"] if _names["test_name"] is not None else "Unknown",
        class_name=_names["class_name"],
        suite_name=_names["suite_name"],
    )

    # Link the per-run TestCase to its canonical anchor at WRITE time. The read
    # path (``runs_service.get_test_steps_tree``) resolves the snapshot via
    # ``tc.canonical_test_case_id``; otherwise that column is only populated by
    # the later ``sync_canonical_test_cases`` pass, which runs ONLY inside
    # ``ingestion_pipeline.finalize_run`` — NOT on the MinIO/sentinel
    # (``process_sentinel``) ingest path. Setting it here makes the steps
    # endpoint self-consistent regardless of ingest path (sentinel + pipeline),
    # and closes the transient-NULL window on the pipeline path between the
    # ingest commit and the separately-committed canonical sync. The later sync
    # re-selects this same canonical and is an idempotent no-op confirm.
    tc.canonical_test_case_id = canonical.id

    # Delete-then-insert: drop the prior snapshot for this anchor. Attachments
    # FK steps with ON DELETE CASCADE, but step-level rows also reference the
    # canonical directly — delete attachments first, then steps (children before
    # parents is handled by the self-FK CASCADE on parent_step_id).
    await db.execute(
        _sql_delete(TestAttachment).where(
            TestAttachment.canonical_test_case_id == canonical.id
        )
    )
    await db.execute(
        _sql_delete(TestStep).where(
            TestStep.canonical_test_case_id == canonical.id
        )
    )
    # Per-run step history (test_step_runs) RETAINS prior runs — so the delete is
    # scoped to THIS run only (idempotent re-ingest of the same run overwrites
    # its own rows, never the cross-run history we need for step-flip analysis).
    await db.execute(
        _sql_delete(TestStepRun).where(
            TestStepRun.canonical_test_case_id == canonical.id,
            TestStepRun.source_test_run_id == run.id,
        )
    )
    await db.flush()

    # Test-level attachments (no owning step).
    for att in attachments:
        if not isinstance(att, dict):
            continue
        db.add(TestAttachment(
            canonical_test_case_id=canonical.id,
            test_step_id=None,
            source_test_run_id=run.id,
            name=_sanitize(str(att.get("name") or "attachment"))[:500],
            source_ref=(_sanitize(str(att["source_ref"]))[:1000] if att.get("source_ref") else None),
            media_type=(str(att["media_type"])[:100] if att.get("media_type") else None),
        ))

    # Recursively insert the step tree (depth-first, preserving ordinal order).
    counter = {"ordinal": 0}
    for node in steps:
        if isinstance(node, dict):
            await _insert_step(db, canonical.id, run.id, node, None, 0, counter)


# Defensive write-side cap, mirroring the parser cap in allure_parser. Even
# though the in-scope parsers cap the tree, _insert_step takes the common step
# dict from ANY producer; a hostile/large tree must not blow Python's recursion
# limit or materialise an unbounded number of test_steps rows + flushes inside
# the single ingestion transaction. Stop once the per-test node budget / depth
# cap is hit; the remainder is dropped (snapshot is best-effort, not an audit).
_MAX_STEP_DEPTH = 20
_MAX_STEP_NODES = 2000


async def _insert_step(
    db,
    canonical_id,
    run_id,
    node: dict,
    parent_id,
    depth: int,
    counter: dict,
) -> None:
    """Insert one step (and its children/attachments) from the common step dict."""
    from app.services.ingestion_sanitization import scrub_label_text as _scrub_label  # noqa: PLC0415
    from app.services.privacy_service import sanitize_for_persistence as _sanitize  # noqa: PLC0415
    from app.services.redaction_service import redact_dict as _redact_dict  # noqa: PLC0415

    if depth > _MAX_STEP_DEPTH or counter["ordinal"] >= _MAX_STEP_NODES:
        return  # depth/node budget exhausted — truncate the rest of the tree

    status = _map_step_status(node.get("status"))
    ordinal = counter["ordinal"]
    counter["ordinal"] += 1
    params = node.get("parameters")
    # Assign the PK up front (the model's Python-side ``default=uuid.uuid4`` only
    # fires at flush) so children reference it as ``parent_step_id`` and
    # attachments as ``test_step_id`` WITHOUT a per-node ``db.flush()``. This
    # kills the ingestion flush storm — a test with N step nodes previously did N
    # flushes (up to _MAX_STEP_NODES=2000) inside one transaction; now the whole
    # tree is buffered and inserted in the caller's single flush/commit. Ordering
    # is safe: nodes are added depth-first (parent before child), which SQLAlchemy
    # preserves for same-mapper INSERTs, and Postgres evaluates the self-FK
    # (parent_step_id → test_steps.id) at statement end, so intra-batch parent
    # references resolve. Verified end-to-end against real Postgres.
    step_id = uuid.uuid4()
    step = TestStep(
        id=step_id,
        canonical_test_case_id=canonical_id,
        source_test_run_id=run_id,
        parent_step_id=parent_id,
        ordinal=ordinal,
        depth=depth,
        # A step name is uploader text ("login as jane@example.com with ghp_...") and was stored as it arrived.
        name=_scrub_label(str(node.get("name") or "step")[:2000])[:2000],
        keyword=(str(node["keyword"])[:50] if node.get("keyword") else None),
        status=status,
        duration_ms=node.get("duration_ms"),
        start_ms=node.get("start_ms"),
        assertion_message=_sanitize(node.get("assertion_message") or "") or None,
        assertion_trace=_sanitize(node.get("assertion_trace") or "") or None,
        # expected/actual frequently echo response bodies → PII; redact them at
        # the same boundary as assertion_message/trace above.
        expected_value=(_sanitize(str(node["expected"])) if node.get("expected") is not None else None),
        actual_value=(_sanitize(str(node["actual"])) if node.get("actual") is not None else None),
        # ``parameters`` carry test INPUT data (fixtures) — emails/tokens/keys/
        # passwords land here; recursively redact via redact_dict before persist.
        parameters=(
            _redact_dict_or_list(params, _redact_dict)
            if isinstance(params, (list, dict)) and params else None
        ),
    )
    db.add(step)
    # Retain a compact per-run copy of this step's outcome for cross-run
    # step-flip analysis. Reuses the snapshot's already-truncated name/keyword
    # and the same ordinal/depth, so the two stay aligned; carries no heavy /
    # PII columns (those stay on the latest-run snapshot only).
    db.add(TestStepRun(
        canonical_test_case_id=canonical_id,
        source_test_run_id=run_id,
        ordinal=ordinal,
        depth=depth,
        name=step.name,
        keyword=step.keyword,
        status=status,
        duration_ms=node.get("duration_ms"),
    ))

    for att in (node.get("attachments") or []):
        if not isinstance(att, dict):
            continue
        db.add(TestAttachment(
            canonical_test_case_id=canonical_id,
            test_step_id=step_id,
            source_test_run_id=run_id,
            name=_sanitize(str(att.get("name") or "attachment"))[:500],
            source_ref=(_sanitize(str(att["source_ref"]))[:1000] if att.get("source_ref") else None),
            media_type=(str(att["media_type"])[:100] if att.get("media_type") else None),
        ))

    for child in (node.get("steps") or []):
        if isinstance(child, dict):
            await _insert_step(db, canonical_id, run_id, child, step_id, depth + 1, counter)


def _redact_dict_or_list(value, redact_dict, *, _depth: int = 0):
    """Redact a step ``parameters`` value (Allure = list[{name,value}]; pytest /
    others may use a dict). ``redact_dict`` only takes a dict, so wrap a list:
    redact each dict item and free-form string item. Nested lists are bounded
    by the same recursion limit as the shared redaction helper."""
    if _depth >= 10:
        return "[REDACTED]"
    if isinstance(value, dict):
        redacted = redact_dict(value, _depth=_depth)
        if not isinstance(redacted, dict):
            return redacted
        # An Allure parameter is ``{"name": "password", "value": "..."}``: the secret sits under the neutral key
        # ``value``, which key-name redaction cannot see. The export scrubber already reads such pairs by the
        # name they carry; the same rule applies before the pair is stored.
        from app.services.project_export_scrub import (  # noqa: PLC0415
            _PAIR_VALUE_KEYS,
            _names_a_secret,
        )
        if _names_a_secret(value):
            for pair_key in _PAIR_VALUE_KEYS:
                if redacted.get(pair_key) is not None:
                    redacted[pair_key] = "[REDACTED]"
        mode = str(redacted.get("mode") or "").lower()
        if redacted.get("masked") is True or mode in {"masked", "hidden"}:
            if "value" in redacted:
                redacted["value"] = None
            redacted["masked"] = True
        return redacted
    if isinstance(value, list):
        return [
            _redact_dict_or_list(item, redact_dict, _depth=_depth + 1)
            if isinstance(item, (dict, list))
            else _redact_scalar(item, redact_dict, _depth + 1)
            if isinstance(item, str)
            else item
            for item in value[:100]
        ]
    return value


def _redact_scalar(value: str, redact_dict, depth: int):
    """Redact free-form list values without assuming depth returns a dict."""
    wrapped = redact_dict({"value": value}, _depth=depth)
    return wrapped.get("value") if isinstance(wrapped, dict) else wrapped


def _map_step_status(raw) -> str:
    """Map any parser step status string into the strict TestStatus vocab."""
    valid = {"PASSED", "FAILED", "SKIPPED", "BROKEN", "UNKNOWN"}
    s = str(raw or "").upper()
    return s if s in valid else "UNKNOWN"


#: Allure identifiers that are hex digests by design, not secrets; the scrubber keeps them.
_ALLURE_HEX_ID_KEYS = frozenset({"uuid", "historyId", "testCaseId"})


def _scrubbed_allure_document(raw_json: Any) -> Any:
    """The Allure result as it may be stored: secrets removed, structure kept.

    The document is the uploader's file verbatim -- ``statusDetails``, ``parameters``, ``steps``, ``labels`` --
    and used to be stored as it arrived, so a credential the relational columns had redacted was still readable
    here (and in exports, retention archives and the stack-trace tool that read this collection). It now passes
    the same JSON scrubber as a project export: secret-named keys, ``{"name": <secret>, "value": ...}`` pairs
    and credential shapes inside strings.
    """
    from app.services.project_export_scrub import scrub_json  # noqa: PLC0415

    return scrub_json(raw_json, hex_keys=_ALLURE_HEX_ID_KEYS)


async def _store_raw_allure(case_data: dict, raw_json: dict) -> None:
    """Store the (scrubbed) Allure JSON payload in MongoDB."""
    db = get_mongo_db()
    await db[Collections.RAW_ALLURE_JSON].update_one(
        {"test_case_id": case_data.get("allure_uuid")},
        {"$set": {
            "test_case_id": case_data.get("allure_uuid"),
            "test_run_id": case_data.get("test_run_id"),
            "test_name": case_data.get("test_name"),
            "raw_result": _scrubbed_allure_document(raw_json),
            "updated_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


async def _store_raw_allure_batch(docs: list[tuple[dict, dict]]) -> None:
    """Batch store Allure JSON payloads in MongoDB using bulk_write for efficiency."""
    from pymongo import UpdateOne
    db = get_mongo_db()
    now = datetime.now(timezone.utc)
    operations = [
        UpdateOne(
            {"test_case_id": case_data.get("allure_uuid")},
            {"$set": {
                "test_case_id": case_data.get("allure_uuid"),
                "test_run_id": case_data.get("test_run_id"),
                "test_name": case_data.get("test_name"),
                "raw_result": _scrubbed_allure_document(raw_json),
                "updated_at": now,
            }},
            upsert=True,
        )
        for case_data, raw_json in docs
    ]
    try:
        await db[Collections.RAW_ALLURE_JSON].bulk_write(operations, ordered=False)
    except Exception as e:
        logger.warning("mongo_bulk_write_fallback", error=str(e))
        for case_data, raw_json in docs:
            await _store_raw_allure(case_data, raw_json)


def compute_suite_attribution(
    suite_counts: list[tuple[str | None, int]],
) -> tuple[str | None, list[str] | None]:
    """Given (suite_name, count) rows, return (primary_suite, sorted_distinct_suites).

    - NULL/empty suite names are dropped.
    - primary = highest count; alphabetical tiebreak.
    - Returns (None, None) when nothing usable remains.
    """
    rows = [(name, int(n)) for name, n in suite_counts if name]
    if not rows:
        return None, None
    sorted_names = sorted({name for name, _ in rows})
    primary = sorted(rows, key=lambda x: (-x[1], x[0]))[0][0]
    return primary, sorted_names


async def _update_run_aggregates(db, run_id: uuid.UUID) -> None:
    """Recalculate and update aggregated counts on the test run."""
    result = await db.execute(
        select(
            func.count(TestCase.id).label("total"),
            func.sum((TestCase.status == TestStatus.PASSED).cast(Integer)).label("passed"),
            func.sum((TestCase.status == TestStatus.FAILED).cast(Integer)).label("failed"),
            func.sum((TestCase.status == TestStatus.SKIPPED).cast(Integer)).label("skipped"),
            func.sum((TestCase.status == TestStatus.BROKEN).cast(Integer)).label("broken"),
            func.sum((TestCase.status == TestStatus.UNKNOWN).cast(Integer)).label("unknown"),
            func.sum(TestCase.duration_ms).label("duration_ms"),
            select(TestRun.ingestion_complete)
            .where(TestRun.id == run_id)
            .scalar_subquery()
            .label("ingestion_complete"),
        ).where(TestCase.test_run_id == run_id)
    )
    counts = result.one()

    total = counts.total or 0
    passed = counts.passed or 0
    failed = counts.failed or 0
    broken = counts.broken or 0
    # ``total`` is a COUNT(*), so UNKNOWN rows were always inside it while no
    # column reported them — the four status columns simply did not add up to
    # total_tests. Counted explicitly now, on both ingest paths.
    unknown = counts.unknown or 0
    # Canonical pass_rate (single source of truth — finalize_run calls this for
    # BOTH file and live ingestion). EXCLUDES skipped from the denominator: a
    # skipped test wasn't executed, so it's neither a pass nor a fail. This now
    # matches the live-stream transient displays (live_consumer / stream_service)
    # and the FAILED-iff-failed+broken status rule, so a run's pass_rate no
    # longer shifts when a live run finalizes. (Previously divided by ``total``
    # which included skipped.)
    executed = passed + failed + broken
    pass_rate = round((passed / executed * 100), 2) if executed > 0 else 0.0

    # ``TestRun.duration_ms`` was never written by either ingest path. The
    # per-case durations were parsed and stored correctly, and this function
    # was already aggregating those very rows — it just never summed them, so
    # every uploaded run carried a NULL duration. Seeded demo data sets the
    # column directly, which is why the gap stayed invisible: the app's own
    # sample runs had durations and real uploads did not.
    #
    # ``RunsPage`` counts a run as having metadata only when
    # ``(duration_ms ?? 0) > 0`` alongside branch and release_name, and warns
    # below 80% coverage — so the product told users their uploads were
    # missing metadata that the product had simply declined to compute.
    #
    # The sum of case durations is the right figure here and the only one
    # available: it is what a JUnit suite reports as its own ``time``
    # (AuthSuite declares time="12.456" and its six cases sum to 12456ms).
    # Wall-clock start/end on the run covers the ingest request, not the test
    # execution. NULL is preserved when no case carried a duration — an
    # unmeasured run must not read as 0ms.
    duration_ms = counts.duration_ms
    duration_ms = int(duration_ms) if duration_ms is not None else None

    # Suite attribution — distinct suite_name values + dominant suite.
    suite_q = await db.execute(
        select(TestCase.suite_name, func.count(TestCase.id).label("n"))
        .where(
            TestCase.test_run_id == run_id,
            TestCase.suite_name.is_not(None),
            TestCase.suite_name != "",
        )
        .group_by(TestCase.suite_name)
    )
    primary_suite, suite_names_sorted = compute_suite_attribution(
        [(row.suite_name, int(row.n)) for row in suite_q.all()],
    )

    # Don't clobber a primary_suite_name supplied at session/upload time
    # by recomputing it from per-event ``suite_name`` values. The live-
    # stream path stamps it from the SDK-supplied session ``suite_name``
    # (authoritative — that's the user's chosen run label, e.g. the
    # testng.xml ``<suite name="…">`` value). Earlier this function
    # overwrote it with the dominant per-event suite, which surfaced as
    # the "API Regression Multi-Class" label being replaced by a test
    # class name like ``com.example.OrderApiRegressionTests`` after
    # finalize_run ran. File uploads still get a value because the
    # initial create leaves ``primary_suite_name`` NULL and the IS NULL
    # branch fills it on first pass. (Bug 2026-05-19.)
    existing_psn_q = await db.execute(
        select(TestRun.primary_suite_name).where(TestRun.id == run_id)
    )
    existing_psn = (existing_psn_q.scalar_one_or_none() or "").strip() or None

    # A finalized run that executed nothing (empty/parse-failed upload, or a
    # fully-skipped suite) grades as STOPPED, not PASSED — see run_status
    # for the rationale. Shared with the live-stream close path for parity.
    run_status = terminal_run_status(executed, failed, broken, unknown)
    if getattr(counts, "ingestion_complete", None) is False:
        # Accepted rows still produce useful aggregates, but a run missing any
        # source result is not a passing run. STOPPED makes the incomplete state
        # visible to ordinary run lists while the dedicated ingestion fields
        # explain why it stopped.
        run_status = LaunchStatus.STOPPED

    values_to_update: dict = {
        "total_tests":   total,
        "passed_tests":  passed,
        "failed_tests":  counts.failed or 0,
        "skipped_tests": counts.skipped or 0,
        "broken_tests":  counts.broken or 0,
        "unknown_tests": unknown,
        "pass_rate":     pass_rate,
        "duration_ms":   duration_ms,
        "status":        run_status,
        "end_time":      datetime.now(timezone.utc),
        # ``suite_names`` is the full set actually present in the
        # events — always refresh it (its purpose is to mirror the
        # current per-event reality, not to encode a user-chosen
        # label). ``primary_suite_name`` is what users see in the UI;
        # see the IS NULL guard above.
        "suite_names":   suite_names_sorted,
    }
    if existing_psn is None:
        values_to_update["primary_suite_name"] = primary_suite

    await db.execute(
        update(TestRun)
        .where(TestRun.id == run_id)
        .values(**values_to_update)
    )
