"""Read-only advisory compare. Test identity comes from stored run fingerprints."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import (
    CanonicalTestCase,
    FlakyQuarantineRequest,
    SettingsAuditLog,
    TestCase,
    TestCaseAuditLog,
    TestRun,
)
from app.models.run_advisory_schemas import (
    AdvisoryStatus,
    InsufficientReason,
    RunAdvisoryDenominators,
    RunAdvisoryResponse,
    RunAdvisoryScope,
    RunAdvisorySignal,
    SignalKind,
)
from app.services.analytics_scope import effective_suite_expr
from app.services.run_compare_service import normalize_suite_name

MAX_INPUT_ROWS = 5_000
MAX_VISIBLE_SIGNALS = 50
_KNOWN_STATUSES = {"PASSED", "FAILED", "BROKEN", "SKIPPED"}
_FULL_COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class ObservedTest:
    id: UUID
    fingerprint: str
    suite: str | None
    status: str
    retry_count: int | None
    is_flaky_run: bool | None


@dataclass(frozen=True)
class QuarantineChange:
    fingerprint: str
    source_id: UUID
    observed_at: datetime
    approved: bool


def _insufficient(
    scope: RunAdvisoryScope, reason: InsufficientReason,
) -> RunAdvisoryResponse:
    return RunAdvisoryResponse(state="insufficient", reason=reason, scope=scope)


def _commit_sha(value: str | None) -> str | None:
    if value and _FULL_COMMIT_SHA.fullmatch(value):
        return value.lower()
    return None


async def _load_tests(
    db: AsyncSession, run: TestRun,
) -> list[ObservedTest]:
    suite = effective_suite_expr()
    stmt = (
        select(TestCase.id, TestCase.test_fingerprint, suite, TestCase.status,
               TestCase.retry_count, TestCase.is_flaky_run)
        .join(TestRun, TestRun.id == TestCase.test_run_id)
        .where(TestCase.test_run_id == run.id, TestRun.project_id == run.project_id)
    )
    rows = await db.execute(stmt.limit(MAX_INPUT_ROWS + 1))
    return [ObservedTest(*row) for row in rows]


async def _inventory_retirements(
    db: AsyncSession, baseline: TestRun, target: TestRun, fingerprints: set[str],
) -> dict[str, tuple[UUID, datetime]] | None:
    if not fingerprints:
        return {}
    audit = TestCaseAuditLog
    rows = await db.execute(
        select(CanonicalTestCase.test_fingerprint, audit.id, audit.created_at)
        .join(audit, audit.entity_id == CanonicalTestCase.id)
        .where(
            CanonicalTestCase.project_id == baseline.project_id,
            CanonicalTestCase.test_fingerprint.in_(fingerprints),
            audit.project_id == baseline.project_id,
            audit.entity_type == "automation_case",
            audit.action == "confirm_retirement",
            audit.created_at > baseline.end_time,
            audit.created_at <= target.end_time,
        )
        .order_by(audit.created_at.asc(), audit.id.asc())
        .limit(MAX_INPUT_ROWS + 1)
    )
    records = rows.all()
    if len(records) > MAX_INPUT_ROWS:
        return None
    return {fingerprint: (source_id, confirmed_at) for fingerprint, source_id, confirmed_at in records}


async def _quarantine_changes(
    db: AsyncSession, baseline: TestRun, target: TestRun, fingerprints: set[str],
) -> list[QuarantineChange] | None:
    start, end = baseline.end_time, target.end_time
    request = FlakyQuarantineRequest
    approvals = await db.execute(
        select(request.test_fingerprint, request.id, request.approved_at).where(
            request.project_id == baseline.project_id,
            request.test_fingerprint.in_(fingerprints),
            request.approved_at > start,
            request.approved_at <= end,
        ).limit(MAX_INPUT_ROWS + 1)
    )
    results = [
        QuarantineChange(fingerprint, source_id, at, approved=True)
        for fingerprint, source_id, at in approvals
    ]
    if len(results) > MAX_INPUT_ROWS:
        return None

    # "release" audit records are emitted by the explicit release action. The
    # workflow's mutable updated_at and quarantine_start cannot timestamp past
    # automatic transitions or indicate what a test runner actually enforced.
    candidate_rows = await db.execute(
        select(request.id, request.test_fingerprint).where(
            request.project_id == baseline.project_id,
            request.test_fingerprint.in_(fingerprints),
            request.approved_at <= end,
            request.updated_at > start,
        ).limit(MAX_INPUT_ROWS + 1)
    )
    candidates = {
        f"flaky_quarantine:{baseline.project_id}:{source_id}": fingerprint
        for source_id, fingerprint in candidate_rows
    }
    if len(candidates) > MAX_INPUT_ROWS:
        return None
    if not candidates:
        return results
    releases = await db.execute(
        select(SettingsAuditLog.setting_key, SettingsAuditLog.id, SettingsAuditLog.created_at)
        .where(
            SettingsAuditLog.setting_key.in_(candidates),
            SettingsAuditLog.action == "release",
            SettingsAuditLog.created_at > start,
            SettingsAuditLog.created_at <= end,
        ).limit(MAX_INPUT_ROWS + 1)
    )
    results.extend(
        QuarantineChange(candidates[key], source_id, at, approved=False)
        for key, source_id, at in releases
    )
    return results if len(results) <= MAX_INPUT_ROWS else None


def _execution_signal(
    kind: SignalKind,
    before: ObservedTest | None,
    after: ObservedTest | None,
    *,
    source_id: UUID | None = None,
    observed_at: datetime | None = None,
    affected_tests: int = 1,
    retry_count: int | None = None,
) -> RunAdvisorySignal:
    source_test = after if after is not None else before
    assert source_test is not None and source_test.suite is not None
    return RunAdvisorySignal(
        kind=kind,
        suite_name=source_test.suite,
        baseline_test_id=before.id if before else None,
        target_test_id=after.id if after else None,
        baseline_status=cast(AdvisoryStatus, before.status) if before else None,
        target_status=cast(AdvisoryStatus, after.status) if after else None,
        source_id=source_id or source_test.id,
        observed_at=observed_at,
        affected_tests=affected_tests,
        retry_count=retry_count,
    )


def _status_signals(
    before: dict[str, ObservedTest], after: dict[str, ObservedTest],
    retired: dict[str, tuple[UUID, datetime]],
) -> list[RunAdvisorySignal]:
    signals: list[RunAdvisorySignal] = []
    target_suites = {normalize_suite_name(test.suite) for test in after.values()}
    missing_suites: dict[str, list[ObservedTest]] = {}
    for fingerprint, left in before.items():
        right = after.get(fingerprint)
        if right and normalize_suite_name(left.suite) == normalize_suite_name(right.suite):
            if left.status != "SKIPPED" and right.status == "SKIPPED":
                signals.append(_execution_signal("new_skip", left, right))
            continue
        if fingerprint in retired:
            source_id, confirmed_at = retired[fingerprint]
            # A later restored test can go missing again. Historical
            # retirement provides context alongside the observed absence.
            signals.append(_execution_signal(
                "inventory_retired", left, None, source_id=source_id, observed_at=confirmed_at,
            ))
        suite_key = normalize_suite_name(left.suite)
        if suite_key in target_suites:
            signals.append(_execution_signal("missing_test", left, None))
        else:
            missing_suites.setdefault(suite_key, []).append(left)
    for tests in missing_suites.values():
        # Pick the same evidence anchor regardless of input order.
        first = min(tests, key=lambda test: test.id)
        signals.append(_execution_signal("missing_suite", first, None, affected_tests=len(tests)))
    for fingerprint, test in after.items():
        # The producer reported a retry and varying outcomes. Allure need
        # not retain the exact prior outcome; a failure is not inferred.
        if test.status == "PASSED" and test.is_flaky_run and (test.retry_count or 0) > 0:
            baseline_test = before.get(fingerprint)
            if baseline_test and normalize_suite_name(baseline_test.suite) != normalize_suite_name(test.suite):
                baseline_test = None
            signals.append(_execution_signal(
                "retry_to_pass", baseline_test, test, retry_count=test.retry_count,
            ))
    return signals


async def compare_advisory(
    db: AsyncSession, baseline: TestRun | None, target: TestRun, suite_name: str | None,
) -> RunAdvisoryResponse:
    """Call only after authorizing both runs. Never writes state or calls AI."""
    suite_name = (suite_name or "").strip() or None
    scope = RunAdvisoryScope(
        baseline_run_id=baseline.id if baseline else None, target_run_id=target.id, suite_name=suite_name,
    )
    if baseline is None:
        return _insufficient(scope, "baseline_required")
    if baseline.project_id != target.project_id:
        return _insufficient(scope, "different_projects")
    scope.project_id = baseline.project_id
    if baseline.id == target.id:
        return _insufficient(scope, "baseline_required")
    if not all((run.branch or "").strip() for run in (baseline, target)):
        return _insufficient(scope, "branch_unknown")
    if baseline.branch != target.branch:
        return _insufficient(scope, "branch_mismatch")
    scope.branch = target.branch
    if not all((run.environment or "").strip() for run in (baseline, target)):
        return _insufficient(scope, "environment_unknown")
    if baseline.environment != target.environment:
        return _insufficient(scope, "environment_mismatch")
    scope.environment = target.environment
    if any(
        (earlier or None) != (later or None)
        for earlier, later in (
            (baseline.ci_provider, target.ci_provider),
            (baseline.ci_repo, target.ci_repo),
            (baseline.jenkins_job, target.jenkins_job),
        )
    ):
        return _insufficient(scope, "ci_lane_mismatch")
    baseline_end, target_end = baseline.end_time, target.end_time
    if baseline_end is None or target_end is None or any(
        run.ingestion_complete is not True or not run.total_tests
        or not (
            run.status in {"PASSED", "FAILED"}
            or (run.status == "STOPPED" and run.skipped_tests == run.total_tests)
        )
        for run in (baseline, target)
    ):
        return _insufficient(scope, "run_incomplete")
    if baseline_end >= target_end:
        return _insufficient(scope, "baseline_order")

    if max(baseline.total_tests, target.total_tests) > MAX_INPUT_ROWS:
        return _insufficient(scope, "input_limit")
    left_rows = await _load_tests(db, baseline)
    right_rows = await _load_tests(db, target)
    if max(len(left_rows), len(right_rows)) > MAX_INPUT_ROWS:
        return _insufficient(scope, "input_limit")
    if any(
        len(rows) != run.total_tests
        or sum(test.status == "SKIPPED" for test in rows) != run.skipped_tests
        for rows, run in ((left_rows, baseline), (right_rows, target))
    ):
        return _insufficient(scope, "row_count_mismatch")
    if any(not normalize_suite_name(test.suite) for test in (*left_rows, *right_rows)):
        return _insufficient(scope, "missing_suite_identity")

    suite_key = normalize_suite_name(suite_name)
    left_suites = {normalize_suite_name(test.suite) for test in left_rows}
    right_suites = {normalize_suite_name(test.suite) for test in right_rows}
    shared_suites = left_suites & right_suites
    # A shared CI job and a peer suite are the available evidence that an
    # entirely absent suite was in the target's intended comparison scope.
    can_compare_absent_suites = bool((baseline.jenkins_job or "").strip() and shared_suites)
    if suite_key:
        if suite_key not in left_suites:
            return _insufficient(scope, "baseline_suite_missing")
        if suite_key not in right_suites and not can_compare_absent_suites:
            return _insufficient(scope, "target_suite_unverified")
        left_rows = [test for test in left_rows if normalize_suite_name(test.suite) == suite_key]
        right_rows = [test for test in right_rows if normalize_suite_name(test.suite) == suite_key]
    elif not shared_suites:
        return _insufficient(scope, "no_shared_suites")
    elif left_suites - right_suites and not can_compare_absent_suites:
        return _insufficient(scope, "target_suite_unverified")

    if any(test.status not in _KNOWN_STATUSES for test in (*left_rows, *right_rows)):
        return _insufficient(scope, "unknown_test_status")
    left = {test.fingerprint: test for test in left_rows}
    right = {test.fingerprint: test for test in right_rows}
    if (
        len(left) != len(left_rows) or len(right) != len(right_rows)
        or any(not (fingerprint or "").strip() for fingerprint in left.keys() | right.keys())
    ):
        return _insufficient(scope, "missing_test_identity")

    retired = await _inventory_retirements(db, baseline, target, left.keys() - right.keys())
    if retired is None:
        return _insufficient(scope, "input_limit")
    quarantine = await _quarantine_changes(db, baseline, target, left.keys() | right.keys())
    if quarantine is None:
        return _insufficient(scope, "input_limit")
    signals = _status_signals(left, right, retired)
    for change in quarantine:
        signals.append(_execution_signal(
            "quarantine_approved" if change.approved else "quarantine_released",
            left.get(change.fingerprint), right.get(change.fingerprint),
            source_id=change.source_id, observed_at=change.observed_at,
        ))
    signals.sort(key=lambda item: (item.kind, normalize_suite_name(item.suite_name), item.source_id))
    scope.baseline_commit_sha = _commit_sha(baseline.commit_hash)
    scope.target_commit_sha = _commit_sha(target.commit_hash)
    return RunAdvisoryResponse(
        state="ready" if signals else "no_signals",
        scope=scope,
        denominators=RunAdvisoryDenominators(
            baseline_tests=len(left), target_tests=len(right),
            matched_tests=sum(
                normalize_suite_name(left[fp].suite) == normalize_suite_name(right[fp].suite)
                for fp in left.keys() & right.keys()
            ),
        ),
        signals=signals[:MAX_VISIBLE_SIGNALS],
        total_signals=len(signals),
    )
