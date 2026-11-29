"""Migration 0268: scoped SCIM groups and fail-closed directory credential retirement."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

M = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0268_scim_group_authorities.py"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, M)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.op = MagicMock()
    return mod


def _executed_sql(mod) -> str:
    return "\n".join(str(call.args[0]) for call in mod.op.execute.call_args_list)


def test_upgrade_quarantines_legacy_groups_and_scopes_names():
    mod = _load("m0268_up")
    assert (mod.revision, mod.down_revision) == ("0268", "0267")
    mod.upgrade()

    (added,) = mod.op.add_column.call_args_list
    column = added.args[1]
    assert added.args[0] == "scim_groups"
    assert column.name == "authority_key" and column.nullable is False
    assert str(column.server_default.arg) == "'instance'"
    sql = _executed_sql(mod)
    assert "CREATE UNIQUE INDEX CONCURRENTLY uq_scim_group_authority_display_name" in sql
    assert "UNIQUE USING INDEX uq_scim_group_authority_display_name" in sql
    mod.op.drop_constraint.assert_any_call(
        "scim_groups_display_name_key", "scim_groups", type_="unique"
    )
    mod.op.drop_constraint.assert_any_call(
        "scim_tokens_sso_config_id_fkey", "scim_tokens", type_="foreignkey"
    )
    mod.op.create_foreign_key.assert_called_once_with(
        "scim_tokens_sso_config_id_fkey",
        "scim_tokens",
        "sso_configurations",
        ["sso_config_id"],
        ["id"],
        ondelete="CASCADE",
    )


def test_downgrade_keeps_authority_until_global_names_are_proven_unique():
    mod = _load("m0268_down")
    mod.downgrade()

    sql = _executed_sql(mod)
    assert sql.index("CREATE UNIQUE INDEX CONCURRENTLY scim_groups_display_name_key") < sql.index(
        "UNIQUE USING INDEX scim_groups_display_name_key"
    )
    mod.op.drop_constraint.assert_any_call(
        "uq_scim_group_authority_display_name", "scim_groups", type_="unique"
    )
    mod.op.drop_column.assert_called_once_with("scim_groups", "authority_key")
    mod.op.drop_constraint.assert_any_call(
        "scim_tokens_sso_config_id_fkey", "scim_tokens", type_="foreignkey"
    )
    mod.op.create_foreign_key.assert_called_once_with(
        "scim_tokens_sso_config_id_fkey",
        "scim_tokens",
        "sso_configurations",
        ["sso_config_id"],
        ["id"],
        ondelete="SET NULL",
    )


def test_the_orm_requires_scoped_group_identity():
    from app.models.postgres import SCIMGroup, SCIMToken

    authority = SCIMGroup.__table__.c.authority_key
    assert authority.nullable is False and str(authority.server_default.arg) == "instance"
    assert not SCIMGroup.__table__.c.display_name.unique
    constraints = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in SCIMGroup.__table__.constraints
    }
    assert constraints["uq_scim_group_authority_display_name"] == ("authority_key", "display_name")

    token_owner = SCIMToken.__table__.c.sso_config_id
    (token_owner_fk,) = token_owner.foreign_keys
    assert token_owner.nullable is True
    assert token_owner_fk.target_fullname == "sso_configurations.id"
    assert token_owner_fk.ondelete == "CASCADE"
