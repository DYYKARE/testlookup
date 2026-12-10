"""Regression: a failed test blocks the release until it RUNS again.

The rollup keeps one "latest" status per test. Before this guard, latest meant the newest row whatever it said, so a
test that FAILED in one run stopped blocking as soon as a later run reported it SKIPPED, or with a status string the
server does not recognise (stored as UNKNOWN). Nothing had passed; the failing test had simply not been run, or had
been re-reported with a made-up status. The gate returned GO.

These tests drive the real ``build_rollup`` (query results faked, reduction and verdict real) and read the verdict.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import release_rollup_service as svc

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _run(run_id: str, hours: int = 0) -> SimpleNamespace:
    start = T0 + timedelta(hours=hours)
    return SimpleNamespace(id=run_id, start_time=start, created_at=start, project_id="p1")


def _case(run_id: str, fingerprint: str, status: str, tags=None):
    return (run_id, fingerprint, f"name-of-{fingerprint}", "ui", status, tags)


def _build(runs, cases) -> svc.ReleaseRollup:
    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return self

        def scalar_one_or_none(self):
            return self._rows[0] if self._rows else None

    class _Session:
        async def execute(self, stmt, *args, **kwargs):
            sql = " ".join(str(stmt).split())
            if "FROM releases" in sql:
                return _Rows(["p1"])
            if "FROM test_runs" in sql:
                return _Rows(sorted(runs, key=lambda r: (r.start_time, str(r.id))))
            if "release_test_run_links" in sql:
                return _Rows([(r.id, "explicit_name") for r in runs])
            if "FROM test_cases" in sql:
                return _Rows(list(cases))
            raise AssertionError(sql[:120])

    return asyncio.run(svc.build_rollup(_Session(), "rel-1"))


GREEN = [_case("r1", f"ok{i}", "PASSED") for i in range(6)]
RUNS = [_run("r1"), _run("r2", 1), _run("r3", 2)]


def test_control_a_failed_test_blocks():
    rollup = _build(RUNS[:1], GREEN + [_case("r1", "pay", "FAILED")])
    assert svc.decide(rollup)[0] == "NO_GO"


@pytest.mark.parametrize("first", ["FAILED", "BROKEN"])
@pytest.mark.parametrize("later", ["SKIPPED", "skipped", "weird-status", "", None, "UNKNOWN"])
def test_a_later_result_without_evidence_does_not_clear_a_failure(first, later):
    rollup = _build(RUNS[:2], GREEN + [_case("r1", "pay", first), _case("r2", "pay", later)])

    verdict, reasons = svc.decide(rollup)

    assert verdict == "NO_GO"
    assert any("pay" in reason and first in reason for reason in reasons)
    assert rollup.status_counts[first] == 1


def test_a_later_pass_still_clears_it():
    # Re-running a fixed test is how a release goes green; that must keep working.
    rollup = _build(RUNS[:2], GREEN + [_case("r1", "pay", "FAILED"), _case("r2", "pay", "PASSED")])
    assert svc.decide(rollup) == ("GO", [])


def test_skip_then_pass_and_pass_then_skip_behave_as_before():
    cleared = _build(RUNS, GREEN + [_case("r1", "pay", "FAILED"), _case("r2", "pay", "SKIPPED"), _case("r3", "pay", "PASSED")])
    assert svc.decide(cleared) == ("GO", [])
    # With no failure standing, the newest row still wins: a test skipped after passing reads SKIPPED.
    skipped = _build(RUNS[:2], GREEN + [_case("r1", "pay", "PASSED"), _case("r2", "pay", "SKIPPED")])
    assert skipped.latest_by_test[next(k for k in skipped.latest_by_test if "pay" in str(k))] == "SKIPPED"
    assert svc.decide(skipped) == ("GO", [])


def test_a_new_failure_after_a_skip_blocks():
    rollup = _build(RUNS[:2], GREEN + [_case("r1", "pay", "SKIPPED"), _case("r2", "pay", "FAILED")])
    assert svc.decide(rollup)[0] == "NO_GO"


def test_the_standing_failure_keeps_its_own_quarantine_mark():
    # Quarantined when it failed, merely skipped later: still set aside, as the approved quarantine intended.
    quarantined = _build(
        RUNS[:2], GREEN + [_case("r1", "pay", "FAILED", ["quarantined"]), _case("r2", "pay", "SKIPPED")]
    )
    assert svc.decide(quarantined) == ("GO", [])
    # Not quarantined when it failed: a later skipped row carrying the mark does not excuse the earlier failure.
    not_quarantined = _build(
        RUNS[:2], GREEN + [_case("r1", "pay", "FAILED"), _case("r2", "pay", "SKIPPED", ["quarantined"])]
    )
    assert svc.decide(not_quarantined)[0] == "NO_GO"


def test_non_evidence_statuses_are_exactly_the_complement_of_evidence():
    assert svc.NON_EVIDENCE_STATUSES | svc.EVIDENCE_STATUSES == set(svc.STATUSES)
    assert not svc.NON_EVIDENCE_STATUSES & svc.EVIDENCE_STATUSES
