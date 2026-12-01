"""The read-only triage projection matches retained, same-project records."""

from datetime import datetime, timezone
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.models.postgres import TestCase as Execution, TestRun as Run
from app.services.triage_evidence_service import load_triage_evidence


OBSERVED = datetime(2026, 11, 24, 10, tzinfo=timezone.utc)
FINGERPRINT = "same-fingerprint-in-both-projects"


class _ReadSession:
    def __init__(self, connection):
        self.connection = connection

    async def execute(self, statement):
        assert statement.is_select
        return self.connection.execute(statement)


@pytest.fixture
def history():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        for ddl in (
            "CREATE TABLE test_runs (id CHAR(32), project_id CHAR(32), build_number TEXT, created_at DATETIME)",
            "CREATE TABLE test_cases (id CHAR(32), test_run_id CHAR(32), test_fingerprint TEXT)",
            "CREATE TABLE ai_analysis (id CHAR(32), test_case_id CHAR(32), failure_category TEXT, created_at DATETIME)",
            "CREATE TABLE ai_analysis_versions (id CHAR(32), test_case_id CHAR(32), test_run_id CHAR(32), "
            "project_id CHAR(32), test_fingerprint TEXT, failure_category TEXT, trigger TEXT, "
            "analysis_mode TEXT, created_at DATETIME)",
            "CREATE TABLE ai_feedback (id CHAR(32), analysis_id CHAR(32), test_case_id CHAR(32), "
            "corrected_category TEXT, corrected_root_cause TEXT, rating TEXT, source TEXT, created_at DATETIME)",
        ):
            connection.execute(text(ddl))
        yield connection
    engine.dispose()


def _failure(project_id=None, build="current"):
    run = Run(id=uuid4(), project_id=project_id or uuid4(), build_number=build, created_at=OBSERVED)
    failure = Execution(
        id=uuid4(),
        test_run_id=run.id,
        test_fingerprint=FINGERPRINT,
        status="FAILED",
        failure_category="FLAKY",
        failure_category_source="analysis",
    )
    return run, failure


def _record_history(connection, project, build, category, *, correction=None):
    run, failure = _failure(project, build)
    analysis_id, analysis_version_id, feedback_id = uuid4(), uuid4(), uuid4()
    identifiers = {
        "run": run.id.hex,
        "project": project.hex,
        "build": build,
        "failure": failure.id.hex,
        "fingerprint": FINGERPRINT,
        "analysis": analysis_id.hex,
        "category": category,
        "mutable_category": correction or category,
        "analysis_version": analysis_version_id.hex,
        "feedback": feedback_id.hex,
        "correction": correction,
    }
    connection.execute(
        text("INSERT INTO test_runs VALUES (:run, :project, :build, '2026-11-23 10:00:00')"), identifiers
    )
    connection.execute(
        text("INSERT INTO test_cases VALUES (:failure, :run, :fingerprint)"), identifiers
    )
    connection.execute(
        text("INSERT INTO ai_analysis VALUES (:analysis, :failure, :mutable_category, '2026-11-23 10:01:00')"),
        identifiers,
    )
    connection.execute(
        text(
            "INSERT INTO ai_analysis_versions VALUES (:analysis_version, :failure, :run, :project, :fingerprint, "
            ":category, 'pipeline', 'rules', '2026-11-23 10:01:00')"
        ),
        identifiers,
    )
    if correction is not None:
        connection.execute(
            text(
                "INSERT INTO ai_analysis_versions VALUES (:new_version, :failure, :run, :project, :fingerprint, "
                ":correction, 'manual_analyze', 'human_corrected', '2026-11-23 10:03:00')"
            ),
            {**identifiers, "new_version": uuid4().hex},
        )
        connection.execute(
            text(
                "INSERT INTO ai_feedback VALUES (:feedback, :analysis, :failure, :correction, "
                "'Private correction prose', 'incorrect', 'manual', '2026-11-23 10:02:00')"
            ),
            identifiers,
        )
    return run, failure, analysis_version_id, feedback_id


