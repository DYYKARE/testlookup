# ruff: noqa: E402


"""
Run Intelligence Service.

Aggregates all AI pipeline outputs for a test run into a single structured
payload.  The router (run_intelligence.py) is a thin HTTP wrapper around this
service — all DB/Mongo queries and business logic live here.

P3-1: The MongoDB summary fetch is overlapped with the PostgreSQL queries via
asyncio.gather() (Motor and the PG engine are independent clients, so this is
safe).  The PG queries themselves run *sequentially* on the single injected
AsyncSession — a SQLAlchemy AsyncSession is NOT safe for concurrent use, and
issuing two ``db.execute()`` calls on it from gathered coroutines raises
``InvalidRequestError: concurrent operations are not permitted``.
"""
import asyncio
import logging
import time
import uuid
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.mongo import Collections
from app.models.enums import CriticalityLevel
from app.models.postgres import (
    AgentPipelineRun,
    AgentStageResult,
    AIAnalysis,
    FailureCluster,
    Project,
    ReleaseDecision,
    TestCase,
    TestRun,
)
from app.models.schemas import (
    ClusterInsightResponse,
    DefectCandidate,
    DimensionScore,
    SummaryModes,
)
from app.models.constants import DIMENSION_METADATA
from app.services.criticality_service import score_cluster
from app.services.run_diff_service import get_baseline_diff
from app.services.decision_report_service import load_decision_report
from app.services.cluster_snapshot import is_current_snapshot
from app.services.inline_invocation import not_inline_pipeline

logger = logging.getLogger("services.run_intelligence")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _structured_summary_projection(summary_doc: dict[str, Any]) -> dict[str, Any]:
    """Project summary fields without conflating a report with its latest attempt."""
    return {
        "executive_summary": summary_doc.get("executive_summary")
        or summary_doc.get("layer1_executive_summary"),
        "layer1_executive": summary_doc.get("layer1_executive_summary"),
        "layer2_incident": summary_doc.get("layer2_incident_view"),
        "layer3_evidence": summary_doc.get("layer3_evidence_pack"),
        "layer4_action_plan": summary_doc.get("layer4_action_plan"),
        "executive_panel": summary_doc.get("executive_panel"),
        "decision_intelligence": summary_doc.get("decision_intelligence"),
        "decision_report_verification": summary_doc.get("decision_report_verification"),
        "latest_decision_attempt": summary_doc.get("latest_decision_attempt"),
        "decision_report": summary_doc.get("decision_report"),
        "decision_report_attempt": summary_doc.get("decision_report_attempt"),
        "generated_at": summary_doc.get("generated_at"),
        "schema_version": summary_doc.get("schema_version", 1),
    }

def apply_stored_release_signal(
    structured_summary: Optional[dict[str, Any]],
    release_decision: Optional[dict[str, Any]],
) -> None:
    """Set the report's release signal from the stored decision, or clear it (D-145, S-B-5).

    ``executive_panel.status_signal`` and ``layer2_incident.release_impact`` are
    the stored ``ReleaseDecision``'s recommendation when there is one, and
    ``None`` otherwise. A summary written before this rule carries the model's
    own guess, or a CONDITIONAL_GO default; neither is ever served. Mutates
    ``structured_summary`` in place (the payload's projection, not the stored
    document).
    """
    if not structured_summary:
        return
    signal = release_decision.get("recommendation") if release_decision else None
    layer2_view = structured_summary.get("layer2_incident")
    if isinstance(layer2_view, dict) and "release_impact" in layer2_view:
        structured_summary["layer2_incident"] = {**layer2_view, "release_impact": signal}
    panel = structured_summary.get("executive_panel")
    if isinstance(panel, dict):
        panel["status_signal"] = signal
        if release_decision:
            panel["risk_score"] = release_decision.get("risk_score")


def _criticality_from_cluster_size(size: int) -> str:
    if size >= 20:
        return CriticalityLevel.CRITICAL
    if size >= 10:
        return CriticalityLevel.HIGH
    if size >= 4:
        return CriticalityLevel.MEDIUM
    return CriticalityLevel.LOW


def _build_dimension_scores(scores_dict: Optional[dict]) -> list[DimensionScore]:
    if not scores_dict:
        return []
    result = []
    for key, (label, weight) in DIMENSION_METADATA.items():
        score = float(scores_dict.get(key, 0))
        result.append(DimensionScore(
            name=key,
            label=label,
            score=round(score, 1),
            weight=weight,
            contribution=round(score * weight, 2),
        ))
    return result


def _stringify_model_value(value: Any, default: str = "UNKNOWN") -> str:
    raw_value = getattr(value, "value", value)
    return str(raw_value or default)



# ── Main service function ─────────────────────────────────────────────────────

