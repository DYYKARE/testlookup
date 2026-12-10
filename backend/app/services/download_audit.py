"""Audit rows for downloads of bulk project data.

A project export can hold members' e-mail addresses and the whole test
history; a compliance pack is signed release evidence. Creating either was
recorded, taking a copy was not, so after an account or a key was misused
nothing durable said which archives had left. Each download now adds one
``settings_audit_log`` row naming the archive, the project and who took it.

The functions build the row and stage nothing: the route adds it and commits
before the first byte is sent, so a download that cannot be recorded is not
served.
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

EXPORT_DOWNLOADED = "export_downloaded"
PACK_DOWNLOADED = "pack_downloaded"

#: How the caller proved who they are.
VIA_SESSION = "session"
VIA_TICKET = "ticket"


def _actor_name(actor: Any) -> Optional[str]:
    if actor is None:
        return None
    return getattr(actor, "username", None) or getattr(actor, "email", None)


def export_download_row(job: Any, *, actor: Any = None, actor_id: Optional[uuid.UUID] = None, via: str):
    """One project-export download: the job, its project and size, and the account that took it."""
    from app.models.postgres import SettingsAuditLog  # noqa: PLC0415

    return SettingsAuditLog(
        setting_key=f"project_export:{getattr(job, 'id', '')}",
        action=EXPORT_DOWNLOADED,
        actor_id=getattr(actor, "id", None) or actor_id,
        actor_name=_actor_name(actor),
        changed_fields=[
            f"project_id={getattr(job, 'project_id', None) or ''}",
            f"bytes={getattr(job, 'bytes', None) if getattr(job, 'bytes', None) is not None else ''}",
            f"via={via}",
        ],
    )


def pack_download_row(pack: Any, *, actor: Any = None):
    """One compliance-pack download, with the identifiers that match it to an exported copy."""
    from app.services.compliance_pack_lifecycle import pack_audit_row  # noqa: PLC0415

    return pack_audit_row(pack, PACK_DOWNLOADED, actor=actor)
