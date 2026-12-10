"""
Release Readiness Router.

Exposes go/no-go release decisions produced by ReleaseRiskAgent, enriched with
Release Council context (cluster insights, baseline diff, override audit trail).
"""
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import governance_by_a_person, require_role, require_run_access
from app.db.postgres import get_db
from app.models.postgres import ReleaseDecision, TestRun, User, UserRole
from app.models.schemas import (
    ReleaseCouncilOverrideRequest,
    ReleaseCouncilResponse,
)
from app.services.activity.service import ActorRef, record as record_activity
from app.services.notification import gate_notifications
from app.services.release_council_service import (
    analysis_changed_since,
    apply_override,
    decision_evaluated_at,
    get_release_council,
)

logger = logging.getLogger("routers.release_readiness")

router = APIRouter(prefix="/api/v1/release-readiness", tags=["Release Readiness"])


# ── Legacy compact response (kept for backward compatibility) ────────────────

class ReleaseDecisionResponse(BaseModel):
    run_id: str
    recommendation: str
    risk_score: int
    blocking_issues: list[str]
    conditions_for_go: list[str]
    reasoning: Optional[str]
    human_override: Optional[str]
    pass_rate: Optional[float] = None
    build_number: Optional[str] = None


@router.get("/{run_id}", response_model=ReleaseCouncilResponse)
async def get_release_decision(
    run_id: uuid.UUID,
    allow_advisory: bool = Query(
        default=False,
        description=(
            "While the review gate is enforced, return ADVISORY_<value> for an "
            "unreviewed AI decision instead of PENDING_REVIEW."
        ),
    ),
    current_user: User = Depends(require_run_access()),
    # The request's own session: a second one per request starved the
    # 3-connection pool -- two concurrent loads waited the full 30 s
    # pool timeout (E2E 2026-10-10, /flaky; same shape here).
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieve the release readiness decision with full council context:
    dimension scores, linked cluster insights, baseline diff, open defects,
    and override audit trail.
    """
    if allow_advisory:
        role = getattr(current_user.role, "value", current_user.role)
        if role not in {UserRole.QA_LEAD.value, UserRole.ADMIN.value}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Advisory release values require the QA Lead role.",
            )
    council = await get_release_council(run_id, db)
    if not council:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No release decision found. Trigger deep investigation first.",
        )
    from app.services.report_distribution_policy import apply_release_review_gate

    review_context = (
        await db.execute(
            select(ReleaseDecision.pipeline_run_id, TestRun.project_id)
            .join(TestRun, TestRun.id == ReleaseDecision.test_run_id)
            .where(ReleaseDecision.test_run_id == run_id)
        )
    ).first()
    pipeline_run_id = review_context[0] if review_context is not None else None
    project_id = review_context[1] if review_context is not None else None
    response = await apply_release_review_gate(
        db,
        council,
        run_id=run_id,
        allow_advisory=allow_advisory,
        pipeline_run_id=pipeline_run_id,
        project_id=project_id,
        actor=current_user if allow_advisory else None,
    )
    if allow_advisory and response.recommendation.startswith("ADVISORY_"):
        await db.commit()
    # D-97: say when a person changed a test's category after this stored
    # decision read the run's analyses. Read-only; the decision is untouched.
    decided_at = None if council.synthesized else decision_evaluated_at(council)
    if decided_at is not None:
        # The decision's pipeline: its root-cause stage start is when the
        # analyses and corrections it scored were read (review F3).
        changed_at = await analysis_changed_since(db, run_id, decided_at, pipeline_run_id)
        if changed_at is not None:
            response = response.model_copy(
                update={"analysis_changed_since": True, "analysis_changed_at": changed_at}
            )
    return response


@router.post("/{run_id}/override", response_model=ReleaseCouncilResponse, dependencies=[Depends(governance_by_a_person)])
async def override_release_decision(
    run_id: uuid.UUID,
    body: ReleaseCouncilOverrideRequest,
    current_user: User = Depends(require_role(UserRole.QA_LEAD, allow_project_key=True)),
    _: User = Depends(require_run_access()),
    # The request's own session -- the guards' -- not a second one: the
    # handler used to open AsyncSessionLocal() while the guards held this,
    # two of a worker's three connections at once.
    db: AsyncSession = Depends(get_db),
):
    """
    Override the AI release decision (QA Lead only).
    Records the override in an immutable audit trail with before/after values.
    """
    if body.override_recommendation not in ("GO", "NO_GO", "CONDITIONAL_GO"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="override_recommendation must be GO, NO_GO, or CONDITIONAL_GO",
        )

    if not body.reason or not body.reason.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Override reason is required.",
        )

    council = await apply_override(
        run_id=run_id,
        override_recommendation=body.override_recommendation,
        reason=body.reason.strip(),
        actor=current_user,
        db=db,
    )
    if not council:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No release decision found for this run.",
        )
    # BL-03: drop the intelligence snapshot after a release override.
    # ``apply_override`` and ``stage_invalidate`` are both stage-only, so
    # the single commit below keeps the override and the invalidation
    # atomic.
    #
    # DELETE, not mark-stale. A human has just written GO -> NO_GO; a row
    # still saying GO must not be servable at all. Marking it stale leaves
    # it servable until a background refresh converges, and handing a
    # superseded GO to even one CI poller is exactly the defect.
    try:
        from app.services.intelligence_snapshot_service import stage_invalidate
        await stage_invalidate(db, run_id)
    except Exception:
        pass  # Non-blocking

    # The activity ledger is the cross-cutting "what happened in this
    # project" record, and a QA Lead reversing the product's own ship
    # recommendation is the action most likely to be asked about later. It
    # was the one release action missing from that ledger: the catalog has
    # declared ``release.decision_overridden`` all along and nothing ever
    # emitted it, while eleven other routers record activity — including
    # the review-accept path, for a far less consequential act.
    #
    # Staged, not committed, so it lands in the same transaction as the
    # override itself: an override that rolls back must not leave a ledger
    # entry claiming it happened.
    project_id = None
    try:
        project_id = (
            await db.execute(select(TestRun.project_id).where(TestRun.id == run_id))
        ).scalar_one_or_none()
        if project_id is not None:
            before_recommendation = council.original_recommendation
            await record_activity(
                db,
                project_id=project_id,
                event_type="release.decision_overridden",
                actor=ActorRef.from_user(current_user),
                entity_id=run_id,
                # D-100: the Activity log names the run by its build number,
                # not its raw id (the id stays in ``context``).
                entity_label=council.build_number or str(run_id),
                # The catalog template interpolates {recommendation}.
                context={
                    "recommendation": council.recommendation,
                    "run_id": str(run_id),
                    "reason": body.reason.strip(),
                },
                before={"recommendation": before_recommendation},
                after={"recommendation": council.recommendation},
                changed_fields=["recommendation"],
            )
    except Exception as exc:  # noqa: BLE001 — the committed override stands
        logger.warning(
            "release override activity record failed for run %s: %s", run_id, exc
        )

    # W09 NTF-01: an override INTO NO_GO stages "Quality gate failed" in this
    # same transaction (before the commit, so a rolled-back override announces
    # nothing). The stage runs in a SAVEPOINT and never raises.
    if project_id is not None:
        await gate_notifications.stage_override_no_go(
            db, run_id=run_id, project_id=project_id, council=council,
        )

    await db.commit()
    # D-99 / S-B-3: the invalidation above deleted the snapshot and cleared
    # ``test_runs.ai_recommendation``, the column behind the Runs list and its
    # ``?recommendation=`` filter. Rebuild it now, after the commit (so the
    # task reads the override), instead of waiting for someone to open the
    # run's Analysis tab. Queued only; the helper never raises.
    try:
        from app.worker.tasks import _enqueue_snapshot_rebuild  # noqa: PLC0415

        _enqueue_snapshot_rebuild(None, str(run_id))
    except Exception as exc:  # noqa: BLE001 — the committed override stands
        logger.warning("snapshot rebuild not queued for run %s: %s", run_id, exc)
    # Outbound ``release.decided`` for the override. It runs after the commit,
    # never before: a rolled-back override must not reach a subscriber. The
    # emitter opens its own session and never raises. The guard also covers a
    # failed import: once the override has committed, a 500 would invite a retry
    # that records a second override.
    try:
        from app.services.release_decision_webhook import (  # noqa: PLC0415
            TRIGGER_OVERRIDE,
            emit_release_decided,
        )

        committed_override = council.override_audit[-1]
        await emit_release_decided(
            run_id,
            trigger=TRIGGER_OVERRIDE,
            override_ordinal=len(council.override_audit),
            override_audit_timestamp=committed_override.timestamp,
            override_snapshot={
                "recommendation": council.recommendation,
                "risk_score": council.risk_score,
                "blocking_issues": list(council.blocking_issues or []),
                "conditions_for_go": list(council.conditions_for_go or []),
                "synthesized": bool(council.synthesized),
            },
        )
    except Exception as exc:  # noqa: BLE001 — the committed override stands
        logger.warning("release.decided webhook hook failed for run %s: %s", run_id, exc)
    return council