async def get_run_intelligence(
    run_id: uuid.UUID,
    db: AsyncSession,
    mongo_db: Any,
    include: set[str] | None = None,
    report_version: int | None = None,
) -> dict:
    """
    Aggregate all AI pipeline outputs for a test run.

    Returns a dict matching the RunIntelligenceResponse shape.
    Raises ValueError if the run is not found (caller should map to 404).

    ``include`` is reserved for future partial-expansion support; the router
    currently uses a non-empty set only to bypass the snapshot cache and force
    a live recompute. The full payload is always returned regardless.
    """
    include = include or set()
    if report_version is not None and report_version < 1:
        raise ValueError("decision_report_version_invalid")

    # ── 1. Fetch the test run ─────────────────────────────────────────────────
    run_result = await db.execute(select(TestRun).where(TestRun.id == run_id))
    run = run_result.scalar_one_or_none()
    if not run:
        raise ValueError(f"TestRun {run_id} not found")

    run_summary = {
        "id": str(run.id),
        "build_number": run.build_number,
        "branch": run.branch,
        "status": _stringify_model_value(run.status),
        "total_tests": run.total_tests,
        "passed_tests": run.passed_tests,
        "failed_tests": run.failed_tests,
        "ingestion_attempted_tests": run.ingestion_attempted_tests,
        "ingestion_rejected_tests": run.ingestion_rejected_tests,
        "ingestion_complete": run.ingestion_complete,
        "ingestion_rejection_reasons": run.ingestion_rejection_reasons,
        # BROKEN is a first-class outcome and belongs here for the same reason
        # it is on the ``/runs/{id}`` contract. Omitting it left the consumer
        # with total=10, passed=4, failed=4, skipped=1 — one test unaccounted
        # for — and RunIntelligencePage read ``run.broken_tests ?? 0``, so its
        # otherwise-correct ``failed_tests + broken_tests`` silently evaluated
        # to the FAILED-only count. A field the consumer already asks for must
        # be sent.
        "broken_tests": run.broken_tests,
        "skipped_tests": run.skipped_tests,
        # ``unknown_tests`` for the same reason, and because the guard for
        # this block checks the outcome columns as a SET rather than a
        # hand-picked list — which is how this one was found at all. Rare
        # (1 run in 1743 on the measured deployment) but real, and /runs
        # publishes it.
        "unknown_tests": run.unknown_tests,
        "pass_rate": run.pass_rate,
        "duration_ms": run.duration_ms,
        "start_time": run.start_time.isoformat() if run.start_time else None,
        "end_time": run.end_time.isoformat() if run.end_time else None,
        "ocp_namespace": run.ocp_namespace,
    }

    # Partial-failure accumulator — sections that fail don't crash the whole response
    _partial_errors: list[str] = []

    # ── P3-1: Overlap Mongo with PG ──────────────────────────────────────────
    # After step 1 (TestRun), the remaining fetches only depend on run_id.  The
    # single MongoDB read runs concurrently with the PG queries (independent
    # clients), but the PG queries themselves MUST run sequentially on the one
    # injected ``db`` session — a shared AsyncSession used concurrently raises
    # ``InvalidRequestError: concurrent operations are not permitted``.

    async def _fetch_summary_doc():
        try:
            summary = await mongo_db[Collections.RUN_SUMMARIES].find_one({"test_run_id": str(run_id)})
            # The immutable report is authoritative; the singleton summary is
            # only a compatibility projection and may lag after a partial write.
            published = await load_decision_report(
                mongo_db, str(run_id), report_version=report_version
            )
            if report_version is not None and published is None:
                raise ValueError("decision_report_version_not_found")
            if published:
                summary = dict(summary or {})
                summary["decision_intelligence"] = published.get("decision_intelligence")
                summary["decision_report_verification"] = published.get("verification")
                summary["markdown_report"] = published.get("markdown_report")
                summary["decision_report"] = {
                    "report_id": published.get("report_id"),
                    "report_version": published.get("report_version"),
                    "supersedes_report_id": published.get("supersedes_report_id"),
                    "status": published.get("status"),
                    "generated_at": published.get("generated_at"),
                }
                if report_version is not None:
                    summary["_decision_report_pipeline_run_id"] = published.get(
                        "pipeline_run_id"
                    )
                    summary["_decision_report_evidence_bundle_sha256"] = published.get(
                        "evidence_bundle_sha256"
                    )
            return summary
        except ValueError:
            raise
        except Exception as exc:
            logger.warning("Failed to fetch summary from MongoDB: %s", exc)
            _partial_errors.append("summary_unavailable")
            return None

    async def _fetch_clusters():
        r = await db.execute(
            select(FailureCluster)
            .where(FailureCluster.test_run_id == run_id, is_current_snapshot())
            .order_by(FailureCluster.size.desc())
            .limit(20)
        )
        return r.scalars().all()

    async def _fetch_analyses():
        r = await db.execute(
            select(AIAnalysis)
            .join(TestCase, AIAnalysis.test_case_id == TestCase.id)
            .where(TestCase.test_run_id == run_id)
            .limit(100)
        )
        return r.scalars().all()

    async def _fetch_affected_suites():
        r = await db.execute(
            select(TestCase.suite_name, func.count(TestCase.id).label("count"))
            .where(TestCase.test_run_id == run_id, TestCase.status.in_(["FAILED", "BROKEN"]))
            .group_by(TestCase.suite_name)
            .order_by(func.count(TestCase.id).desc())
            .limit(10)
        )
        return [
            {"suite": row.suite_name or "Unknown", "failed_count": row.count}
            for row in r.all()
        ]

    async def _fetch_release_decision():
        r = await db.execute(
            select(ReleaseDecision).where(ReleaseDecision.test_run_id == run_id)
        )
        return r.scalar_one_or_none()

    async def _fetch_pipeline_run():
        r = await db.execute(
            select(AgentPipelineRun)
            # W23c I-8: an inline-input invocation is never "the run's pipeline".
            .where(AgentPipelineRun.test_run_id == run_id, not_inline_pipeline())
            .order_by(AgentPipelineRun.created_at.desc())
            .limit(1)
        )
        return r.scalar_one_or_none()

    async def _fetch_deep_pipeline_status():
        """WF-1: Fetch latest deep pipeline separately for clear lifecycle display."""
        r = await db.execute(
            select(AgentPipelineRun)
            .where(
                AgentPipelineRun.test_run_id == run_id,
                AgentPipelineRun.workflow_type == "deep",
                not_inline_pipeline(),
            )
            .order_by(AgentPipelineRun.created_at.desc())
            .limit(1)
        )
        deep_run = r.scalar_one_or_none()
        if not deep_run:
            return {"status": "never_run", "started_at": None, "completed_at": None}
        return {
            "pipeline_run_id": str(deep_run.id),
            "status": deep_run.status or "pending",
            "started_at": deep_run.created_at.isoformat() if deep_run.created_at else None,
            "completed_at": deep_run.completed_at.isoformat() if deep_run.completed_at else None,
            "workflow_type": "deep",
        }

    async def _fetch_project():
        r = await db.execute(select(Project).where(Project.id == run.project_id))
        return r.scalar_one_or_none()

    async def _fetch_pg_bundle():
        """Run every PostgreSQL query serially on the shared session.

        These cannot be gathered against each other — they all use the same
        ``db`` AsyncSession, which forbids concurrent operations.
        """
        return (
            await _fetch_clusters(),
            await _fetch_analyses(),
            await _fetch_affected_suites(),
            await _fetch_release_decision(),
            await _fetch_pipeline_run(),
            await _fetch_project(),
            await _fetch_deep_pipeline_status(),
        )

    # Overlap the Mongo read (separate client) with the serial PG bundle.
    summary_doc, (
        clusters_raw,
        analyses,
        affected_suites,
        release_rec,
        pipeline_run,
        project_obj,
        deep_pipeline_status,
    ) = await asyncio.gather(
        _fetch_summary_doc(),
        _fetch_pg_bundle(),
    )

    # ── Process summary doc ──────────────────────────────────────────────────
    structured_summary: Optional[dict] = None
    fallback_used = False
    generated_at = None
    decision_report_pipeline_run_id = None
    decision_report_evidence_bundle_sha256 = None

    if summary_doc:
        summary_doc.pop("_id", None)
        decision_report_pipeline_run_id = summary_doc.pop(
            "_decision_report_pipeline_run_id", None
        )
        decision_report_evidence_bundle_sha256 = summary_doc.pop(
            "_decision_report_evidence_bundle_sha256", None
        )
        structured_summary = _structured_summary_projection(summary_doc)
        fallback_used = bool(summary_doc.get("fallback_used", False))
        generated_at = summary_doc.get("generated_at")

    summary_modes = SummaryModes(
        available=["executive", "developer", "manager"],
        default="executive",
    ).model_dump()

    # ── Process analyses ─────────────────────────────────────────────────────
    category_breakdown: dict[str, int] = {}
    confidence_scores: list[int] = []
    flaky_count = 0
    top_analyses = []

    for a in analyses:
        cat = _stringify_model_value(a.failure_category)
        category_breakdown[cat] = category_breakdown.get(cat, 0) + 1
        if a.confidence_score:
            confidence_scores.append(a.confidence_score)
        if a.is_flaky:
            flaky_count += 1
        top_analyses.append({
            "test_case_id": str(a.test_case_id),
            "failure_category": cat,
            "root_cause_summary": a.root_cause_summary,
            "confidence_score": a.confidence_score,
            "is_flaky": a.is_flaky,
            "requires_human_review": a.requires_human_review,
            "recommended_actions": a.recommended_actions or [],
            "evidence_references": a.evidence_references or [],
            "role_actions": a.role_actions or {},
        })

    avg_confidence = round(sum(confidence_scores) / len(confidence_scores), 1) if confidence_scores else 0.0

    # ── Process release decision ─────────────────────────────────────────────
    release_decision: Optional[dict] = None
    dimension_scores: list[dict] = []
    dim_scores_raw: dict[str, float] = {}

    if release_rec:
        release_decision = {
            "recommendation": release_rec.recommendation,
            "risk_score": release_rec.risk_score,
            "composite_risk": release_rec.composite_risk,
            "blocking_issues": release_rec.blocking_issues or [],
            "conditions_for_go": release_rec.conditions_for_go or [],
            "reasoning": release_rec.reasoning,
            # D-99: the Runs list reducers let a person's override win.
            "human_override": release_rec.human_override,
        }
        dim_scores_raw = release_rec.dimension_scores or {}
        dimension_scores = [
            s.model_dump()
            for s in _build_dimension_scores(dim_scores_raw)
        ]

    # ── 3b. Build failure clusters with per-cluster dimension scores ──────────
    total_analyses = len(analyses)
    failure_clusters = []
    for c in clusters_raw:
        member_count = len(c.member_test_ids or [])
        cluster_dim_scores = score_cluster(
            cluster={"member_test_ids": c.member_test_ids or []},
            all_dim_scores=dim_scores_raw,
            total_analyses=total_analyses,
            member_count=member_count,
        )
        cluster_score_objects = [
            DimensionScore(
                name=key,
                label=label,
                score=round(cluster_dim_scores.get(key, 0.0), 1),
                weight=weight,
                contribution=round(cluster_dim_scores.get(key, 0.0) * weight, 2),
            )
            for key, (label, weight) in DIMENSION_METADATA.items()
            if key in cluster_dim_scores
        ]
        failure_clusters.append(
            ClusterInsightResponse(
                id=str(c.id),
                cluster_id=c.cluster_id,
                label=c.label,
                size=c.size,
                representative_error=c.representative_error,
                member_test_ids=c.member_test_ids or [],
                cohesion_score=c.cohesion_score,
                criticality_level=_criticality_from_cluster_size(c.size),
                dimension_scores=cluster_score_objects,
            ).model_dump()
        )

    # ── 6. Baseline diff — via run_diff_service (deterministic) ─────────────
    what_changed = None
    try:
        env_sensitivity = dim_scores_raw.get("env_sensitivity") if dim_scores_raw else None
        what_changed = await get_baseline_diff(
            run=run,
            db=db,
            flaky_count=flaky_count,
            env_sensitivity=env_sensitivity,
        )
    except Exception as exc:
        logger.warning("Failed to compute baseline diff for run %s: %s", run_id, exc)
        _partial_errors.append("baseline_diff_unavailable")

    # ── 7. Defect candidates — persisted, or the heuristic while the LLM build runs ─
    defect_candidates, defect_candidates_pending = await _load_or_build_defect_candidates(
        run_id=run_id,
        failure_clusters=failure_clusters,
        top_analyses=top_analyses,
        db=db,
    )

    # ── 8. Pipeline stages (pipeline_run already fetched in parallel) ────────
    pipeline_stages: list[dict] = []
    pipeline_exec_meta: Optional[dict] = None

    if pipeline_run:
        pipeline_exec_meta = pipeline_run.execution_metadata
        stages_result = await db.execute(
            select(AgentStageResult)
            .where(AgentStageResult.pipeline_run_id == pipeline_run.id)
            .order_by(AgentStageResult.started_at)
        )
        pipeline_stages = [
            {
                "stage_name": s.stage_name,
                "status": s.status,
                "started_at": s.started_at.isoformat() if s.started_at else None,
                "completed_at": s.completed_at.isoformat() if s.completed_at else None,
                "skipped_reason": s.skipped_reason,
                "execution_path": s.execution_path,
                "fallback_used": s.fallback_used,
            }
            for s in stages_result.scalars().all()
        ]

    # Determine all_green flag from stage metadata
    all_green = (run.failed_tests or 0) == 0 and (run.broken_tests or 0) == 0
    if pipeline_exec_meta:
        skipped = pipeline_exec_meta.get("skipped_stages", [])
        all_green = all_green or "root_cause_analysis" in skipped

    # ── 9. Role-aware action hints ───────────────────────────────────────────
    from app.services.role_actions_service import generate_role_actions, merge_role_actions

    # Determine top category
    top_category = (
        max(category_breakdown, key=lambda category: category_breakdown[category])
        if category_breakdown
        else "UNKNOWN"
    )

    # Project already fetched in parallel above
    project_owner_map = project_obj.component_owner_map if project_obj else None

    summary_role_actions: dict[str, str] = {}
    if structured_summary and structured_summary.get("layer4_action_plan"):
        hints = structured_summary["layer4_action_plan"].get("owner_hints", {})
        summary_role_actions = {k: hints.get(k, "") for k in ("qa", "developer", "sre", "release_manager")}

    role_actions = merge_role_actions(
        generate_role_actions(
            failure_category=top_category,
            component_owner_map=project_owner_map,
        ),
        summary_role_actions,
    )

    # ── 10. Enriched Provenance (Epic 4) ─────────────────────────────────────
    from app.services.evidence_service import build_enriched_provenance  # noqa: PLC0415

    actual_fallback = fallback_used or bool(pipeline_exec_meta and pipeline_exec_meta.get("fallback_used"))
    provenance = build_enriched_provenance(
        pipeline_meta=pipeline_exec_meta,
        analyses=top_analyses,
        clusters=failure_clusters,
        has_baseline=what_changed is not None,
        has_release_decision=release_decision is not None,
        fallback_used=actual_fallback,
        generated_at=generated_at,
    )

    # ── Enrich executive_panel with live data ──────────────────────────
    apply_stored_release_signal(structured_summary, release_decision)
    if structured_summary and structured_summary.get("executive_panel"):
        panel = structured_summary["executive_panel"]
        panel.setdefault("metrics", {})["failure_clusters"] = len(failure_clusters)
        if what_changed:
            panel["baseline_comparison"] = {
                "pass_rate_delta": round(float(what_changed.get("pass_rate_delta") or 0), 1),
                "new_failures": len(what_changed.get("new_failures", [])),
                "resolved": len(what_changed.get("resolved_failures", [])),
                "classification": what_changed.get("regression_classification", "unclassified"),
            }

    result = {
        "run": run_summary,
        "structured_summary": structured_summary,
        "failure_clusters": failure_clusters,
        "category_breakdown": category_breakdown,
        "affected_suites": affected_suites,
        "top_analyses": top_analyses[:20],
        "avg_confidence": avg_confidence,
        "release_decision": release_decision,
        "role_actions": role_actions,
        "pipeline_stages": pipeline_stages,
        "intelligence_available": structured_summary is not None or bool(failure_clusters),
        "all_green": all_green,
        "dimension_scores": dimension_scores,
        "what_changed_since_last_good_run": what_changed,
        "defect_candidates": defect_candidates,
        # True while the LLM-written candidates are still being built in the
        # background: ``defect_candidates`` is the heuristic until then, and
        # ``save_snapshot`` does not cache the payload.
        "defect_candidates_pending": defect_candidates_pending,
        "summary_modes": summary_modes,
        "provenance": provenance,
        "partial_errors": _partial_errors if _partial_errors else None,
        "deep_pipeline_status": deep_pipeline_status,
    }
    if decision_report_pipeline_run_id is not None:
        result["_decision_report_pipeline_run_id"] = decision_report_pipeline_run_id
        result["_decision_report_evidence_bundle_sha256"] = (
            decision_report_evidence_bundle_sha256
        )
    return result



