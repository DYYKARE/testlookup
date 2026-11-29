"""Migration 0267 (enterprise roles E01-S01) on real PostgreSQL.

* Upgrade on an existing install: a user row already there reads ``principal_type
  = 'human'`` with no sponsor; the FK and the CHECK are validated; the partial
  index is built (``CONCURRENTLY``, outside a transaction) and valid.
* ``ck_users_principal_type`` refuses an agent without a sponsor, an agent whose
  role is not AGENT, a human with a sponsor, and an unknown principal type; it
  admits an agent with a sponsor and the role AGENT.
* ``fk_users_sponsor_user_id`` (``ON DELETE RESTRICT``) refuses deleting a sponsor
  an agent names. ``agent_permission_grants`` refuses a duplicate grant and goes
  with its agent (``CASCADE``).
* The flag ``agent_principals`` is seeded ON; a row an administrator made first
  is left as it was.
* Downgrade removes the table, the index, the constraints, the columns and the
  untouched flag row; upgrading again rebuilds the same catalog.

Runs through a real Alembic ``Operations`` context against a SCRATCH schema first
on the search path (``users`` / ``projects`` / ``feature_flags`` with only the
columns the migration touches), dropped afterwards. Requires
``TESTLOOKUP_POSTGRES_TEST_DSN``.
"""
from __future__ import annotations

import importlib.util
import os
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0267_agent_principals.py"

_SCRATCH_TABLES = (
    "CREATE TABLE {s}.projects (id uuid PRIMARY KEY)",
    "CREATE TABLE {s}.users (id uuid PRIMARY KEY, role varchar(20))",
    "CREATE TABLE {s}.feature_flags (id uuid PRIMARY KEY, key varchar(80) NOT NULL UNIQUE, description text, "
    "enabled_global boolean NOT NULL DEFAULT false, enabled_projects jsonb, enabled_roles jsonb, "
    "rollout_percent integer NOT NULL DEFAULT 100, created_at timestamptz DEFAULT now(), "
    "updated_at timestamptz DEFAULT now())",
)


def _dsn() -> str:
    value = os.getenv("TESTLOOKUP_POSTGRES_TEST_DSN", "").strip()
    if not value:
        pytest.skip("TESTLOOKUP_POSTGRES_TEST_DSN is not configured")
    return value


