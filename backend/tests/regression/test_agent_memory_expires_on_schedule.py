"""Agent memory expires for every project, and its text is removed after a grace period.

Expiry ran only inside a project's retention purge (off by default) and only
set a status: the row, its text and, without a policy, its vector stayed for good.
"""
from __future__ import annotations

import inspect
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import select

from app.models.postgres import AgentMemoryEntry, Base
from app.services import agent_memory_service as service
from tests.test_subject_erasure_service import _sqlite_safe, maker as _sqlite_maker

pytestmark = pytest.mark.regression

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


async def _entry(maker: Any, project: uuid.UUID, *, status: str, expires: datetime | None) -> uuid.UUID:
    entry = uuid.uuid4()
    async with maker.session() as db:
        await db.execute(Base.metadata.tables["agent_memory_entries"].insert().values(
            id=entry, project_id=project, run_id=uuid.uuid4(), entity_type="failure",
            entity_id=str(uuid.uuid4()), error_signature="TimeoutError at checkout for dana@example.test",
            root_cause_summary="Payment sandbox was down", payload={"owner": "dana"},
            source_type="pipeline_agent", trust_level="derived", lifecycle_status=status,
            expires_at=expires, created_at=NOW - timedelta(days=400),
        ))
        await db.commit()
    return entry


async def _sweep(maker: Any, now: datetime) -> dict[str, int]:
    """What the hourly task does: its own session, the service stages, it commits."""
    async with maker.session() as db:
        counts = await service.run_scheduled_expiry(db, now=now)
        await db.commit()
    return counts


async def _row(maker: Any, entry: uuid.UUID) -> AgentMemoryEntry:
    async with maker.session() as db:
        return (await db.execute(select(AgentMemoryEntry).where(AgentMemoryEntry.id == entry))).scalar_one()


@pytest.fixture
async def world(maker, monkeypatch):
    table = Base.metadata.tables["agent_memory_entries"]
    _sqlite_safe(table, monkeypatch)
    async with maker.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[table])
    purged: list[tuple[uuid.UUID, list[uuid.UUID]]] = []

    async def purge(project_id, entry_ids):
        purged.append((project_id, list(entry_ids)))
        return len(entry_ids)

    monkeypatch.setattr(service, "purge_memory_vectors", purge)
    return purged


async def test_a_due_entry_is_expired_and_loses_its_vector_without_any_policy(maker, world) -> None:
    project = uuid.uuid4()
    due = await _entry(maker, project, status="active", expires=NOW - timedelta(days=1))
    fresh = await _entry(maker, project, status="active", expires=NOW + timedelta(days=30))
    forever = await _entry(maker, project, status="active", expires=None)

    counts = await _sweep(maker, NOW)

    assert counts == {"expired": 1, "vectors_deleted": 1, "text_cleared": 0}
    assert world == [(project, [due])]
    assert (await _row(maker, due)).lifecycle_status == "expired"
    assert (await _row(maker, due)).root_cause_summary == "Payment sandbox was down"
    assert (await _row(maker, fresh)).lifecycle_status == "active"
    assert (await _row(maker, forever)).lifecycle_status == "active"


async def test_the_text_goes_after_the_grace_period_and_the_row_stays(maker, world) -> None:
    project = uuid.uuid4()
    long_gone = await _entry(
        maker, project, status="expired",
        expires=NOW - timedelta(days=service.EXPIRED_TEXT_GRACE_DAYS + 1),
    )
    recent = await _entry(maker, project, status="expired", expires=NOW - timedelta(days=3))

    counts = await _sweep(maker, NOW)

    assert counts["text_cleared"] == 1 and counts["vectors_deleted"] == 1
    row = await _row(maker, long_gone)
    assert (row.error_signature, row.root_cause_summary, row.payload) == (None, None, None)
    assert row.lifecycle_status == "expired" and row.entity_type == "failure"
    assert (await _row(maker, recent)).root_cause_summary == "Payment sandbox was down"

    again = await _sweep(maker, NOW)
    assert again == {"expired": 0, "vectors_deleted": 0, "text_cleared": 0}


async def test_one_run_expires_then_a_later_run_clears(maker, world) -> None:
    project = uuid.uuid4()
    entry = await _entry(maker, project, status="active", expires=NOW - timedelta(days=1))
    await _sweep(maker, NOW)
    later = NOW + timedelta(days=service.EXPIRED_TEXT_GRACE_DAYS + 1)
    counts = await _sweep(maker, later)
    assert counts["text_cleared"] == 1
    assert (await _row(maker, entry)).payload is None


def test_the_hourly_sweep_runs_it_apart_from_the_project_purge() -> None:
    from app.worker import tasks

    source = inspect.getsource(tasks.run_retention_purges)
    assert "run_scheduled_expiry(memory_db)" in source and "await memory_db.commit()" in source
    assert source.index("run_scheduled_expiry(memory_db)") < source.index("_retention_purge_sweep(project_id")
    assert "agent_memory_expiry_sweep_failed" in source