def _serialize_persisted_candidate(c) -> dict:
    return {
        "cluster_id": c.cluster_id,
        "label": c.title or c.cluster_id,
        "severity_hint": c.severity or "HIGH",
        "failure_category": c.failure_category or "UNKNOWN",
        "confidence": int(c.composite_score * 100) if c.composite_score else 0,
        "recommended_actions": [],
        "status": c.status,
        "duplicate_detected": c.is_duplicate,
        "duplicate_defect_id": str(c.duplicate_of) if c.duplicate_of else None,
        "promoted_defect_id": str(c.promoted_defect_id) if c.promoted_defect_id else None,
        "composite_score": c.composite_score,
        "evidence_bundle": c.evidence_bundle or {},
    }


# The LLM-backed defect-candidate build runs OFF the request path.
#
# It used to run inside ``GET /runs/{id}/intelligence`` on a cold cache: the
# request session held its connection while a second session made up to five
# LLM calls, and each call's cost-cap check took a third. The production pool
# is THREE connections per worker (``db/postgres.py``), so three runs opened
# at once held them all, every other request waited out the 30 s pool timeout,
# and the first thing to need a connection -- the token revocation check --
# answered 503 "revocation store unavailable" (reference K3s install, 2026-10-13).
#
# Now a cold read answers with the heuristic candidates and schedules the
# build: one per run (in flight), one at a time per worker (the slot is taken
# before the session opens, so a queued build costs a coroutine, not a
# connection), and not again for an hour after an attempt that persisted
# nothing -- otherwise every view of such a run would pay for five LLM calls.
_DEFECT_BUILD_SLOT = asyncio.Semaphore(1)
_DEFECT_BUILD_IN_FLIGHT: set[str] = set()
_DEFECT_BUILD_FINISHED_AT: dict[str, float] = {}
_DEFECT_BUILD_RETRY_SECONDS = 3600.0
# The event loop keeps only weak references to its tasks.
_DEFECT_BUILD_TASKS: set[asyncio.Task] = set()


