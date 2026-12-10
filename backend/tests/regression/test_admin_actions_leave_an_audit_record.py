"""Three administrative actions that were a log line only now leave an audit record.

Was: changing which hosts the server may fetch knowledge documents from,
putting a failed task back on the queue, and starting a Fixer run (which
checks out a repository and executes its tests) wrote nothing durable; the
Fixer run did not record who asked for it at all.

Now each writes one ``settings_audit_log`` row with the actor, in the
handler's own transaction.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.postgres import SettingsAuditLog
from app.routers import admin_dlq, fixer, knowledge_sources


def _db() -> MagicMock:
    db = MagicMock()
    db.added = []
    db.add = db.added.append
    db.commit = AsyncMock()
    db.execute = AsyncMock()
    return db


def _actor() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), username="zqxw-admin", full_name="Admin", role="ADMIN")


def _row(db: MagicMock) -> SettingsAuditLog:
    rows = [row for row in db.added if isinstance(row, SettingsAuditLog)]
    assert len(rows) == 1, rows
    db.commit.assert_awaited()
    return rows[0]


async def test_the_knowledge_domain_allowlist_change_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    db, actor = _db(), _actor()
    monkeypatch.setattr(knowledge_sources.svc, "set_domain_allowlist", AsyncMock(return_value=["docs.example.test"]))
    payload = SimpleNamespace(domains=["docs.example.test"])
    assert await knowledge_sources.update_domain_allowlist(payload, db=db, current_user=actor) == {
        "domains": ["docs.example.test"]}
    row = _row(db)
    assert (row.setting_key, row.action) == (knowledge_sources.svc.ALLOWLIST_SETTINGS_KEY, "updated")
    assert (row.actor_id, row.actor_name, row.changed_fields) == (actor.id, "zqxw-admin", ["domains"])


async def test_a_dead_letter_replay_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    db, actor = _db(), _actor()
    monkeypatch.setattr(admin_dlq, "replay_stream_failure",
                        AsyncMock(return_value={"task_name": "ingest_uploaded_file", "task_id": "t-1"}))
    result = await admin_dlq.replay_dead_letter("1700000000000-0", db=db, current_user=actor)
    assert result["task_id"] == "t-1"
    row = _row(db)
    assert (row.setting_key, row.action, row.actor_id) == (admin_dlq.DLQ_REPLAY_AUDIT_KEY, "replayed", actor.id)
    assert row.changed_fields == ["entry:1700000000000-0", "task:ingest_uploaded_file", "task_id:t-1"]


async def test_a_refused_replay_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    db = _db()
    monkeypatch.setattr(admin_dlq, "replay_stream_failure", AsyncMock(side_effect=admin_dlq.DLQEntryNotFound()))
    with pytest.raises(HTTPException):
        await admin_dlq.replay_dead_letter("missing", db=db, current_user=_actor())
    assert db.added == []


async def test_a_manual_fixer_run_records_who_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    db, actor, project_id = _db(), _actor(), uuid.uuid4()
    monkeypatch.setattr(fixer.svc, "gate_fixer_run", AsyncMock())
    monkeypatch.setattr(fixer.svc, "enqueue_fixer_run", MagicMock(return_value=True))
    result = await fixer.start_fixer_run(project_id, db=db, current_user=actor, _writer=actor)
    row = _row(db)
    assert (row.setting_key, row.action) == (f"{fixer.FIXER_RUN_AUDIT_KEY}:{project_id}", "requested")
    assert (row.actor_id, row.changed_fields) == (actor.id, [f"fixer_run_id:{result['fixer_run_id']}"])


async def test_a_run_that_could_not_be_queued_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    db = _db()
    monkeypatch.setattr(fixer.svc, "gate_fixer_run", AsyncMock())
    monkeypatch.setattr(fixer.svc, "enqueue_fixer_run", MagicMock(return_value=False))
    monkeypatch.setattr(fixer.svc, "release_fixer_run_lock", AsyncMock())
    with pytest.raises(HTTPException):
        await fixer.start_fixer_run(uuid.uuid4(), db=db, current_user=_actor(), _writer=_actor())
    assert db.added == []
