"""
Two-run compare API — Tier 2 item 8.

The read endpoints compare accessible runs and attach only existing report
state. Report generation is an explicit write command with project permission
and API-key scope checks.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.deps import (
    _refuse_scoped_key_without_write_scope,
    get_current_active_user,
    get_db,
    holds_role_for_project_write,
    require_permission,
    resolve_project_scope,
)
from app.core.permissions import Permission, permission_refusal_detail
from app.models.postgres import TestRun, User, UserRole
from app.models.run_advisory_schemas import RunAdvisoryResponse
from app.models.schemas import RunCompareResponse
from app.services import run_advisory_service, run_compare_ai_service, run_compare_service
from app.services.activity.service import ActorRef, record as record_activity

router = APIRouter(prefix="/api/v1/runs", tags=["Run Compare"])
logger = structlog.get_logger("routers.run_compare")

_AI_REPORT_TIMEOUT_SECONDS = 60


@router.get(
    "/compare/advisory",
    response_model=RunAdvisoryResponse,
    summary="Read advisory evidence for two runs: skips, missing results, retries and recorded lifecycle changes",
)
async def compare_run_advisory(
    response: Response,
    right: uuid.UUID = Query(..., description="Target run: the later of the two runs."),
    left: Optional[uuid.UUID] = Query(
        None,
        description="Baseline run. When omitted, the answer is `insufficient` with reason `baseline_required`.",
    ),
    suite_name: Optional[str] = Query(
        None, max_length=500, description="Optional suite scope; matched case-insensitively.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Compare the stored results of a baseline run and a target run.

    Tests are matched by exact fingerprint within each suite. Quarantine
    approvals, quarantine releases and confirmed catalog retirements recorded
    after the baseline finished and up to the target's finish are added. The
    caller needs access to the project of each run (403 otherwise); an unknown
    run id is 404. Nothing is written and no model is called. The response is
    sent with `Cache-Control: private, no-store`.

    `state` is `ready` (signals found), `no_signals` or `insufficient`.
    `insufficient` carries one `reason` and no signals or denominators. Each run
    may hold at most 5,000 results. At most 50 signals are returned;
    `total_signals` is the full count.
    """
    response.headers["Cache-Control"] = "private, no-store"
    runs: dict[uuid.UUID, TestRun] = {}
    for run_id in dict.fromkeys((left, right)):
        if run_id is None:
            continue
        run = await db.scalar(
            select(TestRun)
            .options(load_only(
                TestRun.id, TestRun.project_id, TestRun.branch, TestRun.environment,
                TestRun.status, TestRun.end_time, TestRun.ingestion_complete,
                TestRun.total_tests, TestRun.skipped_tests, TestRun.ci_provider,
                TestRun.ci_repo, TestRun.jenkins_job, TestRun.commit_hash,
            ))
            .where(TestRun.id == run_id)
        )
        if run is None:
            raise HTTPException(status_code=404, detail="Comparison run not found")
        await resolve_project_scope(db, current_user, str(run.project_id))
        runs[run_id] = run
    return await run_advisory_service.compare_advisory(db, runs.get(left) if left else None, runs[right], suite_name)