def _schedule_defect_candidate_build(run_id: uuid.UUID, failure_clusters: list[dict]) -> bool:
    """Start the background build for ``run_id`` unless one is running or was
    attempted within the retry window. True while a build is in flight."""
    key = str(run_id)
    if key in _DEFECT_BUILD_IN_FLIGHT:
        return True
    now = time.monotonic()
    finished_at = _DEFECT_BUILD_FINISHED_AT.get(key)
    if finished_at is not None and now - finished_at < _DEFECT_BUILD_RETRY_SECONDS:
        return False
    for stale_key in [k for k, t in _DEFECT_BUILD_FINISHED_AT.items() if now - t >= _DEFECT_BUILD_RETRY_SECONDS]:
        del _DEFECT_BUILD_FINISHED_AT[stale_key]
    _DEFECT_BUILD_IN_FLIGHT.add(key)
    task = asyncio.get_running_loop().create_task(
        _build_defect_candidates_in_background(run_id, _first_unique_clusters(failure_clusters))
    )
    _DEFECT_BUILD_TASKS.add(task)
    task.add_done_callback(_DEFECT_BUILD_TASKS.discard)
    return True


async def _build_defect_candidates_in_background(
    run_id: uuid.UUID, failure_clusters: list[dict],
) -> None:
    """Build and persist the candidates for ``run_id``. Never raises."""
    key = str(run_id)
    try:
        async with _DEFECT_BUILD_SLOT:
            await _build_and_persist_defect_candidates(run_id, failure_clusters)
    except Exception as exc:  # noqa: BLE001 -- a background build must not crash the worker
        logger.warning("Background defect candidate build failed for run %s: %s", run_id, exc)
    finally:
        _DEFECT_BUILD_IN_FLIGHT.discard(key)
        _DEFECT_BUILD_FINISHED_AT[key] = time.monotonic()


