"""Static contract for migration 0271: refresh tokens gain the session they belong to."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

from app.models.postgres import RefreshTokenRecord

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0271_refresh_token_sessions.py"
COLUMNS = ("family_id", "session_started_at", "last_used_at", "client_address", "client_agent")


def _module():
    spec = importlib.util.spec_from_file_location("migration_0271", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_it_follows_0270_and_adds_only_nullable_columns():
    migration = _module()
    assert (migration.revision, migration.down_revision) == ("0271", "0270")
    migration.op = MagicMock()

    migration.upgrade()

    added = [call.args[1] for call in migration.op.add_column.call_args_list]
    assert tuple(column.name for column in added) == COLUMNS
    assert all(column.nullable for column in added), "an upgrade must not need a backfill"


def test_the_index_is_built_and_dropped_without_blocking_sign_ins():
    migration = _module()
    migration.op = MagicMock()

    migration.upgrade()
    migration.downgrade()

    statements = [call.args[0] for call in migration.op.execute.call_args_list]
    assert statements == [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_rtr_family_id ON refresh_token_records (family_id)",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_rtr_family_id",
    ]
    assert migration.op.get_context.return_value.autocommit_block.call_count == 2
    dropped = [call.args[1] for call in migration.op.drop_column.call_args_list]
    assert sorted(dropped) == sorted(COLUMNS)


def test_the_model_has_the_same_columns_and_index():
    table = RefreshTokenRecord.__table__
    assert all(table.c[name].nullable for name in COLUMNS)
    assert "ix_rtr_family_id" in {index.name for index in table.indexes}
