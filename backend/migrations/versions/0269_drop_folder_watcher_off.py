"""Disable drop-folder polling where nobody explicitly configured its flag.

Migration 0254 seeded ``drop_folder_watcher`` ON. Direct bucket polling treats
the object's first key segment as project authority, while the bundled
versitygw deployment has only the backend's root principal. The worker now
also requires ``DROP_FOLDER_PRINCIPAL_ISOLATION=true``; this migration makes
the mutable flag safe by default for new and untouched existing installs.

Only 0254's exact untouched seed is changed: its original description and
scope, ON, no actor, and equal creation/update timestamps. A hand-created or
administrator-edited row keeps its value. A marker identifies the row changed
here so downgrade can restore only that still-unedited row.

Revision ID: 0269
Revises: 0268
"""
from alembic import op
import sqlalchemy as sa

revision = "0269"
down_revision = "0268"
branch_labels = None
depends_on = None

#: Named ``_FLAGS`` so the feature-flag catalogue guard reads the key.
_FLAGS = ("drop_folder_watcher",)
_FLAG_KEY = _FLAGS[0]

SEED_DESCRIPTION = (
    "ON: a beat sweep polls <project>/runs/<build>/ in the object store every minute and queues each new "
    "upload_complete.json for ingestion (no webhook needed). OFF: the sweep does nothing."
)
MARKER = (
    " Default OFF since migration 0269: direct bucket polling requires "
    "declared project-scoped storage principals."
)
UNTOUCHED_SEED = (
    "enabled_global = true AND updated_by_user_id IS NULL AND updated_at = created_at "
    f"AND description = '{SEED_DESCRIPTION}' AND enabled_projects IS NULL "
    "AND enabled_roles IS NULL AND rollout_percent = 100"
)

UPGRADE_SQL = (
    "UPDATE feature_flags SET enabled_global = false, updated_at = now(), "
    f"description = COALESCE(description, '') || '{MARKER}' "
    f"WHERE key = '{_FLAG_KEY}' AND " + UNTOUCHED_SEED
)

DOWNGRADE_SQL = (
    "UPDATE feature_flags SET enabled_global = true, updated_at = created_at, "
    f"description = REPLACE(description, '{MARKER}', '') "
    f"WHERE key = '{_FLAG_KEY}' AND enabled_global = false AND updated_by_user_id IS NULL "
    f"AND strpos(description, '{MARKER}') > 0"
)


def upgrade() -> None:
    op.execute(sa.text(UPGRADE_SQL))


def downgrade() -> None:
    op.execute(sa.text(DOWNGRADE_SQL))