async def _build_and_persist_defect_candidates(
    run_id: uuid.UUID,
    failure_clusters: list[dict],
) -> list[dict]:
    """Command-path helper: open a **dedicated write session**, compute the
    top candidates via the real promotion service, persist them, and return
    the serialized result.

    Runs only in the background build (``_build_defect_candidates_in_background``),
    never inside a request: it holds its session across the LLM calls.
    """
    from app.db.postgres import AsyncSessionLocal
    from app.models.postgres import DefectCandidate as DefectCandidateModel
    from app.services.defect_promotion_service import get_defect_candidate

    results: list[dict] = []

    # Each candidate is committed on its own: one the database refuses (the
    # LLM wrote a field as an object, 2026-10-14) used to roll back the whole
    # run's batch, silently, while the build still returned the lost rows.
    async with AsyncSessionLocal() as write_db:
        try:
            for cluster in _first_unique_clusters(failure_clusters):
                cluster_id = cluster["cluster_id"]
                try:
                    candidate = await get_defect_candidate(str(run_id), cluster_id, write_db)
                    write_db.add(DefectCandidateModel(
                        run_id=run_id,
                        cluster_id=cluster_id,
                        title=candidate.get("title", "")[:500],
                        description=candidate.get("description", ""),
                        severity=candidate.get("severity", "HIGH"),
                        component=candidate.get("component"),
                        owner_team=candidate.get("owner_team"),
                        is_duplicate=candidate.get("duplicate_detected", False),
                        duplicate_of=uuid.UUID(candidate["duplicate_defect_id"]) if candidate.get("duplicate_defect_id") else None,
                        evidence_bundle=candidate.get("evidence_bundle"),
                        criticality_scores=candidate.get("criticality_scores"),
                        composite_score=candidate.get("composite_score", 0.0),
                        failure_category=candidate.get("failure_category"),
                        member_count=candidate.get("member_count", 0),
                        status="pending",
                    ))
                    await write_db.commit()
                    results.append({
                        "cluster_id": cluster_id,
                        "label": candidate.get("title", cluster.get("label", "")),
                        "severity_hint": candidate.get("severity", "HIGH"),
                        "failure_category": candidate.get("failure_category", "UNKNOWN"),
                        "confidence": int((candidate.get("composite_score") or 0) * 100),
                        "recommended_actions": [],
                        "status": "pending",
                        "duplicate_detected": candidate.get("duplicate_detected", False),
                        "duplicate_defect_id": candidate.get("duplicate_defect_id"),
                        "promoted_defect_id": None,
                        "composite_score": candidate.get("composite_score"),
                        "evidence_bundle": candidate.get("evidence_bundle", {}),
                    })
                except Exception as exc:
                    await write_db.rollback()
                    logger.warning(
                        "Defect candidate for run %s cluster %s not saved: %s: %s",
                        run_id, cluster_id, type(exc).__name__, str(exc)[:300],
                    )
        except Exception as exc:
            logger.warning("Full defect candidate generation failed: %s", exc)
            await write_db.rollback()

    return results


def _first_unique_clusters(failure_clusters: list[dict], limit: int = 5) -> list[dict]:
    """The first ``limit`` clusters with distinct ids. A run analysed twice
    lists a cluster id once per pipeline run; building it twice would store
    two candidates for one cluster."""
    seen: set[str] = set()
    unique: list[dict] = []
    for cluster in failure_clusters:
        cluster_id = cluster.get("cluster_id") or ""
        if cluster_id and cluster_id not in seen:
            seen.add(cluster_id)
            unique.append(cluster)
            if len(unique) == limit:
                break
    return unique