@pytest.mark.asyncio
async def test_same_fingerprint_is_project_scoped_and_correction_links_are_live(history):
    run, failure = _failure()
    foreign_project = uuid4()
    own_run, own_failure, own_analysis, own_feedback = _record_history(
        history, run.project_id, "own-build", "FLAKY", correction="PRODUCT_BUG"
    )
    _record_history(history, foreign_project, "foreign-build", "INFRASTRUCTURE", correction="TEST_DATA")
    db = _ReadSession(history)

    result = await load_triage_evidence(db, failure, run)

    assert result.history_status == "conflicting"
    assert result.current_category == "FLAKY"
    assert result.classification_source == "analysis"
    assert [(source.kind, source.source_id) for source in result.sources] == [
        ("human_correction", own_feedback), ("prior_analysis", own_analysis)
    ]
    assert [source.category for source in result.sources] == ["PRODUCT_BUG", "FLAKY"]
    assert result.sources[0].run_id == own_run.id
    assert result.sources[0].test_case_id == own_failure.id
    assert result.sources[0].recorded_at.date().isoformat() == "2026-11-23"
    assert "foreign-build" not in result.model_dump_json()
    assert "Private correction prose" not in result.model_dump_json()

    history.execute(text("DELETE FROM ai_feedback WHERE id = :id"), {"id": own_feedback.hex})
    refreshed = await load_triage_evidence(db, failure, run)

    assert refreshed.history_status == "available"
    assert [source.source_id for source in refreshed.sources] == [own_analysis]


@pytest.mark.asyncio
async def test_current_and_newer_analysis_rows_are_not_prior_evidence(history):
    run, failure = _failure()
    _record_history(history, run.project_id, "current", "PRODUCT_BUG")
    history.execute(
        text("UPDATE test_runs SET created_at = '2026-11-25 10:00:00' WHERE build_number = 'current'")
    )
    db = _ReadSession(history)

    result = await load_triage_evidence(db, failure, run)

    assert result.history_status == "insufficient"
    assert result.sources == []
    assert result.build_number == "current"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_source", [None, "unexpected"])
async def test_legacy_classification_source_is_unknown(history, legacy_source):
    run, failure = _failure()
    failure.failure_category_source = legacy_source

    result = await load_triage_evidence(_ReadSession(history), failure, run)

    assert result.current_category == "FLAKY"
    assert result.classification_source is None


@pytest.mark.asyncio
async def test_failed_history_read_preserves_the_current_observation():
    run, failure = _failure()
    db = AsyncMock()
    db.execute.side_effect = SQLAlchemyError("simulated history lookup failure")

    result = await load_triage_evidence(db, failure, run)

    assert result.history_status == "unavailable"
    assert result.sources == []
    assert result.test_case_id == failure.id
    assert result.status == "FAILED"
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_route_rechecks_role_and_project_access_before_returning_history(monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.core.deps import get_current_active_user
    from app.db.postgres import get_db
    from app.models.postgres import UserRole
    from app.routers import analyze

    run, failure = _failure()
    user = SimpleNamespace(id=uuid4(), role=UserRole.QA_ENGINEER)
    membership_id = uuid4()
    db = AsyncMock()

    async def resolve(statement):
        query = str(statement)
        if "JOIN test_runs" in query:
            return SimpleNamespace(one_or_none=lambda: (failure, run))
        assert "FROM project_members" in query
        assert run.project_id in statement.compile().params.values()
        return SimpleNamespace(scalar_one_or_none=lambda: membership_id)

    db.execute.side_effect = resolve
    from app.models.triage_evidence_schemas import TriageEvidenceResponse

    load = AsyncMock(return_value=TriageEvidenceResponse(
        run_id=run.id,
        test_case_id=failure.id,
        build_number=run.build_number,
        status="FAILED",
        current_category=None,
        classification_source=None,
        history_status="insufficient",
        sources=[],
    ))
    monkeypatch.setattr(analyze, "load_triage_evidence", load)

    async def db_dependency():
        yield db

    async def user_dependency():
        return user

    app = FastAPI()
    app.include_router(analyze.router)
    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[get_current_active_user] = user_dependency
    path = f"/api/v1/analyze/{failure.id}/triage-evidence"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        allowed = await client.get(path)
        assert allowed.status_code == 200
        assert allowed.headers["cache-control"] == "private, no-store"
        assert allowed.json()["run_id"] == str(run.id)

        membership_id = None
        revoked = await client.get(path)
        assert revoked.status_code == 403
        assert "sources" not in revoked.json()

        user.role = UserRole.VIEWER
        wrong_role = await client.get(path)
        assert wrong_role.status_code == 403

    load.assert_awaited_once_with(db, failure, run)
