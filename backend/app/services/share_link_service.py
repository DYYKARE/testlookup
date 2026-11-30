"""
Share Link Service — create, validate, revoke time-limited report share tokens.

The raw token is returned to the creator **once** and never stored; only the
SHA-256 digest lives in ``report_share_links.token_hash``. A database
compromise therefore cannot leak active share URLs.
"""
from __future__ import annotations

import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_token
from app.models.postgres import Project, ReportShareLink, User

logger = logging.getLogger("services.share_link")


class CreatedShareLink(NamedTuple):
    link: ReportShareLink
    raw_token: str  # shown once, never persisted


async def create_share_link(
    db: AsyncSession,
    run_id: uuid.UUID,
    project_id: uuid.UUID,
    created_by: User,
    layout: str = "executive",
    expiry_days: int = 7,
) -> CreatedShareLink:
    """Generate a unique share token, persist only its hash, return both."""
    raw_token = secrets.token_urlsafe(48)  # 64-char base64
    expires_at = datetime.now(timezone.utc) + timedelta(days=expiry_days)

    link = ReportShareLink(
        run_id=run_id,
        project_id=project_id,
        token_hash=hash_token(raw_token),
        report_layout=layout,
        created_by_id=created_by.id,
        created_by_name=created_by.username or created_by.full_name,
        expires_at=expires_at,
    )
    db.add(link)
    await db.flush()
    return CreatedShareLink(link=link, raw_token=raw_token)


async def _require_creator_still_has_access(db: AsyncSession, link: ReportShareLink) -> None:
    """A link speaks for its creator, so it lasts only as long as their access.

    The public view never looked at the creator: removing someone from the
    project, deactivating them or deleting them left every link they had
    minted serving the report for up to 30 days (E2E 2026-10-10).
    """
    from app.core.deps import get_accessible_project_ids  # noqa: PLC0415
    from app.models.postgres import User  # noqa: PLC0415

    creator = (
        await db.get(User, link.created_by_id) if link.created_by_id is not None else None
    )
    if creator is None or not creator.is_active:
        raise ValueError("This share link is no longer valid")
    accessible = await get_accessible_project_ids(db, creator)
    if accessible is not None and link.project_id not in accessible:
        raise ValueError("This share link is no longer valid")


async def _require_active_project(db: AsyncSession, link: ReportShareLink) -> None:
    """An anonymous credential must stop at the project's archive boundary."""
    project = await db.get(Project, link.project_id)
    if project is None or project.is_active is not True:
        raise ValueError("This share link is no longer valid")


async def validate_share_link(
    db: AsyncSession,
    token: str,
) -> ReportShareLink:
    """
    Look up token by its SHA-256 hash, then require an active project, a
    still-authorized creator, and a link that is neither revoked nor expired.
    Increments access_count, updates last_accessed_at.
    Raises ValueError if any validation condition fails.
    """
    token_hash = hash_token(token)
    result = await db.execute(
        select(ReportShareLink).where(ReportShareLink.token_hash == token_hash)
    )
    link = result.scalar_one_or_none()

    if link is None:
        raise ValueError("Invalid share link")

    if link.is_revoked:
        raise ValueError("This share link has been revoked")

    if link.expires_at < datetime.now(timezone.utc):
        raise ValueError("This share link has expired")

    await _require_active_project(db, link)
    await _require_creator_still_has_access(db, link)

    link.access_count = (link.access_count or 0) + 1
    link.last_accessed_at = datetime.now(timezone.utc)

    return link


async def revoke_share_link(
    db: AsyncSession,
    link_id: uuid.UUID,
) -> None:
    """Mark a share link as revoked."""
    result = await db.execute(
        select(ReportShareLink).where(ReportShareLink.id == link_id)
    )
    link = result.scalar_one_or_none()
    if link is None:
        raise ValueError("Share link not found")

    link.is_revoked = True


async def list_share_links(
    db: AsyncSession,
    run_id: uuid.UUID,
) -> list[ReportShareLink]:
    """List all share links for a run (active + expired + revoked).

    Raw tokens are not returned — callers only see metadata (id, layout,
    expiry, revocation status). The share URL shown to the creator at
    creation time is the only place the raw token is ever exposed.
    """
    result = await db.execute(
        select(ReportShareLink)
        .where(ReportShareLink.run_id == run_id)
        .order_by(ReportShareLink.created_at.desc())
    )
    return list(result.scalars().all())