async def _load_or_build_defect_candidates(
    run_id: uuid.UUID,
    failure_clusters: list[dict],
    top_analyses: list[dict],
    db: AsyncSession,
) -> tuple[list[dict], bool]:
    """
    Load persisted defect candidates for this run; on a cold cache, schedule
    the LLM-backed build in the background and answer with the heuristic.

    **Pure read** on the caller's ``db`` session, and no LLM call: see the
    comment above ``_DEFECT_BUILD_SLOT`` for why the build never runs here.

    Returns ``(candidates, pending)``; ``pending`` is True while a background
    build is in flight, so the caller does not cache the heuristic answer.
    """
    from app.models.postgres import DefectCandidate as DefectCandidateModel

    if not failure_clusters:
        return [], False

    # ── 1. Cache hit: return persisted candidates ──────────────────────────
    try:
        persisted_result = await db.execute(
            select(DefectCandidateModel)
            .where(DefectCandidateModel.run_id == run_id)
            .order_by(DefectCandidateModel.composite_score.desc().nulls_last())
            .limit(10)
        )
        persisted = persisted_result.scalars().all()

        if persisted:
            return [_serialize_persisted_candidate(c) for c in persisted], False
    except Exception as exc:
        # A failed read is not an empty one: building now could duplicate
        # rows that exist. Answer with the heuristic and leave the cache be.
        logger.warning("Failed to load persisted defect candidates: %s", exc)
        return _build_fallback_candidates(failure_clusters, top_analyses), False

    # ── 2. Cache miss: build in the background, heuristic for this answer ──
    pending = _schedule_defect_candidate_build(run_id, failure_clusters)
    return _build_fallback_candidates(failure_clusters, top_analyses), pending


def _build_fallback_candidates(
    failure_clusters: list[dict],
    top_analyses: list[dict],
) -> list[dict]:
    """Lightweight heuristic fallback when the promotion service is unavailable."""
    candidates = []
    for cluster in failure_clusters[:5]:
        criticality = cluster.get("criticality_level", "MEDIUM")
        severity_hint = "CRITICAL" if criticality in ("CRITICAL", "HIGH") else "MAJOR"

        failure_category = "UNKNOWN"
        best_confidence = 0
        for a in top_analyses:
            if a.get("test_case_id") in (cluster.get("member_test_ids") or []):
                score = a.get("confidence_score") or 0
                if score > best_confidence:
                    best_confidence = score
                    failure_category = a.get("failure_category", "UNKNOWN")

        candidates.append(DefectCandidate(
            cluster_id=cluster.get("cluster_id", ""),
            label=cluster.get("label", ""),
            severity_hint=severity_hint,
            failure_category=failure_category,
            confidence=best_confidence,
            recommended_actions=[],
        ).model_dump())

    return candidates


async def get_run_mode_summary(
    run_id: uuid.UUID,
    mode: str,
    db: AsyncSession,
    mongo_db: Any,
) -> dict:
    """
    Return a mode-specific summary view (developer | manager | executive).

    Developer mode: emphasis on layer3_evidence (stack traces, log anomalies, data sources),
                    layer4 fix recommendations, and analysis confidence.
    Manager mode:   emphasis on layer1 executive summary, criticality, release impact,
                    and layer4 immediate mitigation.
    Executive:      short layer1 summary + release recommendation.

    For developer/manager modes: checks mode_variants cache in MongoDB.
    If not cached, assembles context from stored layers and renders on-demand, then caches.

    Falls back to a deterministic summary from PostgreSQL when MongoDB has no document.
    """
    valid_modes = {"developer", "manager", "executive"}
    if mode not in valid_modes:
        mode = "executive"

    # Try MongoDB first
    summary_doc = await mongo_db[Collections.RUN_SUMMARIES].find_one(
        {"test_run_id": str(run_id)}
    )

    if summary_doc:
        summary_doc.pop("_id", None)
        layer1 = summary_doc.get("layer1_executive_summary") or summary_doc.get(
            "executive_summary"
        )
        layer2 = summary_doc.get("layer2_incident_view")
        layer3 = summary_doc.get("layer3_evidence_pack")
        layer4 = summary_doc.get("layer4_action_plan")
        citations = summary_doc.get("citations", [])
        provenance = summary_doc.get("provenance")

        # For developer/manager modes, check mode_variants cache then generate on-demand
        if mode in ("developer", "manager"):
            cached_variant = (summary_doc.get("mode_variants") or {}).get(mode)
            if not cached_variant:
                cached_variant = await _generate_and_cache_mode_variant(
                    run_id=run_id,
                    mode=mode,
                    summary_doc=summary_doc,
                    mongo_db=mongo_db,
                    db=db,
                )

            if cached_variant:
                # Build similar_failures from layer3 if present
                similar_failures_raw = []
                if isinstance(layer3, dict):
                    similar_failures_raw = [
                        {"test_name": s}
                        for s in (layer3.get("similar_historical_failures") or [])
                        if s
                    ]
                variant_citations = cached_variant.get("citations", [])
                return {
                    "test_run_id": str(run_id),
                    "mode": mode,
                    "executive_summary": cached_variant.get("headline")
                    or cached_variant.get("executive_summary")
                    or layer1,
                    "markdown_report": _variant_to_markdown(cached_variant, mode),
                    "layer1_executive": layer1,
                    "layer2_incident": layer2,
                    "layer3_evidence": layer3,
                    "layer4_action_plan": layer4,
                    "fallback_used": bool(cached_variant.get("fallback_used")),
                    "generated_at": summary_doc.get("generated_at"),
                    "citations": variant_citations,
                    "similar_failures": similar_failures_raw,
                    "provenance": provenance,
                }

        if mode == "developer":
            markdown = _render_developer_markdown(layer1, layer2, layer3, layer4)
        elif mode == "manager":
            markdown = _render_manager_markdown(layer1, layer2, layer4)
        else:
            markdown = _render_executive_markdown(layer1, layer2)

        # Extract similar_failures from layer3
        similar_failures_list: list[dict] = []
        if isinstance(layer3, dict):
            similar_failures_list = [
                {"test_name": s}
                for s in (layer3.get("similar_historical_failures") or [])
                if s
            ]

        return {
            "test_run_id": str(run_id),
            "mode": mode,
            "executive_summary": layer1,
            "markdown_report": markdown,
            "layer1_executive": layer1,
            "layer2_incident": layer2,
            "layer3_evidence": layer3 if mode == "developer" else None,
            "layer4_action_plan": layer4,
            "fallback_used": bool(summary_doc.get("fallback_used", False)),
            "generated_at": summary_doc.get("generated_at"),
            "citations": citations,
            "similar_failures": similar_failures_list,
            "provenance": provenance,
        }

    # Fallback: build deterministic summary from PostgreSQL data
    from app.core.metrics import summary_fallback_total  # noqa: PLC0415
    from app.services.run_summary_service import build_fallback_summary_with_origin  # noqa: PLC0415

    summary_fallback_total.labels(mode=mode).inc()

    built = await build_fallback_summary_with_origin(db, str(run_id))
    if not built:
        raise ValueError(f"TestRun {run_id} not found")
    fallback, quotes_model_text = built

    return {
        "test_run_id": str(run_id),
        "mode": mode,
        "executive_summary": fallback.executive_summary,
        "markdown_report": fallback.markdown_report,
        "layer1_executive": fallback.executive_summary,
        "layer2_incident": None,
        "layer3_evidence": None,
        "layer4_action_plan": None,
        "fallback_used": True,
        # Read and removed by the route: the review envelope's AI flag.
        "fallback_quotes_model_text": quotes_model_text,
        "generated_at": fallback.generated_at,
        "citations": [],
        "similar_failures": [],
        "provenance": None,
    }


