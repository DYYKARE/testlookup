"""Give refresh tokens a session they belong to.

A refresh token was a row on its own: nothing tied the tokens of one sign-in
together or said when and from where it began. So a person could not see
their sessions or end one of them, and the only "sign out" was every device.

``family_id`` is the session: set at sign-in and copied on every rotation.
``session_started_at``, ``last_used_at``, ``client_address`` and ``client_agent``
are what the owner sees in the session list. All five are nullable and are not
backfilled: tokens issued before this migration belong to no session until
their next rotation gives them one.

Revision ID: 0271
Revises: 0270
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0271"
down_revision = "0270"
branch_labels = None
depends_on = None

TABLE = "refresh_token_records"
INDEX = "ix_rtr_family_id"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("family_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column(TABLE, sa.Column("session_started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("client_address", sa.String(length=45), nullable=True))
    op.add_column(TABLE, sa.Column("client_agent", sa.String(length=300), nullable=True))
    # Built concurrently, outside the migration's transaction: a plain CREATE
    # INDEX would block every sign-in and refresh for the length of the build.
    with op.get_context().autocommit_block():
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ON {TABLE} (family_id)")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    for column in ("client_agent", "client_address", "last_used_at", "session_started_at", "family_id"):
        op.drop_column(TABLE, column)
