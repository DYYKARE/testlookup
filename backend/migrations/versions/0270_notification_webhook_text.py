"""Make room for sealed personal webhook URLs.

``notification_preferences.slack_webhook_url`` and ``teams_webhook_url`` held
a person's incoming-webhook URL in clear text. The application now stores them
encrypted (``enc:v1:<Fernet token>``), which is longer than the URL, so the
two ``VARCHAR(2000)`` columns become ``TEXT``.

The migration changes the type only. Existing values are sealed by the
application (the hourly maintenance task, or the owner's next save): sealing
needs ``APP_SECRET_KEY``, which a migration job does not always have.

Downgrade narrows the columns again. A value already sealed stays sealed; the
earlier release does not understand it and treats that preference as having
no working webhook until its owner saves the URL again.

Revision ID: 0270
Revises: 0269
"""
from alembic import op
import sqlalchemy as sa

revision = "0270"
down_revision = "0269"
branch_labels = None
depends_on = None

TABLE = "notification_preferences"
COLUMNS = ("slack_webhook_url", "teams_webhook_url")


def upgrade() -> None:
    for column in COLUMNS:
        op.alter_column(
            TABLE, column, existing_type=sa.String(length=2000), type_=sa.Text(), existing_nullable=True,
        )


def downgrade() -> None:
    for column in COLUMNS:
        # A value longer than the old limit cannot be kept; it is removed rather than cut.
        op.execute(f"UPDATE {TABLE} SET {column} = NULL WHERE length({column}) > 2000")
        op.alter_column(
            TABLE, column, existing_type=sa.Text(), type_=sa.String(length=2000), existing_nullable=True,
        )
