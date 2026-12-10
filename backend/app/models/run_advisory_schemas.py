"""Bounded, read-only run comparison evidence."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


AdvisoryStatus = Literal["PASSED", "FAILED", "BROKEN", "SKIPPED"]
SignalKind = Literal[
    "new_skip",
    "missing_test",
    "missing_suite",
    "retry_to_pass",
    "quarantine_approved",
    "quarantine_released",
    "inventory_retired",
]
InsufficientReason = Literal[
    "baseline_required",
    "different_projects",
    "branch_unknown",
    "branch_mismatch",
    "environment_unknown",
    "environment_mismatch",
    "run_incomplete",
    "baseline_order",
    "baseline_suite_missing",
    "no_shared_suites",
    "missing_suite_identity",
    "missing_test_identity",
    "unknown_test_status",
    "input_limit",
    "ci_lane_mismatch",
    "row_count_mismatch",
    "target_suite_unverified",
]

_COMMIT_SHA = r"^[0-9a-f]{40}([0-9a-f]{24})?$"
_COMMIT_SHA_TEXT = (
    "when it was recorded as a full 40- or 64-character hexadecimal SHA, in lower case; otherwise null. "
    "Always null when the state is `insufficient`."
)


class RunAdvisoryScope(BaseModel):
    baseline_run_id: UUID | None = Field(description="Baseline run (`left`); null when it was omitted.")
    target_run_id: UUID = Field(description="Target run (`right`).")
    project_id: UUID | None = Field(
        default=None, description="Project of both runs; null until the runs are known to share one.",
    )
    suite_name: str | None = Field(
        default=None, description="The requested suite scope; null for a whole-run comparison.",
    )
    branch: str | None = Field(
        default=None, description="Branch shared by both runs; null until they are known to match.",
    )
    environment: str | None = Field(
        default=None, description="Environment shared by both runs; null until they are known to match.",
    )
    baseline_commit_sha: str | None = Field(
        default=None, pattern=_COMMIT_SHA, description="The baseline run's commit " + _COMMIT_SHA_TEXT,
    )
    target_commit_sha: str | None = Field(
        default=None, pattern=_COMMIT_SHA, description="The target run's commit " + _COMMIT_SHA_TEXT,
    )


class RunAdvisoryDenominators(BaseModel):
    baseline_tests: int = Field(description="Baseline results in scope.")
    target_tests: int = Field(description="Target results in scope.")
    matched_tests: int = Field(description="Tests with the same fingerprint and the same suite in both runs.")


class RunAdvisorySignal(BaseModel):
    kind: SignalKind
    suite_name: str = Field(description="Suite of the result the signal is anchored on.")
    baseline_test_id: UUID | None = Field(
        default=None,
        description=(
            "Result id in the baseline run; null when the test has no result there. "
            "For `missing_suite` it is one sample result."
        ),
    )
    target_test_id: UUID | None = Field(
        default=None, description="Result id in the target run; null when the test has no result there.",
    )
    baseline_status: AdvisoryStatus | None = Field(
        default=None, description="Recorded status in the baseline run; null without a result there.",
    )
    target_status: AdvisoryStatus | None = Field(
        default=None, description="Recorded status in the target run; null without a result there.",
    )
    source_id: UUID = Field(
        description=(
            "Id of the record the signal rests on: a test result, the quarantine request "
            "(`quarantine_approved`) or the audit record (`quarantine_released`, `inventory_retired`)."
        ),
    )
    observed_at: datetime | None = Field(
        default=None,
        description="When the quarantine or retirement event was recorded; null for execution signals.",
    )
    affected_tests: int = Field(
        default=1, description="Baseline tests covered by the signal; more than 1 only for `missing_suite`.",
    )
    retry_count: int | None = Field(
        default=None, description="Retries the reporter recorded; set only for `retry_to_pass`.",
    )


class RunAdvisoryResponse(BaseModel):
    state: Literal["ready", "no_signals", "insufficient"] = Field(
        description="`ready` (signals found), `no_signals`, or `insufficient` (the pair could not be compared).",
    )
    scope: RunAdvisoryScope
    reason: InsufficientReason | None = Field(
        default=None,
        description="Why the pair could not be compared; set only when the state is `insufficient`.",
    )
    denominators: RunAdvisoryDenominators | None = Field(
        default=None,
        description="Counts behind the comparison; null when the state is `insufficient`.",
    )
    signals: list[RunAdvisorySignal] = Field(
        default_factory=list, description="At most 50 signals, sorted by kind, suite and source id.",
    )
    total_signals: int = Field(default=0, description="Signals found before the 50-signal cap.")