async def _generate_and_cache_mode_variant(
    run_id: uuid.UUID,
    mode: str,
    summary_doc: dict,
    mongo_db: Any,
    db: Optional[AsyncSession] = None,
) -> dict | None:
    """
    Generate a mode-specific summary variant using REAL run data from PostgreSQL,
    enriched with MongoDB layers for evidence and context.

    ROI-03: Replaces the old lossy reconstruction that used placeholder values
    (pass_rate=0, branch="unknown") with actual database facts.
    """
    from app.services.summary_assembler import assemble_context  # noqa: PLC0415
    from app.services.summary_renderer import (  # noqa: PLC0415
        render_developer_summary,
        render_manager_summary,
    )

    layer2 = summary_doc.get("layer2_incident_view") or {}
    layer3 = summary_doc.get("layer3_evidence_pack") or {}
    layer4 = summary_doc.get("layer4_action_plan") or {}

    # ── Fetch REAL run data from PostgreSQL ───────────────────────────────────
    run_data = {
        "build_number": summary_doc.get("build_number", "unknown"),
        "branch": "unknown",
        "total_tests": 0,
        "failed_tests": 0,
        "pass_rate": 0.0,
    }

    run_project_id = None
    if db is not None:
        try:
            run_result = await db.execute(select(TestRun).where(TestRun.id == run_id))
            run = run_result.scalar_one_or_none()
            if run:
                run_project_id = run.project_id
                run_data = {
                    "build_number": run.build_number or "unknown",
                    "branch": run.branch or "unknown",
                    "total_tests": run.total_tests or 0,
                    "failed_tests": run.failed_tests or 0,
                    "pass_rate": run.pass_rate or 0.0,
                }
        except Exception as exc:
            logger.warning("Failed to fetch run data for mode variant: %s", exc)

    # ── Fetch REAL analyses from PostgreSQL ───────────────────────────────────
    analyses_data: dict = {}
    if db is not None:
        try:
            analyses_result = await db.execute(
                select(AIAnalysis)
                .join(TestCase, AIAnalysis.test_case_id == TestCase.id)
                .where(TestCase.test_run_id == run_id)
                .limit(20)
            )
            for a in analyses_result.scalars().all():
                cat = _stringify_model_value(a.failure_category)
                analyses_data[str(a.test_case_id)] = {
                    "failure_category": cat,
                    "root_cause_summary": a.root_cause_summary or "",
                    "confidence_score": a.confidence_score or 50,
                    "is_flaky": bool(a.is_flaky),
                    "recommended_actions": a.recommended_actions or [],
                    "evidence_references": a.evidence_references or [],
                }
        except Exception as exc:
            logger.debug("Failed to fetch analyses for mode variant: %s", exc)

    # Fallback: extract from MongoDB layers if DB fetch produced nothing
    if not analyses_data:
        if isinstance(layer2, dict) and layer2.get("likely_cause"):
            analyses_data["_doc_cause"] = {
                "failure_category": layer2.get("criticality", "UNKNOWN"),
                "root_cause_summary": layer2.get("likely_cause", ""),
                "confidence_score": 70,
                "is_flaky": False,
                "recommended_actions": [],
                "evidence_references": [],
            }
        if isinstance(layer3, dict):
            for i, trace in enumerate((layer3.get("top_stack_traces") or [])[:3]):
                analyses_data[f"_trace_{i}"] = {
                    "failure_category": "UNKNOWN",
                    "root_cause_summary": "",
                    "confidence_score": 50,
                    "is_flaky": False,
                    "recommended_actions": [],
                    "evidence_references": [{"source": "stack_trace", "excerpt": str(trace)[:300]}],
                }

    # ── Fetch REAL release decision ──────────────────────────────────────────
    release_inputs = None
    if db is not None:
        try:
            rel_result = await db.execute(
                select(ReleaseDecision).where(ReleaseDecision.test_run_id == run_id)
            )
            rel = rel_result.scalar_one_or_none()
            if rel:
                release_inputs = {
                    "recommendation": rel.recommendation,
                    "risk_score": rel.risk_score,
                    "blocking_issues": rel.blocking_issues or [],
                }
        except Exception:
            pass

    # Fallback from layer4
    if release_inputs is None and isinstance(layer4, dict):
        owner_hints = layer4.get("owner_hints") or {}
        rm_hint = owner_hints.get("release_manager", "")
        if rm_hint:
            release_inputs = {"recommendation": rm_hint.split("—")[0].strip()}

    # ── Fetch REAL clusters ──────────────────────────────────────────────────
    clusters_data = None
    if db is not None:
        try:
            clusters_result = await db.execute(
                select(FailureCluster)
                .where(FailureCluster.test_run_id == run_id, is_current_snapshot())
                .order_by(FailureCluster.size.desc())
                .limit(10)
            )
            raw_clusters = clusters_result.scalars().all()
            if raw_clusters:
                clusters_data = [
                    {"cluster_id": c.cluster_id, "label": c.label, "size": c.size,
                     "representative_error": c.representative_error}
                    for c in raw_clusters
                ]
        except Exception:
            pass

    # Similar failures from layer3
    similar_failures = [
        {"test_name": s}
        for s in (layer3.get("similar_historical_failures") or [])
        if s
    ]

    assembled = assemble_context(
        run_data=run_data,
        anomalies=[],
        analyses=analyses_data,
        clusters=clusters_data,
        release_decision=release_inputs,
        similar_failures=similar_failures,
    )

    from app.services.llm_cost_reservation import cost_budget_scope  # noqa: PLC0415

    try:
        # Re-audit R-B45-1: charged to the run's project.
        with cost_budget_scope(run_project_id):
            if mode == "developer":
                variant = await render_developer_summary(assembled)
            else:
                variant = await render_manager_summary(assembled)
    except Exception as exc:
        logger.warning("On-demand mode variant generation failed: %s", exc)
        return None

    # Cache in MongoDB
    try:
        await mongo_db[Collections.RUN_SUMMARIES].update_one(
            {"test_run_id": str(run_id)},
            {"$set": {f"mode_variants.{mode}": variant}},
        )
    except Exception as exc:
        logger.warning("Failed to cache mode variant: %s", exc)

    return variant


