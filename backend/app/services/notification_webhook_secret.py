"""Personal Slack and Teams webhook URLs, sealed at rest.

An incoming-webhook URL is a bearer credential: whoever holds it can post into
the channel. The deployment-wide webhooks were already encrypted and answered
only as "set"; a person's own webhook in ``notification_preferences`` was a
clear-text column that the API returned, so a reader of the database or of an
unencrypted backup could post into people's channels.

The two columns now hold ``enc:v1:<Fernet token>`` (the same key ring as
``secret_refs``). A value written by an earlier release is still read as the
URL it is and is sealed by the hourly maintenance task
(:func:`seal_stored_plaintext`) or the next time its owner saves.
"""
from __future__ import annotations

from typing import Any, Optional
from urllib.parse import urlsplit

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.secret_service import decrypt_value, encrypt_value

logger = structlog.get_logger(__name__)

PREFIX = "enc:v1:"
_BATCH = 500
FIELDS = ("slack_webhook_url", "teams_webhook_url")


def is_sealed(stored: Optional[str]) -> bool:
    return bool(stored) and str(stored).startswith(PREFIX)


def seal(url: Optional[str]) -> Optional[str]:
    """The value to store for ``url``; ``None`` and blank stay ``None``; a sealed value is kept."""
    if url is None or not str(url).strip():
        return None
    if is_sealed(url):
        return url
    return PREFIX + encrypt_value(str(url).strip())


def unseal(stored: Optional[str]) -> Optional[str]:
    """The URL behind a stored value.

    A value from before sealing is returned as it is. A sealed value that no
    current or previous key opens gives ``None`` (and a warning): delivery then
    falls back exactly as for a preference with no webhook of its own.
    """
    if not stored:
        return None
    if not is_sealed(stored):
        return stored
    url = decrypt_value(stored[len(PREFIX):])
    if url is None:
        logger.warning("notification_webhook_unreadable")
    return url


def host_hint(stored: Optional[str]) -> Optional[str]:
    """The host of the saved webhook, for the settings page; never the path, which is the secret."""
    url = unseal(stored)
    if not url:
        return None
    try:
        return urlsplit(url).hostname or None
    except ValueError:
        return None


def with_hints(pref: Any) -> Any:
    """Attach ``slack_webhook_host`` / ``teams_webhook_host`` to a preference about to be returned.

    Plain attributes on the instance, read by ``NotificationPreferenceResponse``;
    they are not columns and are never written back.
    """
    for channel in ("slack", "teams"):
        setattr(pref, f"{channel}_webhook_host", host_hint(getattr(pref, f"{channel}_webhook_url", None)))
    return pref


def apply(pref: Any, field: str, submitted: Optional[str]) -> None:
    """Write one submitted webhook value onto a preference.

    ``None`` keeps what is stored (the API never returns the URL, so a client
    that edits other fields has nothing to send back); an empty string removes
    it; anything else replaces it.
    """
    if submitted is None:
        return
    setattr(pref, field, seal(submitted))


async def seal_stored_plaintext(db: AsyncSession) -> int:
    """Seal up to one batch of values written before sealing. Stages only; the caller commits."""
    from app.models.postgres import NotificationPreference as Pref

    def _plain(column: Any) -> Any:
        return column.is_not(None) & (column != "") & ~column.startswith(PREFIX, autoescape=True)

    rows = (
        await db.execute(
            select(Pref)
            .where(or_(_plain(Pref.slack_webhook_url), _plain(Pref.teams_webhook_url)))
            .limit(_BATCH)
        )
    ).scalars().all()
    for row in rows:
        for field in FIELDS:
            setattr(row, field, seal(getattr(row, field)))
    if rows:
        logger.info("notification_webhooks_sealed", count=len(rows))
    return len(rows)
