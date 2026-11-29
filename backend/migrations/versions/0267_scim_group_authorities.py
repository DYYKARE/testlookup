"""Give every SCIM group an explicit provisioning authority.

Directory-bound SCIM tokens already scope users by ``sso_config_id``. Groups
were global, however, so one directory could mutate another directory's group
and inherit its project mappings. ``authority_key`` closes that gap while
retaining the intentionally unbound provisioning mode:

* ``sso:<configuration UUID>`` owns groups created by a bound token;
* ``instance`` owns groups created by an unbound token;
* existing groups become ``instance`` groups, quarantining their unknown
  directory provenance from every bound token without deleting mappings.

Deleting an SSO configuration now cascades to its bound SCIM tokens instead of
turning them into instance-wide credentials. The nullable token column remains
the deliberate instance-wide mode. Tokens already detached to NULL by the old
foreign key cannot be distinguished from deliberately unbound tokens; operators
must review or rotate those credentials before relying on this boundary.

Display names become unique per authority. The replacement indexes are built
concurrently before their constraints are attached, so existing SCIM writes
are not held behind an index build. Downgrade fails safely at its concurrent
unique-index build if different authorities have reused a display name.

During a rolling upgrade, old application replicas still load groups globally.
The database default only stamps their new groups as instance-owned; every
replica must be upgraded before operators rely on directory group isolation.

Revision ID: 0267
Revises: 0266
"""
from alembic import op
import sqlalchemy as sa

revision = "0267"
down_revision = "0266"
branch_labels = None
depends_on = None

TABLE = "scim_groups"
AUTHORITY_COLUMN = "authority_key"
OLD_UNIQUE = "scim_groups_display_name_key"
AUTHORITY_UNIQUE = "uq_scim_group_authority_display_name"
SCIM_TOKENS = "scim_tokens"
SCIM_TOKEN_SSO_FK = "scim_tokens_sso_config_id_fkey"


def upgrade() -> None:
    # Bound provisioning credentials must disappear with the directory that
    # delegated their authority. NULL remains valid only for deliberately
    # instance-wide credentials.
    op.drop_constraint(SCIM_TOKEN_SSO_FK, SCIM_TOKENS, type_="foreignkey")
    op.create_foreign_key(
        SCIM_TOKEN_SSO_FK,
        SCIM_TOKENS,
        "sso_configurations",
        ["sso_config_id"],
        ["id"],
        ondelete="CASCADE",
    )

    # The constant default backfills legacy groups and stamps writes from old
    # replicas as instance-owned. It does not make old code enforce authority;
    # all application replicas must be upgraded before relying on isolation.
    op.add_column(
        TABLE,
        sa.Column(
            AUTHORITY_COLUMN,
            sa.String(40),
            nullable=False,
            server_default=sa.text("'instance'"),
        ),
    )
    with op.get_context().autocommit_block():
        op.execute(sa.text(
            f"CREATE UNIQUE INDEX CONCURRENTLY {AUTHORITY_UNIQUE} "
            f"ON {TABLE} ({AUTHORITY_COLUMN}, display_name)"
        ))
    op.execute(sa.text(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {AUTHORITY_UNIQUE} "
        f"UNIQUE USING INDEX {AUTHORITY_UNIQUE}"
    ))
    op.drop_constraint(OLD_UNIQUE, TABLE, type_="unique")


def downgrade() -> None:
    # A concurrent unique build is also the downgrade guard: it fails before
    # schema loss if two authorities now own the same display name.
    with op.get_context().autocommit_block():
        op.execute(sa.text(
            f"CREATE UNIQUE INDEX CONCURRENTLY {OLD_UNIQUE} ON {TABLE} (display_name)"
        ))
    op.execute(sa.text(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {OLD_UNIQUE} "
        f"UNIQUE USING INDEX {OLD_UNIQUE}"
    ))
    op.drop_constraint(AUTHORITY_UNIQUE, TABLE, type_="unique")
    op.drop_column(TABLE, AUTHORITY_COLUMN)
    op.drop_constraint(SCIM_TOKEN_SSO_FK, SCIM_TOKENS, type_="foreignkey")
    op.create_foreign_key(
        SCIM_TOKEN_SSO_FK,
        SCIM_TOKENS,
        "sso_configurations",
        ["sso_config_id"],
        ["id"],
        ondelete="SET NULL",
    )
