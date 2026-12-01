"""Static contract for migration 0269's safe drop-folder default."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
MIGRATION = VERSIONS / "0269_drop_folder_watcher_off.py"


def _module():
    spec = importlib.util.spec_from_file_location("migration_0269", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_follows_0268_and_names_the_flag():
    migration = _module()
    assert (migration.revision, migration.down_revision) == ("0269", "0268")
    assert migration._FLAGS == ("drop_folder_watcher",)


def test_upgrade_disables_only_the_untouched_enabled_seed():
    migration = _module()
    seed_spec = importlib.util.spec_from_file_location(
        "migration_0254_seed", VERSIONS / "0254_drop_folder_watcher.py"
    )
    assert seed_spec and seed_spec.loader
    seed = importlib.util.module_from_spec(seed_spec)
    seed_spec.loader.exec_module(seed)
    assert migration.SEED_DESCRIPTION == seed._FLAGS[0][1]
    assert migration.UNTOUCHED_SEED == (
        "enabled_global = true AND updated_by_user_id IS NULL AND updated_at = created_at "
        f"AND description = '{migration.SEED_DESCRIPTION}' AND enabled_projects IS NULL "
        "AND enabled_roles IS NULL AND rollout_percent = 100"
    )
    assert migration.SEED_DESCRIPTION.startswith("ON: a beat sweep polls <project>/runs/<build>/")
    assert "SET enabled_global = false" in migration.UPGRADE_SQL
    assert "WHERE key = 'drop_folder_watcher' AND " + migration.UNTOUCHED_SEED in migration.UPGRADE_SQL
    assert migration.MARKER in migration.UPGRADE_SQL


def test_downgrade_restores_only_the_still_marked_row():
    migration = _module()
    assert "SET enabled_global = true, updated_at = created_at" in migration.DOWNGRADE_SQL
    assert "enabled_global = false AND updated_by_user_id IS NULL" in migration.DOWNGRADE_SQL
    assert f"strpos(description, '{migration.MARKER}') > 0" in migration.DOWNGRADE_SQL


def test_upgrade_and_downgrade_execute_only_their_statements():
    migration = _module()
    migration.op = MagicMock()
    migration.upgrade()
    assert [str(call.args[0]) for call in migration.op.execute.call_args_list] == [migration.UPGRADE_SQL]

    migration.op = MagicMock()
    migration.downgrade()
    assert [str(call.args[0]) for call in migration.op.execute.call_args_list] == [migration.DOWNGRADE_SQL]


def test_sql_has_no_accidental_bind_parameters():
    import sqlalchemy as sa

    migration = _module()
    assert sa.text(migration.UPGRADE_SQL).compile().params == {}
    assert sa.text(migration.DOWNGRADE_SQL).compile().params == {}
