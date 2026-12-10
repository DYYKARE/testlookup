"""Refresh-token and reset-token rows are deleted once they have been expired for a month.

Nothing removed them: one row per session refresh and per reset link, for the
life of the install, each tying a person to a sign-in or a reset request.
"""
from __future__ import annotations

import inspect
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.postgres import Base, PasswordResetToken, RefreshTokenRecord
from app.services import expired_credential_cleanup as cleanup
from tests.test_subject_erasure_service import _sqlite_safe, maker as _sqlite_maker

pytestmark = pytest.mark.regression

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
async def tables(maker: Any, monkeypatch) -> Any:
    for name in ("refresh_token_records", "password_reset_tokens"):
        if name in maker.created:
            continue
        table = Base.metadata.tables[name]
        _sqlite_safe(table, monkeypatch)
        async with maker.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[table])
    return maker


async def _refresh(maker: Any, expired_days_ago: float) -> uuid.UUID:
    row = uuid.uuid4()
    async with maker.session() as db:
        await db.execute(Base.metadata.tables["refresh_token_records"].insert().values(
            id=row, user_id=uuid.uuid4(), jti_hash=uuid.uuid4().hex * 2,
            issued_at=NOW - timedelta(days=expired_days_ago + 7),
            expires_at=NOW - timedelta(days=expired_days_ago), replay_detected=False,
        ))
        await db.commit()
    return row


async def _reset(maker: Any, expired_days_ago: float) -> uuid.UUID:
    row = uuid.uuid4()
    async with maker.session() as db:
        await db.execute(Base.metadata.tables["password_reset_tokens"].insert().values(
            id=row, user_id=uuid.uuid4(), token_hash=uuid.uuid4().hex * 2,
            expires_at=NOW - timedelta(days=expired_days_ago), created_at=NOW - timedelta(days=expired_days_ago + 1),
        ))
        await db.commit()
    return row


async def _ids(maker: Any, model: Any) -> set[uuid.UUID]:
    async with maker.session() as db:
        return set((await db.execute(select(model.id))).scalars().all())


async def _run(maker: Any) -> dict[str, int]:
    async with maker.session() as db:
        counts = await cleanup.purge_expired_credentials(db, now=NOW)
        await db.commit()
    return counts


async def test_rows_expired_for_more_than_the_kept_days_are_deleted(tables) -> None:
    old_refresh = await _refresh(tables, cleanup.KEEP_EXPIRED_DAYS + 1)
    recent_refresh = await _refresh(tables, cleanup.KEEP_EXPIRED_DAYS - 1)
    live_refresh = await _refresh(tables, -3)
    old_reset = await _reset(tables, cleanup.KEEP_EXPIRED_DAYS + 5)
    recent_reset = await _reset(tables, 2)

    counts = await _run(tables)

    assert counts == {"refresh_token_records": 1, "password_reset_tokens": 1}
    assert await _ids(tables, RefreshTokenRecord) == {recent_refresh, live_refresh}
    assert await _ids(tables, PasswordResetToken) == {recent_reset}
    assert old_refresh not in await _ids(tables, RefreshTokenRecord) and old_reset not in await _ids(tables, PasswordResetToken)


async def test_a_second_run_finds_nothing_and_a_run_is_bounded(tables, monkeypatch) -> None:
    for _ in range(5):
        await _refresh(tables, 90)
    monkeypatch.setattr(cleanup, "_BATCH", 2)
    assert (await _run(tables))["refresh_token_records"] == 2
    monkeypatch.setattr(cleanup, "_BATCH", 5000)
    assert (await _run(tables))["refresh_token_records"] == 3
    assert await _run(tables) == {"refresh_token_records": 0, "password_reset_tokens": 0}
    async with tables.session() as db:
        assert (await db.execute(select(func.count()).select_from(RefreshTokenRecord))).scalar_one() == 0


def test_the_service_only_stages_and_the_hourly_task_commits() -> None:
    assert "commit(" not in inspect.getsource(cleanup)
    from app.worker import tasks

    source = inspect.getsource(tasks.run_retention_purges)
    assert "purge_expired_credentials(credentials_db)" in source and "await credentials_db.commit()" in source
    assert "expired_credential_cleanup_failed" in source


def test_a_month_of_expired_rows_is_kept_for_investigation() -> None:
    assert cleanup.KEEP_EXPIRED_DAYS == 30