@router.get("/compare", response_model=RunCompareResponse)
async def compare_two_runs(
    left: uuid.UUID,
    right: uuid.UUID,
    suite_name: Optional[str] = Query(None, description="Optional suite scope; matched case-insensitively"),
    include_ai_report: bool = Query(
        True,
        description=(
            "Attach an existing cached or queued AI comparison report; on a "
            "cache miss, ai_report is null. This GET never starts generation."
        ),
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """
    Compare two test runs and return per-test + aggregate deltas.

    Classifies every test whose status or duration differed between
    the two runs into buckets like ``new_failure``, ``fixed``,
    ``regressed``, ``duration_spike``. The response is sorted with
    the most urgent deltas first so the UI's default view surfaces
    regressions before wins.

    Args:
        left: UUID of the baseline ("before") run.
        right: UUID of the target ("after") run.
    """
    result, right_project = await _compare_selected_runs(
        db,
        current_user=current_user,
        left=left,
        right=right,
        suite_name=suite_name,
    )

    if include_ai_report:
        result["ai_report"] = await _cached_ai_report(
            db,
            project_id=right_project,
            left_run_id=left,
            right_run_id=right,
            suite_name=suite_name,
        )
    return result


@router.get("/compare/latest", response_model=RunCompareResponse)
async def compare_latest_suite_runs(
    suite_name: str = Query(..., min_length=1, description="Suite name; matched case-insensitively"),
    project_id: Optional[uuid.UUID] = Query(None),
    include_ai_report: bool = Query(
        True,
        description=(
            "Attach an existing cached or queued AI comparison report; on a "
            "cache miss, ai_report is null. This GET never starts generation."
        ),
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """
    Compare the latest completed run for a suite against the previous latest
    completed run for the same suite and branch.
    """
    scoped_project_id, allowed_project_ids = await resolve_project_scope(
        db,
        current_user,
        str(project_id) if project_id else None,
    )
    effective_project_id = scoped_project_id
    if effective_project_id is None:
        if allowed_project_ids is not None and len(allowed_project_ids) == 1:
            effective_project_id = next(iter(allowed_project_ids))
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="project_id is required when multiple projects are accessible",
            )

    try:
        previous, latest = await run_compare_service.resolve_latest_suite_pair(
            db,
            project_id=effective_project_id,
            suite_name=suite_name,
        )
        selection = {
            "mode": "latest_vs_previous",
            "scope": "suite",
            "suite_name": suite_name,
            "selection_reason": "Latest completed suite run compared with the previous completed run on the same branch.",
            "project_id": effective_project_id,
            "branch": latest.branch,
            "branch_mismatch": previous.branch != latest.branch,
            "release_name": None,
        }
        result = await run_compare_service.compare_runs(
            db,
            previous.id,
            latest.id,
            suite_name=suite_name,
            selection=selection,
            include_ai_analysis=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    if include_ai_report:
        result["ai_report"] = await _cached_ai_report(
            db,
            project_id=effective_project_id,
            left_run_id=previous.id,
            right_run_id=latest.id,
            suite_name=suite_name,
        )
    return result


@router.post("/compare/report", response_model=RunCompareResponse)
async def generate_run_compare_report(
    left: uuid.UUID,
    right: uuid.UUID,
    suite_name: Optional[str] = Query(None, description="Optional suite scope; matched case-insensitively"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.ANALYSIS_TRIGGER)),
):
    """Explicitly generate or retrieve the AI comparison report for two runs.

    A signed-in user needs effective ``analysis.trigger`` permission in the
    target project. A scoped API key additionally needs ``project:write`` (or
    ``project:admin``); legacy empty-scope keys keep their full-access behavior.
    Existing cached or queued reports are returned without starting duplicate
    work.
    """
    result, project_id = await _compare_selected_runs(
        db,
        current_user=current_user,
        left=left,
        right=right,
        suite_name=suite_name,
    )
    result["ai_report"] = await _generate_ai_report(
        db,
        result=result,
        project_id=project_id,
        left_run_id=left,
        right_run_id=right,
        suite_name=suite_name,
        current_user=current_user,
    )
    return result


async def _compare_selected_runs(
    db: AsyncSession,
    *,
    current_user: User,
    left: uuid.UUID,
    right: uuid.UUID,
    suite_name: Optional[str],
) -> tuple[dict, uuid.UUID]:
    """Build one explicit comparison after independently authorizing both runs."""
    if left == right:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="left and right must be different run ids",
        )

    # Resolve and authorize both ids before loading comparison details. This
    # avoids leaking project membership and is shared by the read and command.
    left_proj_row = await db.execute(
        select(TestRun.project_id).where(TestRun.id == left)
    )
    left_project = left_proj_row.scalar_one_or_none()
    if left_project is None:
        raise HTTPException(status_code=404, detail="Left run not found")
    await resolve_project_scope(db, current_user, str(left_project))

    right_proj_row = await db.execute(
        select(TestRun.project_id).where(TestRun.id == right)
    )
    right_project = right_proj_row.scalar_one_or_none()
    if right_project is None:
        raise HTTPException(status_code=404, detail="Right run not found")
    await resolve_project_scope(db, current_user, str(right_project))

    selection = None
    if suite_name:
        selection = {
            "mode": "explicit",
            "scope": "suite",
            "suite_name": suite_name,
            "selection_reason": "User explicitly selected two historical runs.",
            "project_id": right_project,
            "branch": None,
            "branch_mismatch": False,
            "release_name": None,
        }

    try:
        result = await run_compare_service.compare_runs(
            db,
            left,
            right,
            suite_name=suite_name,
            selection=selection,
            # AIH-03: the AI analysis diff of the two runs (left = baseline);
            # "different_projects" when they are not comparable.
            include_ai_analysis=True,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if suite_name:
        result["selection"]["branch"] = result["right"]["branch"]
        result["selection"]["branch_mismatch"] = result["left"]["branch"] != result["right"]["branch"]
    return result, right_project


async def _cached_ai_report(
    db: AsyncSession,
    *,
    project_id: uuid.UUID,
    left_run_id: uuid.UUID,
    right_run_id: uuid.UUID,
    suite_name: Optional[str],
) -> Optional[dict]:
    """Read the current report state without creating or changing it."""
    return await run_compare_ai_service.get_cached_report(
        db,
        project_id=project_id,
        left_run_id=left_run_id,
        right_run_id=right_run_id,
        suite_name=suite_name,
    )


async def _generate_ai_report(
    db: AsyncSession,
    *,
    result: dict,
    project_id: uuid.UUID,
    left_run_id: uuid.UUID,
    right_run_id: uuid.UUID,
    suite_name: Optional[str],
    current_user: User,
) -> dict:
    """Generate only after the command's credential and project checks pass.

    Generating a report is a paid model call charged to the project and a saved
    ``run_comparison_reports`` row. A scoped API key needs explicit write scope;
    every credential needs effective ``analysis.trigger`` in this project.
    """
    _refuse_scoped_key_without_write_scope(current_user)
    if not await holds_role_for_project_write(
        db,
        current_user,
        project_id,
        UserRole.QA_ENGINEER,
        Permission.ANALYSIS_TRIGGER,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=permission_refusal_detail(Permission.ANALYSIS_TRIGGER, in_project=True),
        )

    cached = await _cached_ai_report(
        db,
        project_id=project_id,
        left_run_id=left_run_id,
        right_run_id=right_run_id,
        suite_name=suite_name,
    )
    if cached:
        return cached

    user_id = current_user.id
    await record_activity(
        None,
        project_id=project_id,
        event_type="analysis.triggered",
        actor=ActorRef.from_user(current_user),
        entity_id=right_run_id,
        entity_label=f"run {str(right_run_id)[:8]}",
        target_type="run",
        target_id=str(left_run_id),
        context={"kind": "run_comparison"},
    )
    try:
        return await asyncio.wait_for(
            run_compare_ai_service.generate_and_save_report(
                db,
                project_id=project_id,
                left_run_id=left_run_id,
                right_run_id=right_run_id,
                suite_name=suite_name,
                compare_payload=result,
                created_by_user_id=user_id,
            ),
            timeout=_AI_REPORT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        await db.rollback()
        await run_compare_ai_service.mark_queued(
            db,
            project_id=project_id,
            left_run_id=left_run_id,
            right_run_id=right_run_id,
            suite_name=suite_name,
            compare_payload=result,
            created_by_user_id=user_id,
        )
        try:
            from app.worker.tasks import generate_run_compare_report
            generate_run_compare_report.delay(
                project_id=str(project_id),
                left_run_id=str(left_run_id),
                right_run_id=str(right_run_id),
                suite_name=suite_name,
            )
        except Exception as exc:
            logger.warning("run_compare_report_queue_failed", error=str(exc))
        return {
            "status": "queued",
            "executive_summary": "",
            "markdown_report": "",
            "risk_level": "LOW",
            "key_differences": [],
            "new_risks": [],
            "resolved_risks": [],
            "duration_concerns": [],
            "recommended_actions": [],
            "confidence": 0,
            "confidence_reason": "",
            "fallback_used": False,
            "message": "AI comparison report is taking longer than 60 seconds. It has been queued and will be saved here when ready.",
        }
