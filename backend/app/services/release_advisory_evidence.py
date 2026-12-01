"""Read-only advisory evidence about the runs referenced by a stored decision."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import ReleaseGateDecision, TestCase, TestRun, TestStatus
from app.services import release_gate_decision_service as decisions
from app.services.release_rollup_service import EVIDENCE_STATUSES, MAX_CASES, MAX_RUNS


def _utc(value: datetime) -> datetime:
    # The execution clock can be timezone-naive on older rows.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def _run_suite_counts(
    db: AsyncSession, matched_ids: list[uuid.UUID], suites: list[str],
) -> tuple[dict[str, dict[str, int]], bool]:
    if not matched_ids:
        return {}, False
    rows = (
        select(TestCase.suite_name, TestCase.status, TestCase.tags, TestCase.test_fingerprint)
        .where(TestCase.test_run_id.in_(matched_ids), TestCase.suite_name.in_(suites))
        .limit(MAX_CASES + 1)
        .subquery()
    )
    quarantined = func.coalesce(rows.c.tags.cast(JSONB).contains(["quarantined"]), False)
    counts = (
        await db.execute(
            select(
                rows.c.suite_name,
                func.count().label("observations"),
                func.count(rows.c.test_fingerprint.distinct()).label("distinct_tests"),
                func.count().filter(rows.c.status == TestStatus.SKIPPED.value).label("skipped"),
                func.count().filter(quarantined).label("quarantined"),
                func.count().filter(rows.c.status.in_(EVIDENCE_STATUSES), ~quarantined).label("exercised"),
            ).group_by(rows.c.suite_name)
        )
    ).all()
    if sum(row.observations for row in counts) > MAX_CASES:
        return {}, True
    return {row.suite_name: dict(row._mapping) for row in counts}, False


def _summarise_suites(
    suites: list[str], counts: dict[str, dict[str, int]], *, incomplete: bool,
) -> list[dict[str, Any]]:
    summary = []
    for name in suites:
        row = counts.get(name)
        status = "unknown" if incomplete else "missing"
        if row:
            if row["exercised"]:
                status = "observed"
            elif row["skipped"] or row["quarantined"]:
                status = "skipped_or_quarantined"
            else:
                status = "unmeasured"
        summary.append({
            "suite": name,
            "status": status,
            "observations": row["observations"] if row else None,
            "skipped": row["skipped"] if row else None,
            "quarantined": row["quarantined"] if row else None,
            "repeated_observations": (row["observations"] - row["distinct_tests"]) if row else None,
        })
    return summary


def _snapshot(decision: ReleaseGateDecision) -> dict[str, Any]:
    return {
        "id": str(decision.id),
        "verdict": decision.verdict,
        "decided_at": _utc(decision.created_at).isoformat() if decision.created_at else None,
        "blocking_reasons": decision.blocking_reasons or [],
        "evidence_count": decision.evidence_count,
        "ingestion_complete": decision.ingestion_complete,
    }


async def advisory_evidence(
    db: AsyncSession,
    *,
    release_id: uuid.UUID,
    project_id: uuid.UUID,
    commit: str,
    environment: str,
    suites: list[str],
    max_age_hours: int,
) -> dict[str, Any]:
    """Compare a caller's build scope to observed data for the recorded input run IDs.

    Run scope and suite counts are live reads on those IDs. They can change or
    disappear under retention. The verdict itself always comes from the stored
    decision and neither current membership nor observations can rewrite it.
    """
    suites = list(dict.fromkeys(suites))
    decision = await decisions.current_decision(db, release_id)
    result: dict[str, Any] = {
        "schema_version": 1,
        "release_id": str(release_id),
        "project_id": str(project_id),
        "expected": {"commit": commit.lower(), "environment": environment, "max_age_hours": max_age_hours},
        "decision": _snapshot(decision) if decision else None,
        "observation_source": "current_rows_for_stored_run_ids",
        "issues": [],
        "matching_run_ids": [],
        "suites": _summarise_suites(suites, {}, incomplete=True),
    }
    if decision is None:
        return {**result, "status": "never_evaluated"}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    decided_at = _utc(decision.created_at) if decision.created_at else None
    issues: list[str] = result["issues"]
    if decided_at is None:
        issues.append("unknown_decision_age")
    elif decided_at < cutoff:
        issues.append("stale_decision")
    elif decided_at > now:
        issues.append("future_decision")
    if decision.ingestion_complete is not True:
        issues.append("incomplete_or_unknown_ingestion")

    source_ids = decision.run_ids or []
    if not isinstance(source_ids, list) or not source_ids or len(source_ids) > MAX_RUNS:
        issues.append("unavailable_run_set")
        return {**result, "status": "insufficient"}
    if len(source_ids) == MAX_RUNS:
        # Rollups retain only MAX_RUNS input IDs and do not persist the
        # truncation marker, so this row cannot establish complete membership.
        issues.append("possibly_truncated_run_set")
        return {**result, "status": "insufficient" if decision.verdict == "NOT_EVALUATED" else "review_required"}
    try:
        run_ids = list(dict.fromkeys(uuid.UUID(value) for value in source_ids))
    except (TypeError, AttributeError, ValueError):
        issues.append("unavailable_run_set")
        return {**result, "status": "insufficient"}
    if len(run_ids) != len(source_ids):
        issues.append("duplicate_run_reference")

    runs = (
        await db.execute(
            select(TestRun.id, TestRun.commit_hash, TestRun.environment, TestRun.start_time, TestRun.updated_at)
            .where(TestRun.project_id == project_id, TestRun.id.in_(run_ids))
            .order_by(TestRun.id)
        )
    ).all()
    if len(runs) != len(run_ids):
        issues.append("unavailable_run")
    matches: list[uuid.UUID] = []
    scope_issues: set[str] = set()
    for run in runs:
        if decided_at and run.updated_at and _utc(run.updated_at) > decided_at:
            scope_issues.add("run_changed_after_decision")
        if not run.commit_hash or not run.environment:
            scope_issues.add("unknown_run_scope")
        if run.commit_hash and run.commit_hash.lower() != commit.lower():
            scope_issues.add("commit_mismatch")
        if run.environment and run.environment != environment:
            scope_issues.add("environment_mismatch")
        if run.commit_hash and run.commit_hash.lower() == commit.lower() and run.environment == environment:
            matches.append(run.id)
            if not run.start_time:
                scope_issues.add("unknown_run_age")
            else:
                started_at = _utc(run.start_time)
                if started_at < cutoff:
                    scope_issues.add("stale_run")
                elif started_at > now or (decided_at and started_at > decided_at):
                    scope_issues.add("invalid_run_chronology")
    if matches and len(matches) < len(runs):
        scope_issues.add("mixed_scope")
    issues.extend(sorted(scope_issues))
    result["matching_run_ids"] = [str(run_id) for run_id in matches]
    counts, capped = await _run_suite_counts(db, matches, suites)
    if capped:
        issues.append("suite_evidence_truncated")
    result["suites"] = _summarise_suites(
        suites, counts, incomplete=capped or not matches or len(runs) != len(run_ids),
    )
    if any(suite["status"] != "observed" for suite in result["suites"]):
        issues.append("required_suites_unproven")
    if any(suite["repeated_observations"] for suite in result["suites"]):
        issues.append("repeated_suite_observations")
    if decision.verdict == "NOT_EVALUATED":
        return {**result, "status": "insufficient"}
    return {**result, "status": "review_required" if issues else "observed_match"}
