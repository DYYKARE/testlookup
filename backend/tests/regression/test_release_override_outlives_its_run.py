"""A release override stays attributable after its run is deleted or the project is reset.

``release_decisions`` cascades with ``test_runs``. The override (who, why, from
which verdict to which) went with the run, although the table is listed as an
audit source.
"""
from __future__ import annotations

import inspect
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import select

from app.models.postgres import Base, SettingsAuditLog
from app.services import project_reset_service, retention_service
from app.services.release_override_record import (
    CAUSE_PROJECT_RESET,
    CAUSE_RUN_DELETED,
    OVERRIDE_RECORD_ACTION,
    record_overrides_before_run_delete,
)
from tests.test_subject_erasure_service import maker as _sqlite_maker

pytestmark = pytest.mark.regression

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]

NOW = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)


async def _seed(maker: Any, project: uuid.UUID, *, overridden_by: uuid.UUID | None) -> uuid.UUID:
    run = uuid.uuid4()
    async with maker.session() as db:
        await db.execute(Base.metadata.tables["test_runs"].insert().values(
            id=run, project_id=project, build_number="build-481", status="FAILED", created_at=NOW,
        ))
        await db.execute(Base.metadata.tables["release_decisions"].insert().values(
            id=uuid.uuid4(), test_run_id=run, recommendation="GO", original_recommendation="NO_GO",
            risk_score=40, overridden_by=overridden_by,
            human_override="Known flaky checkout test; shipping." if overridden_by else None,
            override_audit=[{"actor_name": "Priya Nair", "before": "NO_GO", "after": "GO"}] if overridden_by else None,
            created_at=NOW, updated_at=NOW,
        ))
        await db.commit()
    return run


async def _records(maker: Any) -> list[SettingsAuditLog]:
    async with maker.session() as db:
        return list((await db.execute(select(SettingsAuditLog))).scalars().all())


async def test_an_overridden_decision_is_copied_with_who_why_and_what(maker) -> None:
    for table in ("test_runs", "release_decisions", "settings_audit_log"):
        assert table in maker.created, table
    project, lead = uuid.uuid4(), uuid.uuid4()
    run = await _seed(maker, project, overridden_by=lead)
    plain = await _seed(maker, project, overridden_by=None)

    async with maker.session() as db:
        staged = await record_overrides_before_run_delete(db, cause=CAUSE_RUN_DELETED, run_ids=[run, plain])
        await db.commit()

    assert staged == 1
    (row,) = await _records(maker)
    assert row.setting_key == f"release_decision:{run}" and row.action == OVERRIDE_RECORD_ACTION
    assert row.actor_id == lead and row.actor_name == "Priya Nair"
    assert row.reason == "Known flaky checkout test; shipping."
    fields = dict(item.split("=", 1) for item in row.changed_fields)
    assert fields["project_id"] == str(project) and fields["test_run_id"] == str(run)
    assert fields["build_number"] == "build-481"
    assert (fields["original_recommendation"], fields["recommendation"]) == ("NO_GO", "GO")
    assert fields["removed_by"] == CAUSE_RUN_DELETED and fields["overridden_at"].startswith("2026-12-01")


async def test_a_project_reset_copies_only_that_projects_overrides(maker) -> None:
    mine, other, lead = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run = await _seed(maker, mine, overridden_by=lead)
    await _seed(maker, other, overridden_by=lead)

    async with maker.session() as db:
        assert await record_overrides_before_run_delete(db, cause=CAUSE_PROJECT_RESET, project_id=mine) == 1
        await db.commit()

    (row,) = await _records(maker)
    assert row.setting_key == f"release_decision:{run}"
    assert "removed_by=project_reset" in row.changed_fields


async def test_nothing_is_staged_for_no_runs_and_a_scope_is_required(maker) -> None:
    async with maker.session() as db:
        assert await record_overrides_before_run_delete(db, cause=CAUSE_RUN_DELETED, run_ids=[]) == 0
        with pytest.raises(ValueError):
            await record_overrides_before_run_delete(db, cause=CAUSE_RUN_DELETED)


@pytest.mark.parametrize("module", [retention_service, project_reset_service])
def test_every_run_delete_records_the_overrides_first(module) -> None:
    """Each ``delete(TestRun)`` in the application has the copy on a line above it."""
    lines = inspect.getsource(module).splitlines()
    deletes = [n for n, line in enumerate(lines) if "delete(TestRun)" in line]
    assert deletes, module.__name__
    for at in deletes:
        before = "\n".join(lines[max(0, at - 6):at])
        assert "record_overrides_before_run_delete(" in before, (module.__name__, at)


def test_no_other_module_deletes_runs() -> None:
    from pathlib import Path

    app = Path(retention_service.__file__).resolve().parents[1]
    found = sorted(
        # as_posix: a Windows checkout would list "services\\retention_service.py".
        path.relative_to(app).as_posix()
        for path in app.rglob("*.py")
        if "delete(TestRun)" in path.read_text(encoding="utf-8")
    )
    assert found == ["services/project_reset_service.py", "services/retention_service.py"]
