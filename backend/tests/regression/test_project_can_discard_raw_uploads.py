"""A project can choose to keep no copy of the uploaded report file.

Every upload was archived byte for byte, before parsing and with nothing
redacted, and a project had no way to opt out of that copy.
"""
from __future__ import annotations

import asyncio
import importlib.util
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.postgres import Project
from app.models.schemas import ProjectResponse, ProjectUpdate
from app.services import ingestion_pipeline
from app.services.project_export_entities import PROJECT_ROW_COLUMNS
from app.worker import tasks


def _session_answering(value):
    result = SimpleNamespace(scalar_one_or_none=lambda: value)

    @asynccontextmanager
    async def _session():
        yield SimpleNamespace(execute=AsyncMock(return_value=result))

    return _session


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "discards"), [(True, True), (False, False), (None, False)])
async def test_the_worker_reads_the_projects_choice(stored, discards):
    with patch("app.db.postgres.AsyncSessionLocal", _session_answering(stored)):
        assert await tasks._project_discards_raw_uploads(str(uuid.uuid4())) is discards


@pytest.mark.asyncio
async def test_when_the_choice_cannot_be_read_no_copy_is_kept():
    def _down():
        raise ConnectionError("database is down")

    with patch("app.db.postgres.AsyncSessionLocal", _down):
        assert await tasks._project_discards_raw_uploads(str(uuid.uuid4())) is True


def _ingest(discards: bool) -> AsyncMock:
    """Run the upload task with everything after the archive step stubbed; return the archive mock."""
    run = SimpleNamespace(
        id=uuid.uuid4(), ingestion_attempted_tests=None, ingestion_rejected_tests=0,
        ingestion_complete=None, ingestion_rejection_reasons=None,
    )
    archive = AsyncMock(return_value=f"uploads/p/{run.id}/")

    @asynccontextmanager
    async def _session():
        yield AsyncMock()

    async def _reject_all(_db, target_run, _results):
        target_run.ingestion_attempted_tests = 1
        target_run.ingestion_rejected_tests = 1
        target_run.ingestion_complete = False
        target_run.ingestion_rejection_reasons = [{"row_index": 0}]
        return 0

    with (
        patch.object(tasks, "_run_async", side_effect=asyncio.run),
        patch.object(tasks, "_project_discards_raw_uploads", new=AsyncMock(return_value=discards)),
        patch.object(tasks, "_archive_raw_upload", new=archive),
        patch.object(
            tasks, "_parse_file_to_results_with_timings",
            return_value=([{"test_name": "t", "status": "passed"}], {"run_wall_ms": None, "suites": []}),
        ),
        patch.object(ingestion_pipeline, "create_run_from_payload", new=AsyncMock(return_value=run)),
        patch.object(ingestion_pipeline, "ingest_test_results", side_effect=_reject_all),
        patch.object(ingestion_pipeline, "finalize_run", AsyncMock()),
        patch("app.db.postgres.AsyncSessionLocal", _session),
        patch("app.services.upload_status.set_status", AsyncMock()),
        patch("app.core.metrics.uploads_total", MagicMock()),
        patch("app.core.metrics.upload_failures_total", MagicMock()),
    ):
        tasks.ingest_uploaded_file.run(
            run_id=str(run.id), file_name="report.xml", file_format="junit",
            project_id=str(uuid.uuid4()), build_number="build-1", file_content="<testsuite />",
            release_name="release-1", run_ai=False,
        )
    return archive


def test_an_upload_to_a_project_that_opted_out_is_parsed_and_not_stored():
    _ingest(discards=True).assert_not_awaited()


def test_an_upload_to_any_other_project_is_archived_as_before():
    _ingest(discards=False).assert_awaited_once()


def test_the_setting_is_off_by_default_and_a_qa_lead_can_set_it_through_the_project_update():
    column = Project.__table__.c.discard_raw_uploads
    assert column.nullable is False and str(column.server_default.arg) == "false"
    assert ProjectUpdate(discard_raw_uploads=True).model_dump(exclude_none=True) == {"discard_raw_uploads": True}
    assert "discard_raw_uploads" not in ProjectUpdate().model_dump(exclude_none=True)
    assert ProjectResponse.model_fields["discard_raw_uploads"].default is False


def test_an_exported_project_carries_the_choice():
    assert "discard_raw_uploads" in PROJECT_ROW_COLUMNS


def test_the_migration_adds_one_column_that_defaults_to_keeping_the_file():
    path = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0272_project_discard_raw_uploads.py"
    spec = importlib.util.spec_from_file_location("migration_0272", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("0272", "0271")
    migration.op = MagicMock()

    migration.upgrade()
    migration.downgrade()

    table, column = migration.op.add_column.call_args.args
    assert (table, column.name, column.nullable, str(column.server_default.arg)) == (
        "projects", "discard_raw_uploads", False, "false",
    )
    migration.op.drop_column.assert_called_once_with("projects", "discard_raw_uploads")
