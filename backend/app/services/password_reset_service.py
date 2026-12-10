"""Password-reset tokens: issue, self-service request, redeem (W17b ADM-02).

Anti-enumeration is the design constraint. ``POST /auth/password/forgot``
answers the same 202 for every address and does the account lookup, the
per-mailbox limit and the send in ``routers.auth.process_forgot_request`` (via
:func:`stage_forgot_token`), scheduled as
a background task *after* the response — so neither the body nor the latency
says whether an account exists.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.postgres import PasswordResetToken, User, UserRole
from app.services.account_links_service import (
    FORGOT_LIVE_LINKS,
    FORGOT_PER_EMAIL_PER_HOUR,
    FORGOT_PER_EMAIL_TOTAL_PER_HOUR,
    PASSWORD_RESET_LIFETIME,
    send_link_email,
    smtp_enabled,
)
from app.services.notification.email_templates import render_password_reset_email
from app.services.one_time_tokens import hash_ip, new_token

logger = logging.getLogger(__name__)

FORGOT_ACCEPTED_DETAIL = "If an account exists for that address, a reset link is on its way."


async def create_password_reset_token(
    db: AsyncSession,
    user: User,
    *,
    issued_by: Optional[User] = None,
    request_ip: Optional[str] = None,
    keep_live: int = 1,
) -> tuple[str, datetime]:
    """Stage a new token for ``user`` and kill the older unused ones. Caller commits.

    ``keep_live`` is how many unused tokens the user may hold once this one is
    added. The default of one is the administrator's link: it replaces every
    earlier one. A self-service request keeps the newest few, so a request
    made by someone else does not cancel the link the owner was just sent.
    Redeeming any link still spends them all.

    Returns ``(raw token, expires_at)``; only the hash is written.
    """
    now = datetime.now(timezone.utc)
    spend = update(PasswordResetToken).where(
        PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)
    )
    if keep_live > 1:
        kept = (
            await db.execute(
                select(PasswordResetToken.id)
                .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
                .order_by(PasswordResetToken.created_at.desc(), PasswordResetToken.id.desc())
                .limit(keep_live - 1)
            )
        ).scalars().all()
        if kept:
            spend = spend.where(PasswordResetToken.id.not_in(kept))
    await db.execute(spend.values(used_at=now))
    raw, token_hash = new_token()
    expires_at = now + PASSWORD_RESET_LIFETIME
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=expires_at,
            issued_by_user_id=issued_by.id if issued_by else None,
            request_ip_hash=hash_ip(request_ip),
        )
    )
    await db.flush()
    return raw, expires_at


async def email_password_reset(to_email: str, link: str, *, issued_by_admin: bool) -> bool:
    minutes = int(PASSWORD_RESET_LIFETIME.total_seconds() // 60)
    html_body = render_password_reset_email(link, minutes, issued_by_admin)
    text_body = (
        "Reset your TestLookup password with this link (it works once and expires in "
        f"{minutes} minutes):\n\n{link}\n\nIf you did not ask for it, ignore this email."
    )
    return await send_link_email(to_email, "Reset your TestLookup password", html_body, text_body)


async def _within_mailbox_limit(email: str, request_ip: Optional[str] = None) -> bool:
    """Two ceilings per mailbox per hour: one for the requesting address
    (``FORGOT_PER_EMAIL_PER_HOUR``) and a larger one for all addresses together
    (``FORGOT_PER_EMAIL_TOTAL_PER_HOUR``).

    With one counter per mailbox, three requests from anywhere stopped the
    owner's own for an hour. Fails CLOSED when Redis is down: a missed reset
    mail is a nuisance; an unthrottled mailbox flood is abuse.
    """
    mailbox = hashlib.sha256(email.lower().encode("utf-8")).hexdigest()
    requester = hash_ip(request_ip) or "unknown"
    try:
        from app.db.redis_client import get_redis

        redis = get_redis()
        for key, ceiling in (
            (f"pwreset:forgot:{mailbox}:{requester}", FORGOT_PER_EMAIL_PER_HOUR),
            (f"pwreset:forgot:{mailbox}", FORGOT_PER_EMAIL_TOTAL_PER_HOUR),
        ):
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 3600)
            if int(count) > ceiling:
                return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("forgot_password_limiter_unavailable: %s", type(exc).__name__)
        return False


async def _self_service_allowed(db: AsyncSession, user: User) -> bool:
    if not user.is_active:
        return False
    if settings.SSO_ENABLED:
        from app.services.sso_service import is_sso_enforced

        if await is_sso_enforced(db):
            is_admin = user.role == UserRole.ADMIN or str(user.role) == UserRole.ADMIN.value
            if not (is_admin and settings.SSO_ADMIN_FALLBACK_ENABLED):
                return False
    return True


async def stage_forgot_token(db: AsyncSession, email: str, request_ip: Optional[str]) -> Optional[tuple[str, str]]:
    """The checks and the token of ``/auth/password/forgot``; the caller commits, then mails.

    Returns ``(raw token, mailbox)`` or ``None`` on every silent skip: SMTP off,
    the per-mailbox limit reached, no such account, inactive, or SSO-only.
    Stage-only (the transaction-boundary rule): the router's background task
    owns the session and the commit.
    """
    if not await smtp_enabled():
        logger.info("forgot_password_skipped: reason=smtp_off")
        return None
    if not await _within_mailbox_limit(email, request_ip):
        logger.info("forgot_password_skipped: reason=rate_limited") # gitleaks:allow -- field/event identifier, not credential material
        return None
    user = (
        await db.execute(select(User).where(func.lower(User.email) == email.lower()))
    ).scalar_one_or_none()
    if user is None or not await _self_service_allowed(db, user):
        logger.info("forgot_password_skipped: reason=no_eligible_account")
        return None
    raw, _expires = await create_password_reset_token(
        db, user, request_ip=request_ip, keep_live=FORGOT_LIVE_LINKS
    )
    return raw, user.email
