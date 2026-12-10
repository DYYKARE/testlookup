"""Keep a release override attributable after its run is gone.

``release_decisions`` rows cascade with their run. A decision that a person
overrode (who, when, why, from which verdict to which) is audit evidence, and
deleting the run, purging it by retention or resetting the project removed it
with nothing left behind. Before the run rows go, each overridden decision is
copied into ``settings_audit_log``, which is never purged and does not cascade
with the project.
"""
from __future__ import annotations

import uuid
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import ReleaseDecision, SettingsAuditLog, TestRun

#: ``settings_audit_log.action`` of the copy.
OVERRIDE_RECORD_ACTION = "release_override_removed"
#: Why the run went: an explicit delete or a retention purge, or a project reset.
CAUSE_RUN_DELETED = "run_deleted"
CAUSE_PROJECT_RESET = "project_reset"


def _recorded_actor_name(decision: ReleaseDecision) -> Optional[str]:
    trail = decision.override_audit if isinstance(decision.override_audit, list) else []
    for entry in reversed(trail):
        if isinstance(entry, dict) and entry.get("actor_name"):
            return str(entry["actor_name"])[:200]
    return None


async def record_overrides_before_run_delete(
    db: AsyncSession,
    *,
    cause: str,
    run_ids: Optional[Iterable[uuid.UUID]] = None,
    project_id: Optional[uuid.UUID] = None,
) -> int:
    """Stage one audit row per overridden decision of the runs about to be deleted.

    Give ``run_ids`` or ``project_id`` (every run of the project). Stages only:
    the caller's transaction deletes the runs and commits, so the copy and the
    delete land together or not at all. Returns the number of rows staged.
    """
    query = (
        select(ReleaseDecision, TestRun.project_id, TestRun.build_number)
        .join(TestRun, TestRun.id == ReleaseDecision.test_run_id)
        .where(ReleaseDecision.overridden_by.is_not(None))
    )
    if run_ids is not None:
        ids = list(run_ids)
        if not ids:
            return 0
        query = query.where(ReleaseDecision.test_run_id.in_(ids))
    elif project_id is not None:
        query = query.where(TestRun.project_id == project_id)
    else:
        raise ValueError("run_ids or project_id is required")

    staged = 0
    for decision, run_project_id, build_number in (await db.execute(query)).all():
        overridden_at = decision.updated_at.isoformat() if decision.updated_at else ""
        db.add(
            SettingsAuditLog(
                setting_key=f"release_decision:{decision.test_run_id}",
                action=OVERRIDE_RECORD_ACTION,
                actor_id=decision.overridden_by,
                actor_name=_recorded_actor_name(decision),
                changed_fields=[
                    f"project_id={run_project_id}",
                    f"test_run_id={decision.test_run_id}",
                    f"build_number={build_number or ''}",
                    f"recommendation={decision.recommendation or ''}",
                    f"original_recommendation={decision.original_recommendation or ''}",
                    f"overridden_at={overridden_at}",
                    f"removed_by={cause}",
                ],
                reason=(decision.human_override or None) and str(decision.human_override)[:2000],
            )
        )
        staged += 1
    return staged
