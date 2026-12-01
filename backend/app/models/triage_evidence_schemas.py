"""Read model for a failure and its retained classification evidence."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.models.postgres import FailureCategory, TestStatus


class TriageEvidenceSource(BaseModel):
    """A retained source record reachable through an authorized test result."""

    kind: Literal["human_correction", "prior_analysis"]
    source_id: UUID
    run_id: UUID
    test_case_id: UUID
    build_number: str
    category: FailureCategory
    recorded_at: datetime


class TriageEvidenceResponse(BaseModel):
    """Current observation and historical records, without a generated diagnosis."""

    run_id: UUID
    test_case_id: UUID
    build_number: str
    status: TestStatus
    current_category: FailureCategory | None
    classification_source: Literal["human", "analysis"] | None
    history_status: Literal["available", "insufficient", "conflicting", "unavailable"]
    sources: list[TriageEvidenceSource]
