"""A numeric-looking id round-trips through the SQLite databases the tests build.

Was: the models' PostgreSQL ``UUID`` columns were created on SQLite with the
type name ``UUID``, which SQLite gives NUMERIC affinity. A random id made only
of digits (or digits around one ``e``) was stored as a number and read back as
a float, and the flush that inserted it failed with ``'float' object has no
attribute 'replace'``. It happened about once in a million ids, so it showed
up as a rare, unrelated-looking CI failure.

Now ``tests/conftest.py`` declares those columns as ``CHAR(32)`` on SQLite.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.postgres import Base, Project

NUMERIC_LOOKING = [
    "12345678123442348234123456789012",   # all digits: an integer too large for SQLite, read back as a float
    "1234567812344234823412345678e012",   # digits around one "e": scientific notation
    "00000000000040008000000000000001",   # leading zeros
]


@pytest.mark.parametrize("hex_id", NUMERIC_LOOKING)
async def test_a_numeric_looking_id_is_stored_and_read_as_the_same_uuid(hex_id: str) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Project.__table__])
        maker = async_sessionmaker(engine, expire_on_commit=False)
        wanted, other = uuid.UUID(hex_id), uuid.uuid4()
        async with maker() as db:
            # Two rows in one flush: the batched insert is where the id is read back and matched.
            db.add_all([
                Project(id=wanted, name="numeric", slug="numeric", is_active=True),
                Project(id=other, name="ordinary", slug="ordinary", is_active=True),
            ])
            await db.commit()
        async with maker() as db:
            stored = (await db.execute(select(Project.id).order_by(Project.slug))).scalars().all()
        assert stored == [wanted, other]
    finally:
        await engine.dispose()
