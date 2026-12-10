"""Delete sign-in records that expired long ago.

``refresh_token_records`` and ``password_reset_tokens`` hold one row per
session refresh and per reset link. Nothing removed a row once it had expired:
the tables grew for the life of the install, and each row ties a person to a
moment they signed in or asked for a reset (the reset row also keeps a hash of
the requesting address).

A row is deleted once it has been expired for :data:`KEEP_EXPIRED_DAYS`. An
expired token cannot be used whether or not its row exists (the signed token's
own expiry refuses it first), so nothing that still works is removed; the days
kept are for investigating a recent sign-in.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import PasswordResetToken, RefreshTokenRecord

#: Days an expired row is kept before it is deleted.
KEEP_EXPIRED_DAYS = 30
#: Rows deleted per table per run; the hourly sweep continues where it stopped.
_BATCH = 5000


async def purge_expired_credentials(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """Delete refresh-token and reset-token rows expired for more than the kept days.

    Bounded per run. Stages only: the caller owns the session and the commit.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=KEEP_EXPIRED_DAYS)
    counts: dict[str, int] = {}
    for name, model in (
        ("refresh_token_records", RefreshTokenRecord),
        ("password_reset_tokens", PasswordResetToken),
    ):
        expired = select(model.id).where(model.expires_at < cutoff).limit(_BATCH)
        result = await db.execute(
            delete(model).where(model.id.in_(expired)).execution_options(synchronize_session=False)
        )
        counts[name] = int(getattr(result, "rowcount", 0) or 0)
    return counts
