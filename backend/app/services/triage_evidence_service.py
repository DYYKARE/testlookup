"""Read-only triage evidence from project-scoped, retained relational records."""

import logging
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import AIAnalysis, AIAnalysisVersion, AIFeedback, FailureCategory, FeedbackRating, TestCase, TestRun
from app.models.triage_evidence_schemas import TriageEvidenceResponse, TriageEvidenceSource
from app.services.memory_recall import MAX_PRIOR_ANALYSES

logger = logging.getLogger(__name__)


def _known_category(value: str | None) -> FailureCategory | None:
    try:
        category = FailureCategory(value)
    except ValueError:
        return None
    return category if category != FailureCategory.UNKNOWN else None


async def _retained_correction(
    db: AsyncSession, run: TestRun, fingerprint: str
) -> TriageEvidenceSource | None:
    # Join through the retained source result and its run on each read.
    # The triage view needs one correction's identity, not its free-form prose.
    row = (
        await db.execute(
            select(
                AIFeedback.id,
                AIFeedback.corrected_category,
                AIFeedback.created_at,
                TestCase.id.label("test_case_id"),
                TestRun.id.label("run_id"),
                TestRun.build_number,
            )
            .join(AIAnalysis, AIFeedback.analysis_id == AIAnalysis.id)
            .join(TestCase, AIAnalysis.test_case_id == TestCase.id)
            .join(TestRun, TestCase.test_run_id == TestRun.id)
            .where(
                AIFeedback.test_case_id == TestCase.id,
                TestRun.project_id == run.project_id,
                TestCase.test_fingerprint == fingerprint,
                AIFeedback.rating == FeedbackRating.INCORRECT,
                AIFeedback.corrected_category.isnot(None),
                AIFeedback.source.in_(("manual", "category_correction")),
            )
            .order_by(AIFeedback.created_at.desc(), AIFeedback.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    category = _known_category(row.corrected_category)
    if category is None:
        return None
    return TriageEvidenceSource(
        kind="human_correction",
        source_id=row.id,
        run_id=row.run_id,
        test_case_id=row.test_case_id,
        build_number=row.build_number,
        category=category,
        recorded_at=row.created_at,
    )


async def _prior_analyses(
    db: AsyncSession, run: TestRun, fingerprint: str
) -> list[TriageEvidenceSource]:
    # Feedback mutates the current analysis row. Only retained analysis
    # versions with an analysis trigger provide independent prior evidence.
    rows = (
        await db.execute(
            select(
                AIAnalysisVersion.id,
                AIAnalysisVersion.failure_category,
                AIAnalysisVersion.created_at,
                TestCase.id.label("test_case_id"),
                TestRun.id.label("run_id"),
                TestRun.build_number,
            )
            .join(TestCase, AIAnalysisVersion.test_case_id == TestCase.id)
            .join(TestRun, TestCase.test_run_id == TestRun.id)
            .where(
                TestRun.project_id == run.project_id,
                AIAnalysisVersion.project_id == run.project_id,
                AIAnalysisVersion.test_run_id == TestRun.id,
                AIAnalysisVersion.test_fingerprint == fingerprint,
                TestCase.test_fingerprint == fingerprint,
                TestRun.created_at < run.created_at,
                AIAnalysisVersion.trigger.in_(("pipeline", "manual_analyze")),
                or_(
                    AIAnalysisVersion.analysis_mode.is_(None),
                    AIAnalysisVersion.analysis_mode != "human_corrected",
                ),
                AIAnalysisVersion.failure_category.in_(
                    [category.value for category in FailureCategory if category != FailureCategory.UNKNOWN]
                ),
            )
            .order_by(TestRun.created_at.desc(), AIAnalysisVersion.created_at.desc(), AIAnalysisVersion.id)
            .limit(MAX_PRIOR_ANALYSES)
        )
    ).all()
    return [
        TriageEvidenceSource(
            kind="prior_analysis",
            source_id=row.id,
            run_id=row.run_id,
            test_case_id=row.test_case_id,
            build_number=row.build_number,
            category=FailureCategory(row.failure_category),
            recorded_at=row.created_at,
        )
        for row in rows
    ]


async def load_triage_evidence(
    db: AsyncSession, test_case: TestCase, run: TestRun
) -> TriageEvidenceResponse:
    """Read evidence after the caller has authorized the test case and its run."""
    category = _known_category(test_case.failure_category)
    source: Literal["human", "analysis"] | None = None
    if category is not None:
        if test_case.failure_category_source == "human":
            source = "human"
        elif test_case.failure_category_source == "analysis":
            source = "analysis"
    # Materialize current facts before a failed read can expire the ORM rows.
    result = TriageEvidenceResponse(
        run_id=run.id,
        test_case_id=test_case.id,
        build_number=run.build_number,
        status=test_case.status,
        current_category=category,
        classification_source=source,
        history_status="insufficient",
        sources=[],
    )
    fingerprint = test_case.test_fingerprint
    if not fingerprint:
        return result
    try:
        correction = await _retained_correction(db, run, fingerprint)
        previous = await _prior_analyses(db, run, fingerprint)
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Triage evidence history is unavailable")
        result.history_status = "unavailable"
        return result

    result.sources = [correction, *previous] if correction is not None else previous
    if result.sources:
        categories = {item.category for item in result.sources}
        if category is not None:
            categories.add(category)
        result.history_status = "conflicting" if len(categories) > 1 else "available"
    return result