def _variant_to_markdown(variant: dict, mode: str) -> str:
    """Convert a mode variant dict to a markdown string."""
    sections: list[str] = []
    if mode == "developer":
        if variant.get("headline"):
            sections.append(f"## Summary\n{variant['headline']}")
        if variant.get("root_cause_analysis"):
            sections.append(f"## Root Cause\n{variant['root_cause_analysis']}")
        if variant.get("fix_recommendations"):
            recs = "\n".join(f"- {r}" for r in variant["fix_recommendations"])
            sections.append(f"## Fix Recommendations\n{recs}")
        if variant.get("validation_steps"):
            steps = "\n".join(f"- {s}" for s in variant["validation_steps"])
            sections.append(f"## Validation Steps\n{steps}")
        if variant.get("similar_historical_context"):
            sections.append(f"## Historical Context\n{variant['similar_historical_context']}")
    elif mode == "manager":
        if variant.get("executive_summary"):
            sections.append(f"## Executive Summary\n{variant['executive_summary']}")
        if variant.get("release_recommendation"):
            sections.append(
                f"## Release Recommendation\n{variant['release_recommendation']}"
            )
        if variant.get("key_risks"):
            risks = "\n".join(f"- {r}" for r in variant["key_risks"])
            sections.append(f"## Key Risks\n{risks}")
        if variant.get("recommended_decisions"):
            decisions = "\n".join(f"- {d}" for d in variant["recommended_decisions"])
            sections.append(f"## Recommended Decisions\n{decisions}")
    return "\n\n".join(s for s in sections if s).strip()


def _render_developer_markdown(layer1: Any, layer2: Any, layer3: Any, layer4: Any) -> str:
    sections: list[str] = []
    if layer1:
        sections.append(f"## Summary\n{layer1}")
    if layer2:
        sections.append(
            f"## What Failed\n"
            f"**Likely cause:** {layer2.get('likely_cause', '—')}\n"
            f"**Scope:** {layer2.get('scope', '—')}\n"
            f"**Criticality:** {layer2.get('criticality', '—')}"
        )
    if layer3:
        traces = "\n".join(f"```\n{t}\n```" for t in (layer3.get("top_stack_traces") or []))
        anomalies = "\n".join(f"- {a}" for a in (layer3.get("log_anomalies") or []))
        sources = ", ".join(layer3.get("data_sources_used") or [])
        sections.append(
            f"## Evidence Pack\n"
            f"**Data sources:** {sources or '—'}\n\n"
            + (f"**Stack traces:**\n{traces}\n\n" if traces else "")
            + (f"**Log anomalies:**\n{anomalies}" if anomalies else "")
        )
    if layer4:
        recs = "\n".join(f"- {r}" for r in (layer4.get("fix_recommendations") or []))
        steps = "\n".join(f"- {s}" for s in (layer4.get("validation_steps") or []))
        sections.append(
            f"## Fix Recommendations\n{recs or '—'}\n\n"
            f"## Validation Steps\n{steps or '—'}"
        )
    return "\n\n".join(s for s in sections if s).strip()


def _render_manager_markdown(layer1: Any, layer2: Any, layer4: Any) -> str:
    sections: list[str] = []
    if layer1:
        sections.append(f"## Executive Summary\n{layer1}")
    if layer2:
        sections.append(
            f"## Impact\n"
            f"**Criticality:** {layer2.get('criticality', '—')}\n"
            f"**Release impact:** {layer2.get('release_impact') or '—'}\n"
            f"**Scope:** {layer2.get('scope', '—')}"
        )
    if layer4:
        mitigation = layer4.get("immediate_mitigation", "")
        rollback = layer4.get("rollback_guidance", "")
        sections.append(
            "## Recommended Actions\n"
            + (f"**Immediate:** {mitigation}\n\n" if mitigation else "")
            + (f"**Rollback guidance:** {rollback}" if rollback else "")
        )
    return "\n\n".join(s for s in sections if s).strip()


def _render_executive_markdown(layer1: Any, layer2: Any) -> str:
    sections: list[str] = []
    if layer1:
        sections.append(f"## Summary\n{layer1}")
    if layer2:
        sections.append(
            f"**Criticality:** {layer2.get('criticality', '—')} | "
            f"**Release impact:** {layer2.get('release_impact') or '—'}"
        )
    return "\n\n".join(s for s in sections if s).strip()
