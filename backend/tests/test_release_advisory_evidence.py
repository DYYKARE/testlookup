"""Advisory evidence preserves the decision and evaluates observed scope separately."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from sqlalchemy.dialects import postgresql

from app.services import release_advisory_evidence as evidence


@pytest.fixture
def inputs(monkeypatch):
    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id=uuid.uuid4(), commit_hash="a" * 40, environment="ci",
        start_time=now - timedelta(minutes=10), updated_at=now - timedelta(minutes=5),
    )
    decision = SimpleNamespace(
        id=uuid.uuid4(), verdict="GO", created_at=now, blocking_reasons=["recorded reason"],
        evidence_count=9, ingestion_complete=True, run_ids=[str(run.id)],
    )
    monkeypatch.setattr(evidence.decisions, "current_decision", AsyncMock(return_value=decision))
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [run])))
    counts = {
        "checkout": {
            "observations": 9, "distinct_tests": 9, "skipped": 0, "quarantined": 0, "exercised": 9,
        }
    }
    monkeypatch.setattr(evidence, "_run_suite_counts", AsyncMock(return_value=(counts, False)))
    request = {
        "release_id": uuid.uuid4(), "project_id": uuid.uuid4(), "commit": "A" * 40,
        "environment": "ci", "suites": ["checkout"], "max_age_hours": 24,
    }
    return db, decision, run, request


@pytest.mark.asyncio
async def test_advisory_match_returns_current_metadata_and_stored_decision(inputs):
    db, decision, run, request = inputs
    result = await evidence.advisory_evidence(db, **request)
    assert result["status"] == "observed_match"
    assert result["observation_source"] == "current_rows_for_stored_run_ids"
    assert result["decision"]["verdict"] == decision.verdict
    assert result["decision"]["id"] == str(decision.id)
    assert result["decision"]["blocking_reasons"] == decision.blocking_reasons
    assert result["matching_run_ids"] == [str(run.id)]
    assert result["suites"] == [{
        "suite": "checkout", "status": "observed", "observations": 9, "skipped": 0,
        "quarantined": 0, "repeated_observations": 0,
    }]
    stmt = db.execute.await_args.args[0]
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "test_runs.project_id =" in sql
    assert "test_runs.id IN" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "issue"),
    [
        ("commit_hash", "b" * 40, "commit_mismatch"),
        ("environment", "prod", "environment_mismatch"),
        ("environment", None, "unknown_run_scope"),
        ("start_time", None, "unknown_run_age"),
        ("start_time", datetime(2020, 1, 1), "stale_run"),
        ("start_time", datetime(2099, 1, 1, tzinfo=timezone.utc), "invalid_run_chronology"),
        ("updated_at", datetime(2099, 1, 1, tzinfo=timezone.utc), "run_changed_after_decision"),
    ],
)
async def test_mismatched_or_stale_observations_do_not_qualify(inputs, field, value, issue):
    db, _, run, request = inputs
    setattr(run, field, value)
    result = await evidence.advisory_evidence(db, **request)
    assert result["status"] == "review_required"
    assert issue in result["issues"]
    assert result["decision"]["verdict"] == "GO"


@pytest.mark.asyncio
@pytest.mark.parametrize("clock", ["future_decision", "decision_before_execution"])
async def test_advisory_refuses_impossible_chronology(inputs, clock):
    db, decision, run, request = inputs
    if clock == "future_decision":
        decision.created_at += timedelta(days=1)
        issue = "future_decision"
    else:
        decision.created_at = run.start_time - timedelta(minutes=1)
        run.updated_at = decision.created_at
        issue = "invalid_run_chronology"
    result = await evidence.advisory_evidence(db, **request)
    assert result["status"] == "review_required"
    assert result["issues"] == [issue]
    assert result["decision"]["verdict"] == "GO"



@pytest.mark.asyncio
async def test_mixed_build_and_duplicate_snapshot_ids_are_both_reported(inputs):
    db, decision, run, request = inputs
    other = SimpleNamespace(**{**vars(run), "id": uuid.uuid4(), "commit_hash": "b" * 40})
    decision.run_ids.extend([str(other.id), str(run.id)])
    db.execute.return_value.all = lambda: [run, other]
    result = await evidence.advisory_evidence(db, **request)
    assert result["status"] == "review_required"
    assert {"duplicate_run_reference", "mixed_scope", "commit_mismatch"} <= set(result["issues"])


@pytest.mark.asyncio
async def test_never_evaluated_is_distinct_from_stored_insufficient(inputs):
    db, decision, _, request = inputs
    decision.verdict = "NOT_EVALUATED"
    stored = await evidence.advisory_evidence(db, **request)
    evidence.decisions.current_decision.return_value = None
    db.execute.reset_mock()
    missing = await evidence.advisory_evidence(db, **request)
    assert stored["status"] == "insufficient"
    assert stored["decision"]["verdict"] == "NOT_EVALUATED"
    assert missing["status"] == "never_evaluated"
    assert missing["decision"] is None
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_suite_status_distinguishes_missing_skipped_quarantined_and_repeat(inputs):
    db, _, _, request = inputs
    request["suites"] = ["missing", "skipped", "quarantined"]
    evidence._run_suite_counts.return_value = ({
        "skipped": {"observations": 2, "distinct_tests": 1, "skipped": 2, "quarantined": 0, "exercised": 0},
        "quarantined": {
            "observations": 1, "distinct_tests": 1, "skipped": 0, "quarantined": 1, "exercised": 0,
        },
    }, False)
    result = await evidence.advisory_evidence(db, **request)
    assert [
        (s["status"], s["skipped"], s["quarantined"], s["repeated_observations"])
        for s in result["suites"]
    ] == [
        ("missing", None, None, None),
        ("skipped_or_quarantined", 2, 0, 1),
        ("skipped_or_quarantined", 0, 1, 0),
    ]
    assert set(result["issues"]) == {"required_suites_unproven", "repeated_suite_observations"}


@pytest.mark.asyncio
async def test_retention_deletion_keeps_verdict_but_makes_suite_observation_unknown(inputs):
    db, _, _, request = inputs
    db.execute.return_value.all = lambda: []
    evidence._run_suite_counts.return_value = ({}, False)
    result = await evidence.advisory_evidence(db, **request)
    assert result["decision"]["verdict"] == "GO"
    assert result["status"] == "review_required"
    assert "unavailable_run" in result["issues"]
    assert result["suites"][0]["status"] == "unknown"


def test_advisory_route_parses_expected_scope_without_writing(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import releases

    project_id = uuid.uuid4()
    release_id = uuid.uuid4()
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: project_id))
    )
    reader = AsyncMock(return_value={"schema_version": 1, "status": "never_evaluated"})
    monkeypatch.setattr(evidence, "advisory_evidence", reader)
    app = FastAPI()
    app.include_router(releases.router)
    route = next(
        route for route in releases.router.routes
        if route.path.endswith("/gate/evidence")
    )
    project_guard = next(dep.call for dep in route.dependant.dependencies if dep.name == "_")

    def authorized_project_access():
        return SimpleNamespace()

    app.dependency_overrides[releases.get_db] = lambda: db
    app.dependency_overrides[project_guard] = authorized_project_access
    client = TestClient(app)
    path = f"/api/v1/releases/{release_id}/gate/evidence"
    scope = {
        "project_id": str(project_id), "commit": "a" * 40, "environment": "ci",
        "suite": ["checkout", "payment"], "max_age_hours": 24,
    }
    response = client.get(path, params=scope)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {"schema_version": 1, "status": "never_evaluated"}
    reader.assert_awaited_once_with(
        db, release_id=release_id, project_id=project_id, commit="a" * 40,
        environment="ci", suites=["checkout", "payment"], max_age_hours=24,
    )
    reader.reset_mock()
    assert client.get(path, params={**scope, "project_id": str(uuid.uuid4())}).status_code == 409
    assert client.get(path, params={**scope, "commit": "short"}).status_code == 422
    assert client.get(path, params={**scope, "suite": [" "]}).status_code == 422
    reader.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapshot_at_run_cap_cannot_establish_complete_membership(inputs, monkeypatch):
    db, _, _, request = inputs
    monkeypatch.setattr(evidence, "MAX_RUNS", 1)
    result = await evidence.advisory_evidence(db, **request)
    assert result["status"] == "review_required"
    assert result["issues"] == ["possibly_truncated_run_set"]
    assert result["suites"][0]["status"] == "unknown"
    assert result["decision"]["verdict"] == "GO"
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_advisory_reads_do_not_record_another_gate_decision(inputs, monkeypatch):
    db, decision, _, request = inputs
    record = AsyncMock(side_effect=AssertionError("advisory reads must leave decision history unchanged"))
    monkeypatch.setattr(evidence.decisions, "record_decision", record)
    first = await evidence.advisory_evidence(db, **request)
    second = await evidence.advisory_evidence(db, **request)
    assert first == second
    assert first["decision"]["id"] == str(decision.id)
    assert all(call.args[0].is_select for call in db.execute.await_args_list)
    record.assert_not_awaited()
