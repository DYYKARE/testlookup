"""AI agents as principals with a human sponsor (enterprise roles, epic E01-S01/S02).

``users`` gains four columns:

* ``principal_type`` -- ``String(16)`` NOT NULL, server default ``'human'``
  (``human | agent``). Adding a NOT NULL column with a constant default is
  metadata-only on PostgreSQL 11+, so no table rewrite; every existing row
  reads ``human``.
* ``sponsor_user_id`` -- nullable UUID, FK ``users.id`` ``ON DELETE RESTRICT``:
  the human accountable for an agent. A sponsor cannot be deleted while an
  agent names them (deactivating the sponsor deactivates the agents instead).
* ``agent_purpose`` -- nullable text: what the agent is for.
* ``agent_expires_at`` -- nullable timestamptz: after it the agent gets 401.

``ck_users_principal_type`` -- a human has no sponsor; an agent has a sponsor
and the role ``AGENT``. ``is_service_account`` and ``is_synthetic`` keep their
meaning. The FK and the CHECK are added ``NOT VALID`` then ``VALIDATE``d, so the
validation scan takes SHARE UPDATE EXCLUSIVE rather than ACCESS EXCLUSIVE on a
table every request reads (the 0146 / 0246 pattern); both hold trivially on
existing rows (no sponsor, ``human``).

``ix_users_sponsor_user_id`` -- partial index (``WHERE sponsor_user_id IS NOT
NULL``) for "this sponsor's agents" and the FK's RESTRICT check, built
``CONCURRENTLY`` inside an autocommit block
(``tests/regression/test_migration_index_builds_are_concurrent.py``); a retry
drops only an invalid index of that name first.

``agent_permission_grants`` -- new table: what each agent is registered to do in
each project (``agent_user_id, project_id, permission``, unique). The agent's
effective permissions are these grants intersected with its sponsor's, minus
``permissions.AGENT_FORBIDDEN`` (``app/core/agent_principals.py``).

``feature_flags`` row ``agent_principals`` -- seeded ON on every install (the
0251 pattern: ``ON CONFLICT (key) DO NOTHING``; the downgrade deletes it only
while it still equals the seed). OFF is the kill switch: every agent key answers
401 and the agent-principal routes answer 404.

The downgrade drops the table, the index, the constraints and the columns. An
agent row stays as a ``users`` row with the role ``AGENT``, which code before
this revision already reads as a read-only VIEWER (epic E00); its keys are
untouched. Deactivate agents before downgrading if they should stop working.

Revision ID: 0267
Revises: 0266
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0267"
down_revision = "0266"
branch_labels = None
depends_on = None

INDEX = "ix_users_sponsor_user_id"
FK = "fk_users_sponsor_user_id"
CHECK = "ck_users_principal_type"
#: The ORM ``CheckConstraint`` twin (``models/postgres.py`` ``User``).
CHECK_SQL = (
    "principal_type IN ('human', 'agent') AND ("
    "(principal_type = 'human' AND sponsor_user_id IS NULL) OR "
    "(principal_type = 'agent' AND sponsor_user_id IS NOT NULL AND COALESCE(role, '') = 'AGENT'))"
)


#: (key, description). Named ``_FLAGS`` so the feature-flag catalogue guard reads the key.
_FLAGS = (
    (
        "agent_principals",
        "ON: AI agents can be registered for a sponsor (Settings > AI agents) and act with their scoped keys. "
        "OFF is the kill switch: every agent key is refused and the agent routes are hidden.",
    ),
)

FLAG_INSERT_SQL = (
    "INSERT INTO feature_flags "
    "(id, key, description, enabled_global, rollout_percent, created_at, updated_at) "
    "SELECT gen_random_uuid(), :key, :description, true, 100, now(), now() "
    "ON CONFLICT (key) DO NOTHING"
)

FLAG_DELETE_SQL = (
    "DELETE FROM feature_flags WHERE key = :key AND description = :description "
    "AND created_at = updated_at AND enabled_projects IS NULL AND enabled_roles IS NULL "
    "AND rollout_percent = 100"
)


def _index_is_invalid(bind, name: str) -> bool:
    return bool(bind.execute(sa.text(
        "SELECT 1 FROM pg_index WHERE indexrelid = to_regclass(:name) AND NOT indisvalid"
    ), {"name": name}).first())


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("principal_type", sa.String(length=16), nullable=False, server_default=sa.text("'human'")),
    )
    op.add_column("users", sa.Column("sponsor_user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("users", sa.Column("agent_purpose", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("agent_expires_at", sa.DateTime(timezone=True), nullable=True))

    op.execute(
        f"ALTER TABLE users ADD CONSTRAINT {FK} FOREIGN KEY (sponsor_user_id) "
        "REFERENCES users (id) ON DELETE RESTRICT NOT VALID"
    )
    op.execute(f"ALTER TABLE users VALIDATE CONSTRAINT {FK}")
    op.execute(f"ALTER TABLE users ADD CONSTRAINT {CHECK} CHECK ({CHECK_SQL}) NOT VALID")
    op.execute(f"ALTER TABLE users VALIDATE CONSTRAINT {CHECK}")

    op.create_table(
        "agent_permission_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "agent_user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column(
            "project_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("permission", sa.String(length=64), nullable=False),
        sa.Column(
            "granted_by_user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("agent_user_id", "project_id", "permission", name="uq_agent_permission_grants"),
    )
    op.create_index("ix_agent_permission_grants_project_id", "agent_permission_grants", ["project_id"])
    for key, description in _FLAGS:
        op.execute(sa.text(FLAG_INSERT_SQL).bindparams(key=key, description=description))

    invalid = set() if op.get_context().as_sql else (
        {INDEX} if _index_is_invalid(op.get_bind(), INDEX) else set()
    )
    with op.get_context().autocommit_block():
        if INDEX in invalid:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ON users (sponsor_user_id) "
            "WHERE sponsor_user_id IS NOT NULL"
        )


def downgrade() -> None:
    for key, description in _FLAGS:
        op.execute(sa.text(FLAG_DELETE_SQL).bindparams(key=key, description=description))
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    op.drop_index("ix_agent_permission_grants_project_id", table_name="agent_permission_grants")
    op.drop_table("agent_permission_grants")
    op.execute(f"ALTER TABLE users DROP CONSTRAINT IF EXISTS {CHECK}")
    op.execute(f"ALTER TABLE users DROP CONSTRAINT IF EXISTS {FK}")
    op.drop_column("users", "agent_expires_at")
    op.drop_column("users", "agent_purpose")
    op.drop_column("users", "sponsor_user_id")
    op.drop_column("users", "principal_type")
