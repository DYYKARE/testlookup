"""What deactivating an account revokes.

``is_active = False`` on its own only *pauses* a person's credentials: every
refresh token, every access token already issued and every API key starts
working again the moment the flag is flipped back. An account is normally
deactivated because its holder left or because it is suspected compromised, and
in both cases the credentials that existed before the deactivation must not
outlive it.

Two halves, because the caller owns the transaction:

* :func:`stage_credential_revocation` runs **inside** it — the access-token
  cutoff, the sessions and the keys commit together with the flag, or not at
  all.
* :func:`finish_credential_revocation` runs **after** the commit and clears
  what lives outside the database (cached streaming credentials, open
  live-session tokens). It is best effort and never raises: the durable half
  has already taken effect.

Subject erasure has its own lock-out
(:func:`app.services.subject_erasure_service.stage_lockout`) with the same
shape; it also tombstones the row, which a deactivation must not.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import ApiKey, RefreshTokenRecord

logger = structlog.get_logger(__name__)

#: ``AsyncSession.info`` key under which a service that does not own the commit
#: (SCIM) leaves what it staged for the route to finish.
_PENDING = "user_lockout.pending"


@dataclass(frozen=True)
class RevokedCredentials:
    """What :func:`stage_credential_revocation` revoked, for the after-commit half."""

    user_id: uuid.UUID
    sessions: int = 0
    key_hashes: tuple[str, ...] = field(default_factory=tuple)


async def stage_credential_revocation(db: AsyncSession, user_id: uuid.UUID) -> RevokedCredentials:
    """Revoke everything ``user_id`` could authenticate with. Flushes nothing itself; the caller commits.

    * every access token issued before now (the durable per-user cutoff),
    * every refresh token (the sessions are deleted, as on erasure),
    * every active API key (``is_active = False``; re-activating the account
      does not bring them back — the person mints new ones).
    """
    from app.core.token_revocation import revoke_all_user_tokens

    await revoke_all_user_tokens(user_id, db)
    deleted = await db.execute(delete(RefreshTokenRecord).where(RefreshTokenRecord.user_id == user_id))
    hashes = (
        await db.execute(
            select(ApiKey.key_hash).where(ApiKey.user_id == user_id, ApiKey.is_active.is_(True))
        )
    ).scalars().all()
    if hashes:
        await db.execute(
            update(ApiKey).where(ApiKey.user_id == user_id, ApiKey.is_active.is_(True)).values(is_active=False)
        )
    sessions = int(getattr(deleted, "rowcount", 0) or 0)
    logger.info("user_credentials_revoked", user_id=str(user_id), sessions=sessions, api_keys=len(hashes))
    return RevokedCredentials(user_id=user_id, sessions=sessions, key_hashes=tuple(h for h in hashes if h))


async def stage_session_revocation(db: AsyncSession, user_id: uuid.UUID) -> RevokedCredentials:
    """End every session of ``user_id`` and leave the account and its API keys as they are. The caller commits.

    For an administrator who suspects a session was taken over but has no
    reason to deactivate the person: every access token issued before now
    stops working and every refresh token is deleted, so each device signs in
    again. Finish with :func:`finish_credential_revocation` after the commit
    (it also ends open live sessions).
    """
    from app.core.token_revocation import revoke_all_user_tokens

    await revoke_all_user_tokens(user_id, db)
    deleted = await db.execute(delete(RefreshTokenRecord).where(RefreshTokenRecord.user_id == user_id))
    sessions = int(getattr(deleted, "rowcount", 0) or 0)
    logger.info("user_sessions_revoked", user_id=str(user_id), sessions=sessions)
    return RevokedCredentials(user_id=user_id, sessions=sessions)


async def stage_project_key_revocation(
    db: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID,
) -> RevokedCredentials:
    """Switch off ``user_id``'s active API keys that are bound to ``project_id``. The caller commits.

    For a person who is removed from a project: a key bound to it would otherwise outlive the membership
    it was minted under. Their other keys (unbound, or bound elsewhere) are untouched, and so are their
    sessions. Finish with :func:`finish_key_revocation` after the commit.
    """
    mine = (ApiKey.user_id == user_id, ApiKey.project_id == project_id, ApiKey.is_active.is_(True))
    hashes = (await db.execute(select(ApiKey.key_hash).where(*mine))).scalars().all()
    if hashes:
        await db.execute(update(ApiKey).where(*mine).values(is_active=False))
        logger.info("project_bound_keys_revoked", user_id=str(user_id), project_id=str(project_id),
                    api_keys=len(hashes))
    return RevokedCredentials(user_id=user_id, key_hashes=tuple(h for h in hashes if h))


async def finish_key_revocation(revoked: RevokedCredentials | None) -> None:
    """After the commit: drop the cached streaming credential of each revoked key. Never raises."""
    if revoked is None:
        return
    try:
        from app.services.live_event_authz import forget_streaming_key_hash

        for key_hash in revoked.key_hashes:
            await forget_streaming_key_hash(key_hash)
    except Exception as exc:  # the keys are already inactive; the cache expires on its own TTL
        logger.warning("user_lockout_key_cache_not_cleared", user_id=str(revoked.user_id), error=str(exc))


async def finish_credential_revocation(revoked: RevokedCredentials | None) -> None:
    """After the commit: drop cached streaming credentials and end open live sessions. Never raises."""
    if revoked is None:
        return
    await finish_key_revocation(revoked)
    try:
        from app.services import stream_service

        await stream_service.revoke_session_tokens_for_user(revoked.user_id)
    except Exception as exc:
        logger.warning("user_lockout_live_sessions_not_ended", user_id=str(revoked.user_id), error=str(exc))


async def stage_for_caller_commit(db: AsyncSession, user_id: uuid.UUID) -> RevokedCredentials:
    """:func:`stage_credential_revocation`, remembered on the session for :func:`finish_staged`.

    For a service several layers below the route that commits (SCIM): the route
    cannot see the return value, so it rides on ``db.info`` instead.
    """
    revoked = await stage_credential_revocation(db, user_id)
    db.info.setdefault(_PENDING, []).append(revoked)
    return revoked


async def finish_staged(db: AsyncSession) -> None:
    """After the commit: finish everything :func:`stage_for_caller_commit` staged on ``db``. Never raises."""
    info = getattr(db, "info", None)
    pending = info.pop(_PENDING, []) if isinstance(info, dict) else []
    for revoked in pending:
        await finish_credential_revocation(revoked)
