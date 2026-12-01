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


class RunAdvisoryScope(BaseModel):
    baseline_run_id: UUID | None
    target_run_id: UUID
    project_id: UUID | None = None
    suite_name: str | None = None
    branch: str | None = None
    environment: str | None = None
    baseline_commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")
    target_commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class RunAdvisoryDenominators(BaseModel):
    baseline_tests: int
    target_tests: int
    matched_tests: int


class RunAdvisorySignal(BaseModel):
    kind: SignalKind
    suite_name: str
    baseline_test_id: UUID | None = None
    target_test_id: UUID | None = None
    baseline_status: AdvisoryStatus | None = None
    target_status: AdvisoryStatus | None = None
    source_id: UUID
    observed_at: datetime | None = None
    affected_tests: int = 1
    retry_count: int | None = None


class RunAdvisoryResponse(BaseModel):
    state: Literal["ready", "no_signals", "insufficient"]
    scope: RunAdvisoryScope
    reason: InsufficientReason | None = None
    denominators: RunAdvisoryDenominators | None = None
    signals: list[RunAdvisorySignal] = Field(default_factory=list)
    total_signals: int = 0