def _migration():
    spec = importlib.util.spec_from_file_location("m_0267_pg", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def conn():
    from app.db.postgres import dispose_engine_for_loop

    await dispose_engine_for_loop()
    engine = create_async_engine(_dsn(), pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as connection:
            connection.info["scratch_schemas"] = []
            try:
                yield connection
            finally:
                await connection.rollback()
                await connection.execute(text("RESET search_path"))
                for schema in connection.info["scratch_schemas"]:
                    await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                await connection.commit()
    finally:
        await engine.dispose()
        await dispose_engine_for_loop()


async def _scratch(conn) -> str:
    base = (await conn.execute(text("SELECT current_schema()"))).scalar_one()
    scratch = f"e01_{uuid.uuid4().hex[:10]}"
    conn.info["scratch_schemas"].append(scratch)
    await conn.execute(text(f'CREATE SCHEMA "{scratch}"'))
    for statement in _SCRATCH_TABLES:
        await conn.execute(text(statement.format(s=f'"{scratch}"')))
    await conn.execute(text(f'SET search_path TO "{scratch}", "{base}"'))
    await conn.commit()
    return scratch


async def _run(conn, step: str) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    module = _migration()

    def _go(sync_conn):
        context = MigrationContext.configure(sync_conn)
        module.op = Operations(context)
        with context.begin_transaction():
            getattr(module, step)()

    await conn.commit()
    await conn.run_sync(_go)
    await conn.commit()


async def _rows(conn, sql: str, **params):
    rows = (await conn.execute(text(sql), params)).all()
    await conn.commit()
    return rows


async def _exec(conn, sql: str, **params) -> None:
    await conn.execute(text(sql), params)
    await conn.commit()


async def _refused(conn, sql: str, **params) -> str:
    with pytest.raises(DBAPIError) as caught:
        await conn.execute(text(sql), params)
    await conn.rollback()
    message = str(caught.value.orig)
    named = re.search(r'constraint "([^"]+)"', message)
    assert named, message
    return named.group(1)


async def _catalog(conn, schema: str) -> tuple:
    constraints = await _rows(
        conn,
        "SELECT t.relname, c.conname, pg_get_constraintdef(c.oid), c.convalidated FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = :s AND t.relname IN ('users', 'agent_permission_grants') ORDER BY 1, 2",
        s=schema,
    )
    indexes = await _rows(
        conn,
        "SELECT i.tablename, i.indexname, i.indexdef, x.indisvalid FROM pg_indexes i "
        "JOIN pg_class c ON c.relname = i.indexname JOIN pg_namespace n ON n.oid = c.relnamespace "
        "AND n.nspname = i.schemaname JOIN pg_index x ON x.indexrelid = c.oid "
        "WHERE i.schemaname = :s AND i.tablename IN ('users', 'agent_permission_grants') ORDER BY 1, 2",
        s=schema,
    )
    strip = lambda d: d.replace(f'"{schema}".', "").replace(f"{schema}.", "")  # noqa: E731
    return tuple(constraints), tuple((t, i, strip(d), v) for t, i, d, v in indexes)


async def _columns(conn, schema: str) -> dict[str, tuple]:
    rows = await _rows(
        conn,
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = :s AND table_name = 'users'",
        s=schema,
    )
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


async def test_0267_up_down_up_on_an_existing_install(conn):
    schema = await _scratch(conn)
    existing, project = uuid.uuid4(), uuid.uuid4()
    await _exec(conn, "INSERT INTO users (id, role) VALUES (:u, 'QA_LEAD')", u=existing)
    await _exec(conn, "INSERT INTO projects (id) VALUES (:p)", p=project)

    await _run(conn, "upgrade")
    cols = await _columns(conn, schema)
    assert cols["principal_type"][:2] == ("character varying", "NO") and "'human'" in cols["principal_type"][2]
    for name in ("sponsor_user_id", "agent_purpose", "agent_expires_at"):
        assert cols[name][1] == "YES", name
    assert (await _rows(conn, "SELECT principal_type, sponsor_user_id FROM users WHERE id = :u", u=existing)) == [
        ("human", None)
    ]
    constraints, indexes = await _catalog(conn, schema)
    by_name = {c[1]: c for c in constraints}
    assert by_name["ck_users_principal_type"][3] and by_name["fk_users_sponsor_user_id"][3]  # validated
    assert "ON DELETE RESTRICT" in by_name["fk_users_sponsor_user_id"][2]
    sponsor_ix = next(i for i in indexes if i[1] == "ix_users_sponsor_user_id")
    assert sponsor_ix[3] is True and "WHERE (sponsor_user_id IS NOT NULL)" in sponsor_ix[2]

    # The CHECK.
    agent = uuid.uuid4()
    insert = "INSERT INTO users (id, role, principal_type, sponsor_user_id) VALUES (:i, :r, :t, :s)"
    assert await _refused(conn, insert, i=agent, r="AGENT", t="agent", s=None) == "ck_users_principal_type"
    assert await _refused(conn, insert, i=agent, r="VIEWER", t="agent", s=existing) == "ck_users_principal_type"
    assert await _refused(conn, insert, i=agent, r=None, t="agent", s=existing) == "ck_users_principal_type"
    assert await _refused(conn, insert, i=agent, r="VIEWER", t="human", s=existing) == "ck_users_principal_type"
    assert await _refused(conn, insert, i=agent, r="AGENT", t="robot", s=None) == "ck_users_principal_type"
    await _exec(conn, insert, i=agent, r="AGENT", t="agent", s=existing)

    # The FK: a sponsor an agent names cannot be deleted.
    assert await _refused(conn, "DELETE FROM users WHERE id = :u", u=existing) == "fk_users_sponsor_user_id"

    # Grants: unique, and they go with their agent.
    grant = ("INSERT INTO agent_permission_grants (id, agent_user_id, project_id, permission) "
             "VALUES (:i, :a, :p, 'analysis.trigger')")
    await _exec(conn, grant, i=uuid.uuid4(), a=agent, p=project)
    assert await _refused(conn, grant, i=uuid.uuid4(), a=agent, p=project) == "uq_agent_permission_grants"
    await _exec(conn, "DELETE FROM users WHERE id = :a", a=agent)
    assert (await _rows(conn, "SELECT count(*) FROM agent_permission_grants"))[0][0] == 0

    # The flag.
    assert (await _rows(conn, "SELECT enabled_global FROM feature_flags WHERE key = 'agent_principals'")) == [(True,)]

    catalog = await _catalog(conn, schema)
    await _run(conn, "downgrade")
    cols = await _columns(conn, schema)
    assert not {"principal_type", "sponsor_user_id", "agent_purpose", "agent_expires_at"} & cols.keys()
    tables = {r[0] for r in await _rows(
        conn, "SELECT table_name FROM information_schema.tables WHERE table_schema = :s", s=schema)}
    assert "agent_permission_grants" not in tables
    assert (await _rows(conn, "SELECT count(*) FROM feature_flags WHERE key = 'agent_principals'"))[0][0] == 0
    constraints, indexes = await _catalog(conn, schema)
    assert not {c[1] for c in constraints} & {"ck_users_principal_type", "fk_users_sponsor_user_id"}
    assert "ix_users_sponsor_user_id" not in {i[1] for i in indexes}

    await _run(conn, "upgrade")
    assert await _catalog(conn, schema) == catalog


async def test_0267_leaves_a_hand_made_flag_row_alone(conn):
    await _scratch(conn)
    await _exec(
        conn,
        "INSERT INTO feature_flags (id, key, description, enabled_global) "
        "VALUES (:i, 'agent_principals', 'made by hand', false)",
        i=uuid.uuid4(),
    )
    await _run(conn, "upgrade")
    assert (await _rows(conn, "SELECT description, enabled_global FROM feature_flags "
                              "WHERE key = 'agent_principals'")) == [("made by hand", False)]
    await _run(conn, "downgrade")
    assert (await _rows(conn, "SELECT count(*) FROM feature_flags WHERE key = 'agent_principals'"))[0][0] == 1
