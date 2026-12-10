"""A release read only in part is never GO.

Over the rollup caps the gate used to decide on the rows it had read and record
GO. The rows past the cap were never looked at, so the verdict is
NOT_EVALUATED; a blocker found in the part that was read still blocks.
"""

from __future__ import annotations

import inspect

from app.services import release_rollup_service as svc
from app.services.release_rollup_service import ReleaseRollup, decide


def _rollup(statuses: dict[str, str], *, truncated: bool) -> ReleaseRollup:
    rollup = ReleaseRollup()
    rollup.latest_by_test = dict(statuses)
    rollup.truncated = truncated
    return rollup


def _passing(count: int = 50) -> dict[str, str]:
    return {f"suite::test_{i}": "PASSED" for i in range(count)}


def test_complete_rollup_of_passing_tests_is_go() -> None:
    assert decide(_rollup(_passing(), truncated=False)) == ("GO", [])


def test_truncated_rollup_of_passing_tests_is_not_evaluated() -> None:
    verdict, reasons = decide(_rollup(_passing(), truncated=True))
    assert verdict == "NOT_EVALUATED"
    assert len(reasons) == 1 and "only part" in reasons[0]


def test_truncated_rollup_with_a_failure_still_blocks() -> None:
    statuses = _passing()
    statuses["suite::broken"] = "FAILED"
    verdict, reasons = decide(_rollup(statuses, truncated=True))
    assert verdict == "NO_GO"
    assert reasons == ["suite::broken is FAILED"]


def test_run_cap_keeps_the_newest_runs() -> None:
    source = inspect.getsource(svc.build_rollup)
    assert "TestRun.start_time.desc()" in source
    assert "TestRun.start_time.asc()" not in source
