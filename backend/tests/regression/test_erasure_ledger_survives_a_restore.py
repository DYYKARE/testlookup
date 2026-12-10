"""A completed erasure leaves a record that restoring an older backup cannot take back.

The erasure's only records were rows in the database a backup dumps. A restore
from before the erasure brought the person back, and nothing said so.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import settings
from app.services import erasure_ledger as ledger


@pytest.fixture()
def directory(tmp_path, monkeypatch):
    target = tmp_path / "ledger"
    monkeypatch.setattr(settings, "ERASURE_LEDGER_DIR", str(target))
    return target


def test_no_ledger_is_kept_unless_a_directory_is_configured(monkeypatch):
    monkeypatch.setattr(settings, "ERASURE_LEDGER_DIR", "")

    assert ledger.record(job_id=uuid.uuid4(), user_id=uuid.uuid4()) is False
    assert ledger.entries() == []


def test_an_entry_holds_ids_and_a_time_and_nothing_else(directory):
    job, user = uuid.uuid4(), uuid.uuid4()
    when = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)

    assert ledger.record(job_id=job, user_id=user, erased_at=when) is True

    stored = json.loads((directory / f"{job}.json").read_text())
    assert stored == {"job_id": str(job), "user_id": str(user), "erased_at": when.isoformat()}
    assert [p.name for p in directory.iterdir()] == [f"{job}.json"], "no temporary file is left behind"


def test_a_ledger_that_cannot_be_written_does_not_fail_the_erasure(tmp_path, monkeypatch):
    blocker = tmp_path / "a-file"
    blocker.write_text("not a directory")
    monkeypatch.setattr(settings, "ERASURE_LEDGER_DIR", str(blocker / "ledger"))

    assert ledger.record(job_id=uuid.uuid4(), user_id=uuid.uuid4()) is False


def test_a_damaged_file_is_skipped_and_the_rest_is_read(directory):
    good = uuid.uuid4()
    ledger.record(job_id=good, user_id=uuid.uuid4())
    (directory / "broken.json").write_text("{not json")
    (directory / "other.json").write_text(json.dumps({"job_id": "x", "user_id": "y"}))

    assert [entry["job_id"] for entry in ledger.entries()] == [good]


def _db(not_erased: list[uuid.UUID], users: dict[uuid.UUID, SimpleNamespace] | None = None):
    result = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(not_erased)))
    return SimpleNamespace(
        execute=AsyncMock(return_value=result),
        get=AsyncMock(side_effect=lambda _model, key: (users or {}).get(key)),
        add=MagicMock(),
        commit=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_only_accounts_the_database_shows_as_not_erased_are_pending(directory):
    restored, still_erased = uuid.uuid4(), uuid.uuid4()
    ledger.record(job_id=uuid.uuid4(), user_id=restored)
    ledger.record(job_id=uuid.uuid4(), user_id=restored)       # erased twice: listed once
    ledger.record(job_id=uuid.uuid4(), user_id=still_erased)

    waiting = await ledger.pending(_db([restored]))

    assert [entry["user_id"] for entry in waiting] == [restored]


@pytest.mark.asyncio
async def test_a_restored_account_is_locked_out_once_with_an_audit_row(directory, monkeypatch):
    restored = uuid.uuid4()
    job = uuid.uuid4()
    ledger.record(job_id=job, user_id=restored)
    account = SimpleNamespace(id=restored, is_active=True)
    revoke = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr("app.services.user_lockout.stage_credential_revocation", revoke)
    monkeypatch.setattr("app.services.access_audit_service.log_access_change", audit)
    db = _db([restored], {restored: account})

    first = await ledger.lock_out_pending(db)
    second = await ledger.lock_out_pending(db)

    assert first == [restored] and second == []
    assert account.is_active is False
    revoke.assert_awaited_once_with(db, restored)
    assert audit.await_args.args[1] == ledger.ACTION_REPLAY_LOCKOUT
    assert audit.await_args.kwargs["target_user_id"] == restored
    assert audit.await_args.kwargs["after_value"]["job_id"] == str(job)
    db.commit.assert_not_awaited()  # the worker owns the commit


@pytest.mark.asyncio
async def test_with_no_ledger_the_hourly_check_asks_the_database_nothing(monkeypatch):
    monkeypatch.setattr(settings, "ERASURE_LEDGER_DIR", "")
    db = _db([])

    assert await ledger.lock_out_pending(db) == []
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_finished_erasure_writes_its_entry(directory, monkeypatch):
    from contextlib import asynccontextmanager

    from app.worker import subject_erasure_runner as runner

    job_id, subject = uuid.uuid4(), uuid.uuid4()

    @asynccontextmanager
    async def _session():
        yield SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id=job_id)), commit=AsyncMock())

    monkeypatch.setattr(runner, "_claim", AsyncMock(return_value=("redis", subject)))
    monkeypatch.setattr(runner.jobs, "set_phase", AsyncMock())
    monkeypatch.setattr(runner.erasure, "stage_erased_audit", AsyncMock())

    outcome = await runner.run_erasure_job(job_id, session_factory=_session)

    assert outcome == runner.SUCCEEDED
    stored = json.loads((directory / f"{job_id}.json").read_text())
    assert stored["user_id"] == str(subject) and stored["job_id"] == str(job_id)
