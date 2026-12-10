"""A record of completed erasures that a database restore cannot take back.

An erasure's only records were rows in the same PostgreSQL that a backup
dumps. Restoring a backup taken before the erasure brought the person back,
signed in and all, and nothing outside the restored database said that they
had been erased.

With ``ERASURE_LEDGER_DIR`` set, each completed erasure writes one small file
there: ``<job id>.json`` holding the user id, the job id and the time, and
nothing else. The directory must live outside what backup and restore touch (a
host path or a volume of its own). After a restore the hourly maintenance task
compares the ledger with the database and locks out every account the ledger
says was erased but the database shows as not erased; an administrator then
runs the erasure for those accounts again. ``python -m app.services.erasure_ledger``
prints the same comparison.

The ledger holds ids only: it identifies nobody without the database it refers
to, and what it refers to is, after the erasure, a pseudonymised row.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

ACTION_REPLAY_LOCKOUT = "subject_erasure_replay_lockout"


def _directory() -> Optional[Path]:
    from app.core.config import settings

    configured = (settings.ERASURE_LEDGER_DIR or "").strip()
    return Path(configured) if configured else None


def record(*, job_id: uuid.UUID, user_id: uuid.UUID, erased_at: Optional[datetime] = None) -> bool:
    """Write the ledger entry of a completed erasure. Never raises; False when it was not written.

    The erasure itself is already committed: a ledger that cannot be written
    is logged as an error for the operator, not a reason to fail the job.
    """
    directory = _directory()
    if directory is None:
        return False
    entry = {
        "job_id": str(job_id),
        "user_id": str(user_id),
        "erased_at": (erased_at or datetime.now(timezone.utc)).isoformat(),
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Written beside the target and renamed, so a reader never sees half a file.
        handle, temporary = tempfile.mkstemp(dir=directory, prefix=".entry-", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(entry, stream)
        os.replace(temporary, directory / f"{job_id}.json")
    except OSError as exc:
        logger.error("erasure_ledger_not_written", job_id=str(job_id), error_type=type(exc).__name__)
        return False
    return True


def entries() -> list[dict[str, Any]]:
    """Every readable ledger entry. A file that is not a valid entry is skipped with a warning."""
    directory = _directory()
    if directory is None or not directory.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            entry["user_id"] = uuid.UUID(str(entry["user_id"]))
            entry["job_id"] = uuid.UUID(str(entry["job_id"]))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("erasure_ledger_entry_unreadable", file=path.name, error_type=type(exc).__name__)
            continue
        found.append(entry)
    return found


async def pending(db: AsyncSession) -> list[dict[str, Any]]:
    """Ledger entries whose account exists in the database and is not erased there.

    That is the state a restore from an older backup leaves. An account the
    database no longer has at all is not pending: there is nothing to erase.
    """
    from app.models.postgres import User

    listed = entries()
    if not listed:
        return []
    ids = list({entry["user_id"] for entry in listed})
    rows = (
        await db.execute(select(User.id).where(User.id.in_(ids), User.erased_at.is_(None)))
    ).scalars().all()
    not_erased = set(rows)
    seen: set[uuid.UUID] = set()
    out = []
    for entry in listed:
        if entry["user_id"] in not_erased and entry["user_id"] not in seen:
            seen.add(entry["user_id"])
            out.append(entry)
    return out


async def lock_out_pending(db: AsyncSession) -> list[uuid.UUID]:
    """Lock out every account the ledger says was erased and the database shows as not. Stages; the caller commits.

    Each account is deactivated and loses its sessions, access tokens and API
    keys, with one access-audit row. Its data is still there: an administrator
    runs the erasure again. An account already locked out is left as it is, so
    the hourly run does not write the same audit row again.
    """
    from app.models.postgres import User
    from app.services import user_lockout
    from app.services.access_audit_service import log_access_change

    locked: list[uuid.UUID] = []
    for entry in await pending(db):
        user = await db.get(User, entry["user_id"])
        if user is None or not user.is_active:
            continue
        user.is_active = False
        await user_lockout.stage_credential_revocation(db, user.id)
        await log_access_change(
            db, ACTION_REPLAY_LOCKOUT, None, target_user_id=user.id,
            before_value={"is_active": True},
            after_value={"job_id": str(entry["job_id"]), "erased_at": entry.get("erased_at")},
        )
        locked.append(user.id)
    if locked:
        logger.error(
            "erasure_ledger_accounts_restored", count=len(locked),
            action="locked out; run the erasure again for each (python -m app.services.erasure_ledger lists them)",
        )
    return locked


async def _report() -> int:
    import sys

    from app.db.postgres import AsyncSessionLocal

    def say(line: str) -> None:
        sys.stdout.write(line + "\n")

    if _directory() is None:
        say("ERASURE_LEDGER_DIR is not set: no ledger is kept.")
        return 0
    async with AsyncSessionLocal() as db:
        waiting = await pending(db)
    say(f"{len(entries())} erasure(s) in the ledger; {len(waiting)} not erased in this database.")
    for entry in waiting:
        say(f"  user {entry['user_id']}  erased {entry.get('erased_at')}  job {entry['job_id']}")
    return 1 if waiting else 0


def main() -> int:
    """The command-line entry point: print the comparison; status 1 while an account is waiting."""
    import asyncio

    return asyncio.run(_report())


if __name__ == "__main__":  # pragma: no cover - a thin command-line wrapper
    import sys

    sys.exit(main())
