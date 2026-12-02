"""Advisory comparison fixtures cover the exact identities and read boundary."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Column, MetaData, Table
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import postgres as pg

from app.routers import run_compare
from app.services import run_advisory_service as advisory

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

BASE = datetime(2026, 5, 1, tzinfo=timezone.utc)
PROJECT = uuid4()


def _run(**overrides):
    fields = {
        "id": uuid4(),
        "project_id": PROJECT,
        "branch": "main",
        "environment": "linux",
        "ci_provider": "jenkins",
        "ci_repo": "owner/repo",
        "jenkins_job": "full",
        "commit_hash": None,
        "status": "PASSED",
        "end_time": BASE,
        "total_tests": 1,
        "skipped_tests": 0,
        "ingestion_complete": True,
    }
    return SimpleNamespace(**(fields | overrides))


def _row(fingerprint, suite="auth", status="PASSED", retries=None, flaky=None):
    return advisory.ObservedTest(uuid4(), fingerprint, suite, status, retries, flaky)


def _evidence(monkeypatch, left, right, retired=None, changes=()):
    monkeypatch.setattr(advisory, "_load_tests", AsyncMock(side_effect=[left, right]))
    monkeypatch.setattr(advisory, "_inventory_retirements", AsyncMock(return_value=retired or {}))
    monkeypatch.setattr(advisory, "_quarantine_changes", AsyncMock(return_value=changes))


@pytest.mark.asyncio
async def test_labelled_run_evidence_distinguishes_the_seven_signals(monkeypatch):
    left = [
        _row("new skip"), _row("old skip", status="SKIPPED"),
        _row("no result"), _row("retry"), _row("quarantine"),
        _row("retired"), _row("suite missing", suite="suite b"),
    ]
    right = [
        _row("new skip", suite="AUTH", status="SKIPPED"),
        _row("old skip", status="SKIPPED"), _row("retry", retries=2, flaky=True),
        _row("quarantine"), _row("ordinary", retries=5, flaky=False),
    ]
    retired_id = uuid4()
    quarantine_id, release_id = uuid4(), uuid4()
    _evidence(
        monkeypatch, left, right, {"retired": (retired_id, BASE)},
        [advisory.QuarantineChange("quarantine", quarantine_id, BASE, True),
         advisory.QuarantineChange("quarantine", release_id, BASE, False)],
    )
    baseline, target = _run(total_tests=len(left), skipped_tests=1), _run(
        total_tests=len(right), skipped_tests=2, end_time=BASE + timedelta(seconds=1),
    )
    result = await advisory.compare_advisory(None, baseline, target, None)
    assert result.state == "ready"
    assert result.denominators.model_dump() == {
        "baseline_tests": 7, "target_tests": 5, "matched_tests": 4,
    }
    kinds = {signal.kind: signal for signal in result.signals}
    assert result.total_signals == 8
    assert len(kinds) == 7
    assert kinds["new_skip"].target_test_id == right[0].id
    # A historical retirement does not resolve the present absence, since
    # the catalog case could have returned between the compared runs.
    assert {signal.baseline_test_id for signal in result.signals if signal.kind == "missing_test"} == {
        left[2].id, left[5].id,
    }
    assert kinds["missing_suite"].baseline_test_id == left[-1].id
    assert kinds["inventory_retired"].source_id == retired_id
    assert kinds["retry_to_pass"].retry_count == 2
    assert kinds["quarantine_approved"].source_id == quarantine_id
    assert kinds["quarantine_released"].source_id == release_id
    _evidence(
        monkeypatch, left[::-1], right[::-1], {"retired": (retired_id, BASE)},
        [advisory.QuarantineChange("quarantine", release_id, BASE, False),
         advisory.QuarantineChange("quarantine", quarantine_id, BASE, True)],
    )
    assert await advisory.compare_advisory(None, baseline, target, None) == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"project_id": uuid4()}, "different_projects"),
        ({"branch": "release"}, "branch_mismatch"),
        ({"environment": None}, "environment_unknown"),
        ({"environment": "windows"}, "environment_mismatch"),
        ({"ci_repo": "other/repo"}, "ci_lane_mismatch"),
        ({"jenkins_job": "smoke-only"}, "ci_lane_mismatch"),
        ({"ci_provider": None}, "ci_lane_mismatch"),
        ({"ci_repo": None}, "ci_lane_mismatch"),
        ({"jenkins_job": None}, "ci_lane_mismatch"),
        ({"ingestion_complete": False}, "run_incomplete"),
        ({"ingestion_complete": None}, "run_incomplete"),
        ({"end_time": BASE}, "baseline_order"),
        ({"total_tests": advisory.MAX_INPUT_ROWS + 1}, "input_limit"),
    ],
)
async def test_incompatible_inputs_skip_evidence_reads(fields, reason):
    db = SimpleNamespace(execute=AsyncMock())
    target = _run(**({"end_time": BASE + timedelta(seconds=1)} | fields))
    result = await advisory.compare_advisory(db, _run(), target, "auth")
    assert (result.state, result.reason, result.signals) == ("insufficient", reason, [])
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_stable_complete_rows_have_denominators(monkeypatch):
    _evidence(monkeypatch, [_row("a")], [_row("a")])
    result = await advisory.compare_advisory(
        None, _run(), _run(end_time=BASE + timedelta(seconds=1)), None,
    )
    assert result.state == "no_signals"
    assert result.denominators.matched_tests == 1


@pytest.mark.asyncio
async def test_fully_skipped_recorded_report_is_valid_advisory_evidence(monkeypatch):
    _evidence(monkeypatch, [_row("a")], [_row("a", status="SKIPPED")])
    result = await advisory.compare_advisory(
        None, _run(), _run(end_time=BASE + timedelta(seconds=1), status="STOPPED", skipped_tests=1), None,
    )
    assert result.signals[0].kind == "new_skip"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "total", "reason"),
    [
        ([_row("")], 1, "missing_test_identity"),
        ([_row("a", suite=None)], 1, "missing_suite_identity"),
        ([_row("a", suite="\t ")], 1, "missing_suite_identity"),
        ([_row("a", status="SKIPPED")], 1, "row_count_mismatch"),
        ([_row("a", status="UNKNOWN")], 1, "unknown_test_status"),
        ([_row("a")], 2, "row_count_mismatch"),
    ],
)
async def test_missing_identity_status_or_denominator_is_insufficient(monkeypatch, rows, total, reason):
    _evidence(monkeypatch, [_row("a")], rows)
    result = await advisory.compare_advisory(
        None, _run(), _run(total_tests=total, end_time=BASE + timedelta(seconds=1)), None,
    )
    assert (result.state, result.reason, result.denominators) == ("insufficient", reason, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job", "target_suite", "state", "reason"),
    [
        (None, "regression", "insufficient", "target_suite_unverified"),
        ("full", "unrelated", "insufficient", "target_suite_unverified"),
        ("full", "regression", "ready", None),
    ],
)
async def test_absent_explicit_suite_requires_a_shared_lane_and_peer_suite(
    monkeypatch, job, target_suite, state, reason,
):
    _evidence(monkeypatch, [_row("a"), _row("b", suite="regression")], [_row("c", suite=target_suite)])
    result = await advisory.compare_advisory(
        None, _run(total_tests=2, jenkins_job=job),
        _run(jenkins_job=job, end_time=BASE + timedelta(seconds=1)), "Auth",
    )
    assert (result.state, result.reason) == (state, reason)
    if state == "ready":
        assert result.signals[0].kind == "missing_suite"
        assert result.denominators.target_tests == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job", "state", "reason"),
    [(None, "insufficient", "target_suite_unverified"), (" ", "insufficient", "target_suite_unverified"),
     ("full", "ready", None)],
)
async def test_whole_run_requires_a_comparable_lane_to_claim_missing_suite(monkeypatch, job, state, reason):
    _evidence(monkeypatch, [_row("a"), _row("b", suite="regression")], [_row("a")])
    baseline = _run(total_tests=2, jenkins_job=job)
    target = _run(jenkins_job=job, end_time=BASE + timedelta(seconds=1))

    result = await advisory.compare_advisory(None, baseline, target, None)

    assert (result.state, result.reason) == (state, reason)
    if state == "ready":
        assert [signal.kind for signal in result.signals] == ["missing_suite"]
        assert result.denominators.model_dump() == {"baseline_tests": 2, "target_tests": 1, "matched_tests": 1}
    else:
        assert result.signals == []
        advisory._quarantine_changes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unverified_commit", [None, "f" * 8, "a" * 41, "ff" * 20 + "\n", "g" * 40])
async def test_comparable_scope_exposes_only_full_recorded_commit_shas(monkeypatch, unverified_commit):
    _evidence(monkeypatch, [_row("a")], [_row("a")])
    baseline = _run(commit_hash="A" * 40)
    target = _run(commit_hash=unverified_commit, end_time=BASE + timedelta(seconds=1))

    result = await advisory.compare_advisory(None, baseline, target, None)

    assert result.state == "no_signals"
    assert result.scope.baseline_commit_sha == "a" * 40
    assert result.scope.target_commit_sha is None


@pytest.mark.asyncio
async def test_sha256_commit_is_returned_only_in_comparable_scope(monkeypatch):
    _evidence(monkeypatch, [_row("a")], [_row("a", status="SKIPPED")])
    baseline = _run(commit_hash="B" * 64)
    target = _run(commit_hash="C" * 64, end_time=BASE + timedelta(seconds=1), skipped_tests=1)
    incompatible = _run(commit_hash="D" * 64, environment="windows")

    ready = await advisory.compare_advisory(None, baseline, target, None)
    assert ready.state == "ready"
    assert ready.scope.baseline_commit_sha == "b" * 64
    assert ready.scope.target_commit_sha == "c" * 64

    withheld = await advisory.compare_advisory(None, baseline, incompatible, None)
    assert withheld.reason == "environment_mismatch"
    assert withheld.scope.baseline_commit_sha is None
    assert withheld.scope.target_commit_sha is None


@pytest.mark.asyncio
async def test_retirement_query_uses_scoped_append_only_audit_source():
    audit_id = uuid4()
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [("a", audit_id, BASE)])))
    target = _run(end_time=BASE + timedelta(seconds=1))
    assert await advisory._inventory_retirements(db, _run(), target, {"a"}) == {"a": (audit_id, BASE)}
    query = db.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert str(query).count("project_id =") == 2
    assert "canonical_test_cases.status" not in str(query)
    assert "confirm_retirement" in query.params.values()
    assert "test_case_audit_logs.created_at" in str(query)


@pytest.mark.asyncio
async def test_scoped_sql_reads_effective_suite_and_recorded_quarantine_events():
    engine = create_async_engine("sqlite+aiosqlite://")
    schema = MetaData()

    def table(model, names):
        return Table(
            model.__tablename__, schema,
            *(Column(name, model.__table__.c[name].type) for name in names.split()),
        )

    runs = table(pg.TestRun, "id project_id trigger_source primary_suite_name")
    cases = table(pg.TestCase, "id test_run_id test_fingerprint suite_name status retry_count is_flaky_run")
    quarantines = table(pg.FlakyQuarantineRequest, "id project_id test_fingerprint approved_at updated_at")
    logs = table(pg.SettingsAuditLog, "id setting_key action created_at")
    baseline, target = _run(), _run(end_time=BASE + timedelta(minutes=2), skipped_tests=1)
    approval_at, release_at = BASE + timedelta(seconds=30), BASE + timedelta(seconds=60)
    request_id, log_id, other_project, hidden_request = [uuid4() for _ in range(4)]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(schema.create_all)
            await conn.execute(runs.insert(), [
                dict(id=run.id, project_id=run.project_id, trigger_source="live_stream",
                     primary_suite_name="API") for run in (baseline, target)
            ])
            await conn.execute(cases.insert(), [
                dict(id=uuid4(), test_run_id=run.id, test_fingerprint="same-fingerprint",
                     suite_name="Report class", status=status, retry_count=None, is_flaky_run=None)
                for run, status in ((baseline, "PASSED"), (target, "SKIPPED"))
            ])
            await conn.execute(quarantines.insert(), [
                dict(id=qid, project_id=pid, test_fingerprint="same-fingerprint",
                     approved_at=approval_at, updated_at=release_at)
                for qid, pid in ((request_id, PROJECT), (hidden_request, other_project))
            ])
            await conn.execute(logs.insert(), [
                dict(id=rid, setting_key=f"flaky_quarantine:{pid}:{qid}",
                     action="release", created_at=release_at)
                for rid, qid, pid in (
                    (log_id, request_id, PROJECT), (uuid4(), hidden_request, other_project),
                )
            ])
        async with AsyncSession(engine) as db:
            result = await advisory.compare_advisory(db, baseline, target, "api")
        assert result.state == "ready"
        signals = {signal.kind: signal for signal in result.signals}
        assert set(signals) == {"new_skip", "quarantine_approved", "quarantine_released"}
        assert signals["new_skip"].suite_name == "API"
        assert signals["quarantine_approved"].source_id == request_id
        assert signals["quarantine_released"].source_id == log_id
    finally:
        await engine.dispose()


def _client(monkeypatch, runs, project_check=None):
    app = FastAPI()
    app.include_router(run_compare.router)
    db = SimpleNamespace(scalar=AsyncMock(side_effect=runs), execute=AsyncMock())
    app.dependency_overrides[run_compare.get_db] = lambda: db
    app.dependency_overrides[run_compare.get_current_active_user] = lambda: SimpleNamespace(id=uuid4())
    monkeypatch.setattr(run_compare, "resolve_project_scope", AsyncMock(side_effect=project_check))
    return TestClient(app), db


def test_http_missing_baseline_is_explicit_and_never_reads_test_cases(monkeypatch):
    run = _run()
    client, db = _client(monkeypatch, [run])
    with client:
        response = client.get("/api/v1/runs/compare/advisory", params={"right": str(run.id)})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["reason"] == "baseline_required"
    assert response.json()["scope"]["baseline_run_id"] is None
    db.execute.assert_not_awaited()


def test_http_scope_denial_precedes_evidence_reads(monkeypatch):
    inside, outside = _run(), _run(project_id=uuid4())

    async def require_project(_db, _user, project):
        if project != str(PROJECT):
            raise HTTPException(status_code=403, detail="Forbidden")

    client, db = _client(monkeypatch, [inside, outside], require_project)
    with client:
        response = client.get(
            "/api/v1/runs/compare/advisory", params={"left": str(inside.id), "right": str(outside.id)},
        )
    assert response.status_code == 403
    assert outside.project_id.hex not in response.text
    db.execute.assert_not_awaited()


def test_http_dual_authorized_cross_project_has_no_evidence(monkeypatch):
    inside, outside = _run(), _run(project_id=uuid4())
    client, db = _client(monkeypatch, [inside, outside])
    with client:
        response = client.get(
            "/api/v1/runs/compare/advisory", params={"left": str(inside.id), "right": str(outside.id)},
        )
    assert response.status_code == 200
    assert response.json()["reason"] == "different_projects"
    assert response.json()["signals"] == []
    db.execute.assert_not_awaited()
