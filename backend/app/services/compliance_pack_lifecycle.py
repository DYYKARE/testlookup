"""Early release and deletion for compliance packs (S4).

A pack is generated with ``retention_expires_at = now + 7 years`` and the
nightly purge already deletes packs past it. Until now that window was
enforced only on the way OUT: nothing could retire a pack sooner, and nothing
stopped a deletion ignoring the window entirely, because no delete path
existed.

**Two steps, and the split is the guard.** ``retire_early`` moves
``retention_expires_at`` to now; the existing purge then collects the pack on
its next sweep, using the object-then-row ordering it already gets right (the
object is deleted first, so a failed object delete leaves the row for the next
sweep to retry). ``deletion_blockers`` refuses an immediate delete while the
pack is still inside its window — retire it first, deliberately, and the
refusal names why.

**On holds (W22a ACT-05).** A pack covered by a live retention hold (on the
project, the pack, or its release) can be neither deleted nor retired. That
check needs a session, and ``deletion_blockers`` is deliberately sync and
session-free, so it lives in the ROUTES (``routers/compliance_packs.py``):
they call ``retention_hold_service.holds_covering_pack`` and put its
``Held: <reason>`` sentences ahead of the window blocker below. The policy
purge excludes held packs through ``retention_hold_service.pack_not_held``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import structlog
from sqlalchemy import select

from app.models.postgres import CompliancePack

logger = structlog.get_logger(__name__)


def deletion_blockers(pack: Any, *, now: Optional[datetime] = None) -> list[str]:
    """Reasons this pack must not be deleted right now, or an empty list.

    Every blocker is collected rather than returning on the first, so clearing
    one does not reveal another on the next attempt.

    The retention-WINDOW blocker only. The retention-HOLD check (W22a) is not
    here: this function is sync and session-free, so the delete / retire routes
    read ``retention_hold_service.holds_covering_pack`` and list its
    ``Held: <reason>`` sentences first, ahead of these.
    """
    now = now or datetime.now(timezone.utc)
    blockers: list[str] = []

    expires = getattr(pack, "retention_expires_at", None)
    if expires is not None:
        # Naive timestamps come back from some drivers; compare in UTC.
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires > now:
            blockers.append(
                f"retention window runs to {expires.isoformat()} — retire the "
                "pack early first if it really should go now"
            )

    return blockers


def retire_early(
    pack: Any, *, now: Optional[datetime] = None, reason: str = ""
) -> datetime:
    """Bring a pack's retention window forward to now. Stages; caller commits.

    Deliberately does NOT delete. The nightly purge already deletes packs past
    their window, and duplicating that here would mean two implementations of
    the object-then-row ordering — the sequence that makes a failed object
    delete retryable rather than an orphaned row.
    """
    stamped = now or datetime.now(timezone.utc)
    pack.retention_expires_at = stamped
    logger.info(
        "compliance_pack_retired_early",
        pack_id=str(getattr(pack, "id", "")),
        project_id=str(getattr(pack, "project_id", "")),
        reason=(reason or "")[:500],
    )
    return stamped


#: ``settings_audit_log.action`` values for the end of a pack's life. The table is never purged and does not
#: cascade with the project, so these rows outlive the pack they describe.
PACK_AUDIT_RETIRED = "pack_retired"
PACK_AUDIT_DELETED = "pack_deleted"
PACK_AUDIT_PURGED = "pack_purged"


def pack_audit_row(pack: Any, action: str, *, actor: Any = None, reason: Optional[str] = None):
    """A tombstone for a compliance pack: who ended it, why, and which pack it was.

    A pack is signed audit evidence. Retiring or deleting one used to leave only a process log line, so once
    the row was gone nothing durable said the pack had existed, what its manifest digest was, or who removed it.
    The row carries the identifiers a reviewer needs to match an exported copy against: project, release,
    manifest digest and signing key. Stages nothing itself; the caller adds it to the transaction that makes
    the change, so the two commit together or not at all.
    """
    from app.models.postgres import SettingsAuditLog  # noqa: PLC0415

    def _field(name: str) -> str:
        value = getattr(pack, name, None)
        return f"{name}={value}" if value is not None else f"{name}="

    return SettingsAuditLog(
        setting_key=f"compliance_pack:{getattr(pack, 'id', '')}",
        action=action,
        actor_id=getattr(actor, "id", None),
        actor_name=(getattr(actor, "username", None) or getattr(actor, "email", None)) if actor else None,
        changed_fields=[_field(name) for name in ("project_id", "release_id", "manifest_sha256", "signing_key_id")],
        reason=(reason or None) and reason[:2000],
    )


async def get_pack_for_write(db, pack_id: uuid.UUID):
    """Load a pack for a mutating operation. Read-only; caller owns the session."""
    return (
        await db.execute(select(CompliancePack).where(CompliancePack.id == pack_id))
    ).scalar_one_or_none()
