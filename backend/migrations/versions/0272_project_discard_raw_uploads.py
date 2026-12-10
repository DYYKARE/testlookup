"""A per-project switch to keep no copy of the uploaded report file.

Every upload is archived byte for byte under ``uploads/<project>/<run>/`` for
audit and replay, before it is parsed and with nothing redacted. A report file
can carry whatever the tests printed: tokens, customer data, personal data. A
project had no way to say "do not keep the original".

``projects.discard_raw_uploads`` is ``NOT NULL DEFAULT false``, so every
existing project keeps archiving exactly as before; a QA lead turns it on.
With it on, the worker parses the upload and stores no copy of the file. The
parsed results are unaffected. Adding a NOT NULL column with a constant
default is metadata-only on PostgreSQL 11+.

Nothing already archived is removed by this migration or by the switch: the
project's retention policy and "Delete run" do that.

Revision ID: 0272
Revises: 0271
"""
from alembic import op
import sqlalchemy as sa

revision = "0272"
down_revision = "0271"
branch_labels = None
depends_on = None

TABLE = "projects"
COLUMN = "discard_raw_uploads"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column(COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN)
