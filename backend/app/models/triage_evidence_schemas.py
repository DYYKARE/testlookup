"""Read model for a failure and its retained classification evidence."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.postgres import FailureCategory, TestStatus


class TriageEvidenceSource(BaseModel):
    """A retained source record reachable through an authorized test result."""

    kind: Literal["human_correction", "prior_analysis"] = Field(
        description=(
            "`human_correction`: a person's recorded correction. "
            "`prior_analysis`: a retained analysis version from an earlier run."
        )
    )
    source_id: UUID = Field(
        description="Id of the feedback record (`human_correction`) or of the analysis version (`prior_analysis`)."
    )
    run_id: UUID = Field(description="Run of the test result the source belongs to.")
    test_case_id: UUID = Field(description="Test result the source belongs to.")
    build_number: str = Field(description="Build number of that run.")
    category: FailureCategory = Field(description="Category the source recorded. Never UNKNOWN.")
    recorded_at: datetime = Field(description="When the correction or the analysis version was stored.")


class TriageEvidenceResponse(BaseModel):
    """Current observation and historical records, without a generated diagnosis."""

    run_id: UUID = Field(description="Run of the requested test result.")
    test_case_id: UUID = Field(description="The requested test result.")
    build_number: str = Field(description="Build number of that run.")
    status: TestStatus = Field(description="Status of the test result: FAILED or BROKEN.")
    current_category: FailureCategory | None = Field(
        description="Category recorded on the test result. Null when none is recorded or it is UNKNOWN."
    )
    classification_source: Literal["human", "analysis"] | None = Field(
        description=(
            "Who set `current_category`. Null when there is no category or the result does not record who set it."
        )
    )
    history_status: Literal["available", "insufficient", "conflicting", "unavailable"] = Field(
        description=(
            "`available`: sources were found and every category agrees, `current_category` included when set. "
            "`conflicting`: the categories differ. `insufficient`: no source was found. "
            "`unavailable`: the history could not be read and `sources` is empty."
        )
    )
    sources: list[TriageEvidenceSource] = Field(
        description="The newest human correction, if any, then up to three prior analyses, newest run first."
    )
