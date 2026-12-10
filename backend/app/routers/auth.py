"""Authentication endpoints — register, login, refresh, me, change-password."""
import hashlib
import logging
import uuid as _uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional, Union

from pydantic import BaseModel

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from limits import parse as parse_rate_limit
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_principals import is_agent
from app.core.config import settings
from app.core.deps import (
    _api_key_bound_project,
    get_accessible_project_ids,
    get_current_active_user,
    oauth2_scheme,
    require_interactive_session,
    require_role,
)
from app.core.security import (
    AuthenticationAssurance,
    MFA_CHALLENGE_TOKEN_TYPE,
    MFA_ENROLLMENT_TOKEN_TYPE,
    JWTError,
    decode_token,
    get_password_hash,
    session_is_past_its_lifetime,
    session_started_at,
    verify_password,
)
from app.core.token_revocation import RevocationUnavailable, revoke_all_user_tokens, revoke_jti
from app.db.postgres import get_db
from app.models.postgres import IdentityEventType, User, UserRole
from app.services import mfa_service, ui_dismissal_service
from app.services.auth_session_tokens import issue_access_jwt, issue_mfa_jwt
from app.services.refresh_token_service import (
    RefreshTokenError,
    RefreshTokenReplayError,
    _revoke_family as _revoke_refresh_family,
    issue_refresh_token,
    rotate_refresh_token,
)
from app.models.schemas import (
    AcceptInvitationRequest,
    ChangePasswordRequest,
    FirstTimeResetRequest,
    ResetLinkRequest,
    InvitationPreviewResponse,
    InvitationTokenRequest,
    MfaChallengeResponse,
    MfaEnrollmentRequiredResponse,
    RefreshRequest,
    RedeemResetLinkRequest,
    SelfUpdateProfileRequest,
    TokenResponse,
    UserCreate,
    UIDismissalCreate,
    UIDismissalListResponse,
    UserResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    """A throwaway bcrypt hash used to equalise login timing when the supplied
    username/email doesn't exist (anti user-enumeration). Computed once."""
    import secrets as _secrets

    return get_password_hash(_secrets.token_urlsafe(16))


#: The 403 a closed sign-up answers; the login page reads the same switch from
#: ``GET /auth/options`` and does not offer "Register" at all.
REGISTRATION_DISABLED = {
    "code": "registration_disabled",
    "message": "Self-registration is turned off. Ask an administrator to create your account.",
}


@router.get("/options")
async def auth_options() -> dict:
    """What the sign-in page may offer. Public: it is read before anyone signs in.

    ``password_reset_email`` (W17b ADM-02) is true when SMTP is configured, so
    the login page offers the email form; it reveals nothing about any account.
    ``demo_mode`` is true on the public read-only demo: the login page offers
    one-click demo sign-in and the app shows the demo banner.
    """
    from app.services.account_links_service import smtp_enabled

    return {
        "registration_enabled": settings.REGISTRATION_ENABLED,
        "password_reset_email": await smtp_enabled(),
        "demo_mode": settings.DEMO_MODE,
    }


# ── Invitations (W17b ADM-01) ────────────────────────────────────────────────
# Public, unauthenticated: the invitee has no account yet. Both routes are in
# ``_AUTH_RATE_LIMITS`` and answer one generic 400 for every bad token.


def _record_identity_event(
    db: AsyncSession, event_type: IdentityEventType, user_id: _uuid.UUID, request: Request | None,
    *, detail: dict | None = None,
) -> None:
    """Stage one ``identity_events`` row for a local sign-in or password action; the caller commits.

    The person is both subject and actor. No name is stored (``actor_name`` stays empty), only the
    id and, when the handler has the request, the client address.
    """
    from app.models.postgres import IdentityEvent

    client = getattr(request, "client", None) if request is not None else None
    db.add(IdentityEvent(
        event_type=event_type, user_id=user_id, actor_id=user_id, detail=detail,
        ip_address=getattr(client, "host", None), success=True,
    ))


async def _redeemable_invitation(db: AsyncSession, raw_token: str, *, for_update: bool):
    from app.models.postgres import UserInvitation
    from app.services.account_links_service import invitation_redeemable
    from app.services.one_time_tokens import INVALID_LINK_DETAIL, hash_token

    stmt = select(UserInvitation).where(UserInvitation.token_hash == hash_token(raw_token))
    if for_update:
        stmt = stmt.with_for_update()
    invitation = (await db.execute(stmt)).scalar_one_or_none()
    if not invitation_redeemable(invitation):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_LINK_DETAIL)
    return invitation


async def _invite_needs_sso(db: AsyncSession, role) -> bool:
    """SSO_REQUIRED: only an admin (with the fallback switch) may hold a password."""
    if not settings.SSO_ENABLED:
        return False
    from app.services.sso_service import is_sso_enforced

    if not await is_sso_enforced(db):
        return False
    is_admin = role == UserRole.ADMIN or str(role) == UserRole.ADMIN.value
    return not (is_admin and settings.SSO_ADMIN_FALLBACK_ENABLED)


@router.post("/invitations/preview", response_model=InvitationPreviewResponse)
async def preview_invitation(payload: InvitationTokenRequest, db: AsyncSession = Depends(get_db)):
    """Who invited whom, as what — read by the accept page before the form. Public."""
    from app.models.postgres import Project

    invitation = await _redeemable_invitation(db, payload.token, for_update=False)
    inviter_name = None
    if invitation.invited_by_id:
        inviter = (await db.execute(select(User).where(User.id == invitation.invited_by_id))).scalar_one_or_none()
        if inviter is not None:
            inviter_name = inviter.full_name or inviter.username
    project_names: list[str] = []
    ids = [m.get("project_id") for m in (invitation.project_memberships or []) if isinstance(m, dict)]
    if ids:
        rows = await db.execute(select(Project.name).where(Project.id.in_([_uuid.UUID(str(i)) for i in ids])))
        project_names = sorted(r[0] for r in rows)
    return InvitationPreviewResponse(
        email=invitation.email,
        role=invitation.role,
        invited_by_name=inviter_name,
        expires_at=invitation.expires_at,
        project_names=project_names,
        sso_required=await _invite_needs_sso(db, invitation.role),
    )


@router.post(
    "/invitations/accept",
    response_model=Union[TokenResponse, MfaEnrollmentRequiredResponse],
    status_code=201,
)
async def accept_invitation(
    payload: AcceptInvitationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Redeem an invitation: create the account with the invited role and projects, sign in.

    Works with ``REGISTRATION_ENABLED=false`` — the invitation is the
    authorisation. Single use under ``SELECT … FOR UPDATE``. When the workspace
    requires MFA for the role, answers the login flow's enrollment shape instead
    of tokens (an invite never skips the second factor).
    """
    from app.core.deps import invalidate_membership_cache
    from app.core.permissions import job_roles_in
    from app.models.postgres import Project, ProjectMember
    from app.services.access_audit_service import log_access_change

    from app.services.user_account_guards import refuse_reserved_username

    refuse_reserved_username(username=payload.username)  # W31 E-4: "erased-…" is the pseudonym space
    invitation = await _redeemable_invitation(db, payload.token, for_update=True)
    if await _invite_needs_sso(db, invitation.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="SSO is required for this workspace. Sign in with SSO instead of setting a password.",
        )
    clash = await db.execute(
        select(User.email, User.username).where(
            (func.lower(User.email) == invitation.email.lower()) | (User.username == payload.username)
        )
    )
    for row in clash:
        if row.email.lower() == invitation.email.lower():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists. Sign in instead.")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That username is taken. Choose another.")

    user = User(
        email=invitation.email,
        username=payload.username,
        full_name=payload.full_name,
        hashed_password=get_password_hash(payload.password),
        role=invitation.role,
        additional_roles=[r.value for r in job_roles_in(getattr(invitation, "additional_roles", None))] or None,
        must_change_password=False,
    )
    db.add(user)
    await db.flush()

    granted = 0
    for m in invitation.project_memberships or []:
        try:
            project_id = _uuid.UUID(str(m.get("project_id")))
        except (ValueError, AttributeError):
            continue
        project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
        if project is None or not getattr(project, "is_active", True):
            continue  # archived since the invite: skip, never fail the whole accept
        role_value = str(m.get("role") or UserRole.QA_ENGINEER.value)
        member_extras = [r.value for r in job_roles_in(m.get("additional_roles")) if r.value != role_value]
        db.add(ProjectMember(
            user_id=user.id, project_id=project_id, role=role_value, additional_roles=member_extras or None,
        ))
        added: dict = {"role": role_value, "via": "invitation"}
        if member_extras:
            added["additional_roles"] = member_extras
        await log_access_change(
            db, "member_added", None, target_user_id=user.id, project_id=project_id, after_value=added,
        )
        granted += 1

    now = datetime.now(timezone.utc)
    invitation.is_used = True
    invitation.used_at = now
    invitation.accepted_user_id = user.id
    await db.flush()

    policy = await mfa_service.load_policy(db)
    requirement = await mfa_service.evaluate_login_requirement(db, user, policy)
    if requirement is mfa_service.LoginRequirement.ENROLL:
        enroll_token, _jti, ttl = await issue_mfa_jwt(db, str(user.id), MFA_ENROLLMENT_TOKEN_TYPE)
        await db.commit()
        await invalidate_membership_cache(user.id)
        logger.info("Invitation accepted (MFA enrollment owed): user_id=%s projects=%d", user.id, granted)
        return MfaEnrollmentRequiredResponse(
            enrollment_token=enroll_token, expires_in=ttl, required_for_role=policy.required_for_role,
        )

    access_token = await issue_access_jwt(db, str(user.id))
    refresh_token = await issue_refresh_token(
        db, user.id, authentication_assurance=AuthenticationAssurance.PASSWORD
    )
    await mfa_service.register_successful_login(db, user)
    _record_identity_event(
        db, IdentityEventType.INVITATION_ACCEPTED, user.id, None,
        detail={"invitation_id": str(invitation.id), "projects": granted},
    )
    await db.commit()
    await invalidate_membership_cache(user.id)
    logger.info("Invitation accepted: user_id=%s projects=%d", user.id, granted)
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        must_change_password=False,
    )


# ── Password reset (W17b ADM-02) ─────────────────────────────────────────────


@router.post("/password/forgot", status_code=202)
async def forgot_password(
    payload: ResetLinkRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict:
    """Always 202 with the same body. The lookup and the mail run after the response."""
    from app.services.password_reset_service import FORGOT_ACCEPTED_DETAIL

    background_tasks.add_task(
        process_forgot_request, str(payload.email), request.client.host if request.client else None,
    )
    return {"detail": FORGOT_ACCEPTED_DETAIL}


async def process_forgot_request(email: str, request_ip: str | None) -> None:
    """Background half of ``/auth/password/forgot`` (after the 202). Silent on every skip; never raises."""
    from app.db.postgres import AsyncSessionLocal
    from app.services.account_links_service import RESET_PATH
    from app.services.one_time_tokens import fragment_link
    from app.services.password_reset_service import email_password_reset, stage_forgot_token

    try:
        async with AsyncSessionLocal() as db:
            staged = await stage_forgot_token(db, email, request_ip)
            if staged is None:
                return
            await db.commit()
        raw, to_email = staged
        if await email_password_reset(to_email, fragment_link(RESET_PATH, raw), issued_by_admin=False):
            logger.info("forgot_password_processed: mail handed to the relay")
        else:
            logger.info("forgot_password_processed: mail not sent")
    except Exception as exc:  # noqa: BLE001 - a background task must not surface
        logger.warning("forgot_password_failed: %s", type(exc).__name__)


@router.post("/password/reset", status_code=204)
async def reset_password(payload: RedeemResetLinkRequest, db: AsyncSession = Depends(get_db)):
    """Redeem a reset link: set the password, clear lockout, sign out everywhere.

    MFA is untouched — the next sign-in still asks for the code.
    """
    from app.models.postgres import PasswordResetToken
    from app.services.one_time_tokens import INVALID_LINK_DETAIL, hash_token

    now = datetime.now(timezone.utc)
    token = (
        await db.execute(
            select(PasswordResetToken)
            .where(PasswordResetToken.token_hash == hash_token(payload.token))
            .with_for_update()
        )
    ).scalar_one_or_none()
    expires = token.expires_at if token is not None else None
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if token is None or token.used_at is not None or expires is None or expires <= now:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_LINK_DETAIL)
    user = (await db.execute(select(User).where(User.id == token.user_id).with_for_update())).scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_LINK_DETAIL)

    user.hashed_password = get_password_hash(payload.new_password)
    user.must_change_password = False
    user.failed_login_attempts = 0
    user.locked_until = None
    token.used_at = now
    await db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
        .values(used_at=now)
    )
    await _revoke_refresh_family(db, user.id, reason="password_reset_link")
    try:
        await revoke_all_user_tokens(user.id, db)
    except RevocationUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Token revocation store unavailable; password reset was not applied") from exc
    _record_identity_event(
        db, IdentityEventType.PASSWORD_RESET_REDEEMED, user.id, None,
        detail={"admin_issued": token.issued_by_user_id is not None},
    )
    await db.commit()
    logger.info("Password reset via link: user_id=%s admin_issued=%s", user.id, token.issued_by_user_id is not None)
    return None


@router.post("/register", response_model=UserResponse, status_code=201)
async def register(payload: UserCreate, db: AsyncSession = Depends(get_db)):
    """
    Self-service registration, when the deployment allows it.

    Off unless ``REGISTRATION_ENABLED`` (an open sign-up lets anyone who can
    reach the server make an account). A new account is a VIEWER -- what the
    sign-up form promises -- with no project membership and
    must_change_password=True. It used to be QA_ENGINEER, which can create
    API keys.
    """
    if not settings.REGISTRATION_ENABLED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=REGISTRATION_DISABLED)
    from app.services.user_account_guards import refuse_reserved_username

    refuse_reserved_username(username=payload.username, email=payload.email)  # W31 E-4

    # E-mail addresses are compared without regard to case (the password-reset
    # lookup is too, and expects one row). ``first()``: the e-mail and the
    # username may clash with two different accounts, which is still one 409.
    existing = await db.execute(
        select(User.id).where(
            (func.lower(User.email) == str(payload.email).lower()) | (User.username == payload.username)
        ).limit(1)
    )
    if existing.first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username already registered",
        )

    user = User(
        email=payload.email,
        username=payload.username,
        full_name=payload.full_name,
        hashed_password=get_password_hash(payload.password),
        role=UserRole.VIEWER,
        must_change_password=True,
    )
    db.add(user)
    await db.flush()
    _record_identity_event(db, IdentityEventType.USER_REGISTERED, user.id, None, detail={"role": UserRole.VIEWER.value})
    await db.commit()
    await db.refresh(user)
    logger.info("New user self-registered: user_id=%s (role=VIEWER, must_change_password=True)", user.id)
    return user


def _locked_response(until: datetime, *, attempts: str = "sign-in") -> HTTPException:
    """429 + Retry-After for a locked account.

    ``attempts`` names what was being tried ("sign-in", "password") so the
    message is true on the signed-in routes that share the lockout.

    Every sign-in attempt on a locked account gets this answer, whatever the
    password was. It must not depend on the password: when a wrong password
    answered 401 and the correct one 429, the lock told a guesser which guess
    was right.

    Enumeration note, stated rather than hidden: this response tells any caller
    that the account exists and is locked. The ``403 Account disabled`` branch
    already leaks the same class of fact. The alternative — a generic 401 for
    every attempt — would leave a locked-out user retrying forever with no idea
    why, which is how lockout turns into a support ticket instead of a control.
    """
    retry = max(1, int((until - datetime.now(timezone.utc)).total_seconds()))
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            f"Account temporarily locked after repeated failed {attempts} attempts. "
            f"Try again in about {max(1, retry // 60)} minute(s)."
        ),
        headers={"Retry-After": str(retry)},
    )


LOGIN_NAME_LIMIT_DETAIL = (
    "Too many sign-in attempts for this account name. Wait a minute and try again."
)


def enforce_login_name_limit(typed_name: str) -> None:
    """Per-name ceiling on ``/auth/login``: 429 once one typed name has been tried too often.

    The per-address limit (``app.main._AUTH_RATE_LIMITS``) bounds one address
    against many accounts. This bounds many addresses against one account
    name: ``LOGIN_ATTEMPTS_PER_USERNAME_PER_MINUTE`` attempts a minute, right
    or wrong password, counted before the account is looked up. So the answer
    is the same for a name that does not exist, and it does not depend on the
    account lockout (which counts wrong passwords on real accounts, in
    Postgres).

    The counter lives in the application's rate limiter, so it is shared
    across workers wherever that one is (Redis in production). The key is a
    SHA-256 of the lower-cased name, never the typed text, and it expires with
    its one-minute window. Development keeps the relaxed 200 a minute of the
    other sign-in limits. If the counter cannot be reached the sign-in goes
    ahead: the per-address limit and the lockout still apply, and a Redis
    outage must not stop everyone signing in.
    """
    per_minute = settings.LOGIN_ATTEMPTS_PER_USERNAME_PER_MINUTE
    if per_minute <= 0:
        return
    if settings.APP_ENV == "development":
        per_minute = max(per_minute, 200)
    digest = hashlib.sha256(typed_name.strip().lower().encode("utf-8")).hexdigest()
    try:
        from app.main import limiter  # noqa: PLC0415 - app.main imports this router

        allowed = limiter.limiter.hit(parse_rate_limit(f"{per_minute}/minute"), "login-name", digest)
    except Exception as exc:  # noqa: BLE001 - fail open, see the docstring
        logger.warning(
            "Per-name sign-in counter unavailable (%s); the per-address limit and the "
            "account lockout still apply",
            type(exc).__name__,
        )
        return
    if not allowed:
        logger.warning("Sign-in refused, too many attempts for one account name")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=LOGIN_NAME_LIMIT_DETAIL,
            headers={"Retry-After": "60"},
        )


@router.post(
    "/login",
    response_model=Union[TokenResponse, MfaChallengeResponse, MfaEnrollmentRequiredResponse],
)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    """Authenticate and return JWT access + refresh tokens.

    Three success shapes, all HTTP 200 (see ``models/schemas.py``):

    * :class:`TokenResponse` — fully authenticated.
    * :class:`MfaChallengeResponse` — password accepted, second factor owed.
    * :class:`MfaEnrollmentRequiredResponse` — password accepted, workspace
      policy requires MFA and this account has none yet.

    The last two carry interstitial tokens with their own ``type`` claim. They
    are **not** access tokens and are rejected by ``get_current_user``: see
    ``core/security.create_mfa_token`` for why a claim on a real access token
    would have been a complete bypass.
    """
    enforce_login_name_limit(form_data.username)

    # The typed name may match one account's e-mail and another account's
    # username (usernames written before the "@" rule, or by SCIM). The e-mail
    # match wins and exactly one row is taken, so that pair signs the e-mail's
    # owner in instead of failing with "multiple rows" (a 500).
    result = await db.execute(
        select(User)
        .where((User.username == form_data.username) | (User.email == form_data.username))
        .order_by(case((User.email == form_data.username, 0), else_=1), User.created_at, User.id)
        .limit(1)
        .with_for_update()
    )
    user = result.scalars().first()

    # Compare against a fixed dummy hash when the user doesn't exist so the
    # response time doesn't reveal whether the username/email is registered
    # (closes a user-enumeration timing oracle).
    password_ok = (
        verify_password(form_data.password, user.hashed_password)
        if user is not None
        else verify_password(form_data.password, _dummy_password_hash())
    )

    policy = await mfa_service.load_policy(db)
    lock_expires = mfa_service.locked_until(user) if user is not None else None

    # A locked account answers the same 429 for every attempt, whatever the
    # password (see _locked_response). The password was still verified above so
    # the response time does not change. Nothing is counted here: an attacker
    # hammering a locked account must not be able to keep extending the lock,
    # or the legitimate owner could never wait it out.
    if user is not None and lock_expires is not None:
        logger.warning("Sign-in refused, account locked (user_id=%s)", user.id)
        raise _locked_response(lock_expires)
    # Before the password branch: an agent's password is random and unusable, and a failure here must not
    # count towards (or reveal) anything about the account.
    _refuse_agent_sign_in(user)

    if not user or not password_ok:
        # W31 E-10: never the typed username / e-mail — the account id when there is one
        logger.warning("Failed login attempt (user_id=%s)", str(user.id) if user is not None else "unknown")
        # Only count against a real account (a locked one never reaches this
        # point).
        # Failures against usernames that do not exist are the rate limiters'
        # problem (per address, and per typed name: enforce_login_name_limit,
        # whose keys are hashes that expire with their minute). A lasting
        # per-username failure store keyed on unverified input would be a
        # memory-exhaustion and enumeration vector on its own.
        if user is not None:
            await mfa_service.register_failed_attempt(
                db, user, policy,
                reason="password",
                ip_address=request.client.host if request.client else None,
            )
            await db.commit()  # get_db rolls back on the raise below
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disabled",
        )

    # ── SSO enforcement check ────────────────────────────────────
    # When SSO is enforced (SSO_REQUIRED mode), only ADMIN users with the
    # fallback flag enabled can use password login. All other users must
    # authenticate through the SSO/SAML flow.
    if settings.SSO_ENABLED:
        from app.services.sso_service import is_sso_enforced, log_identity_event

        sso_enforced = await is_sso_enforced(db)
        if sso_enforced:
            is_admin = user.role == UserRole.ADMIN or str(user.role) == UserRole.ADMIN.value
            if is_admin and settings.SSO_ADMIN_FALLBACK_ENABLED:
                # Admin fallback allowed — log the event
                client_ip = request.client.host if request.client else None
                await log_identity_event(
                    db,
                    IdentityEventType.ADMIN_FALLBACK_LOGIN,
                    user_id=user.id,
                    detail={"method": "password", "reason": "admin_fallback"},
                    ip_address=client_ip,
                )
                logger.info("Admin fallback login for user_id=%s", user.id)
            else:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="SSO is required for this account. Please use the SSO login option.",
                )

    # ── Second factor ────────────────────────────────────────────
    requirement = await mfa_service.evaluate_login_requirement(db, user, policy)

    if requirement is mfa_service.LoginRequirement.BROKEN:
        # Enrolled, but the stored seed will not decrypt. ``read_secret``
        # cannot tell that apart from "never enrolled" — this is the case where
        # rounding it down to "MFA is off" would silently disable the control
        # for every enrolled user after a bad key rotation.
        logger.error("Login denied — unreadable TOTP seed for user_id=%s", user.id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=mfa_service.SEED_UNREADABLE_DETAIL,
        )

    if requirement is mfa_service.LoginRequirement.CHALLENGE:
        challenge, _jti, ttl = await issue_mfa_jwt(
            db, str(user.id), MFA_CHALLENGE_TOKEN_TYPE
        )
        # No commit needed for the challenge itself (nothing was staged), but
        # the SSO admin-fallback event above may be pending.
        await db.commit()
        logger.info("MFA challenge issued: user_id=%s", user.id)
        return MfaChallengeResponse(challenge_token=challenge, expires_in=ttl)

    if requirement is mfa_service.LoginRequirement.ENROLL:
        enroll_token, _jti, ttl = await issue_mfa_jwt(
            db, str(user.id), MFA_ENROLLMENT_TOKEN_TYPE
        )
        await db.commit()
        logger.info("MFA enrollment required at login: user_id=%s", user.id)
        return MfaEnrollmentRequiredResponse(
            enrollment_token=enroll_token,
            expires_in=ttl,
            required_for_role=policy.required_for_role,
        )

    access_token = await issue_access_jwt(db, str(user.id))
    refresh_token = await issue_refresh_token(
        db, user.id, authentication_assurance=AuthenticationAssurance.PASSWORD
    )
    await mfa_service.register_successful_login(db, user)
    _record_identity_event(db, IdentityEventType.LOGIN_SUCCESS, user.id, request, detail={"method": "password"})
    await db.commit()
    logger.info("User logged in: user_id=%s (must_change_password=%s)", user.id, user.must_change_password)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        must_change_password=user.must_change_password,
    )


# Mapping from URL-friendly role slug to UserRole enum
_DEV_ROLE_MAP: dict[str, UserRole] = {
    "admin":       UserRole.ADMIN,
    "qa_lead":     UserRole.QA_LEAD,
    "qa_engineer": UserRole.QA_ENGINEER,
    "tester":      UserRole.TESTER,
    "viewer":      UserRole.VIEWER,
    # Enterprise roles E00-S06: the four job roles. AGENT is not a slug -- agents
    # are registered (E01), never signed in as a person.
    "release_manager": UserRole.RELEASE_MANAGER,
    "project_manager": UserRole.PROJECT_MANAGER,
    "product_manager": UserRole.PRODUCT_MANAGER,
    "developer":       UserRole.DEVELOPER,
}

# Defaults used when creating a temporary user if the seed has not run yet
_DEV_ROLE_DEFAULTS: dict[UserRole, dict] = {
    UserRole.ADMIN:       {"email": "admin@testlookup.dev",    "username": "admin",       "full_name": "Dev Admin"},
    UserRole.QA_LEAD:     {"email": "lead@testlookup.dev",     "username": "qa_lead",     "full_name": "Dev QA Lead"},
    UserRole.QA_ENGINEER: {"email": "engineer@testlookup.dev", "username": "qa_engineer", "full_name": "Dev QA Engineer"},
    UserRole.TESTER:      {"email": "tester@testlookup.dev",   "username": "tester",      "full_name": "Dev Tester"},
    UserRole.VIEWER:      {"email": "viewer@testlookup.dev",   "username": "viewer",      "full_name": "Dev Viewer"},
    UserRole.RELEASE_MANAGER: {
        "email": "release.manager@testlookup.dev", "username": "release_manager", "full_name": "Dev Release Manager",
    },
    UserRole.PROJECT_MANAGER: {
        "email": "project.manager@testlookup.dev", "username": "project_manager", "full_name": "Dev Project Manager",
    },
    UserRole.PRODUCT_MANAGER: {
        "email": "product.manager@testlookup.dev", "username": "product_manager", "full_name": "Dev Product Manager",
    },
    UserRole.DEVELOPER: {
        "email": "developer@testlookup.dev", "username": "developer", "full_name": "Dev Developer",
    },
}


def _refuse_agent_sign_in(user: User | None) -> None:
    """E01-S03: an AI agent never signs in (no password, dev, demo, refresh or SSO session); it uses the
    project-bound, scoped, expiring keys of ``POST /api/v1/agent-principals/{id}/keys``. One generic 401."""
    if user is not None and is_agent(user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _get_or_create_dev_user(
    db: AsyncSession,
    target_role: UserRole,
    role_slug: str,
    username: str | None = None,
) -> User:
    if username:
        requested_username = username.strip()
        result = await db.execute(
            select(User)
            .where(User.username == requested_username)
            .where(User.is_active == True)  # noqa: E712
            .limit(1)
        )
        requested_user = result.scalar_one_or_none()
        if requested_user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Active user '{requested_username}' was not found",
            )
        # Even though dev-login is environment-gated, the username path must not
        # be an impersonation vector for real seeded/admin accounts in a dev DB.
        # Restrict it to synthetic dev accounts (the @testlookup.dev fixtures).
        if not (requested_user.email or "").lower().endswith("@testlookup.dev"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="dev-login username is restricted to synthetic @testlookup.dev accounts",
            )
        return requested_user

    result = await db.execute(
        select(User)
        .where(User.role == target_role)
        .where(User.is_active == True)  # noqa: E712
        .limit(1)
    )
    user = result.scalar_one_or_none()

    if user is not None:
        return user

    # Seed hasn't run yet — create a temporary account so the UI is accessible
    import secrets as _secrets
    defaults = _DEV_ROLE_DEFAULTS[target_role]
    user = User(
        id=_uuid.uuid4(),
        email=defaults["email"],
        username=defaults["username"],
        full_name=defaults["full_name"],
        hashed_password=get_password_hash(_secrets.token_urlsafe(32)),
        role=target_role,
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    logger.info("dev-login: created temporary %s user (seed not yet run)", role_slug)
    return user


@router.post("/dev-login", response_model=TokenResponse)
async def dev_login(
    role: str = "admin",
    username: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Development-only: issue a JWT for a seeded user without credentials.

    Enabled only when APP_ENV=development AND DEV_AUTO_LOGIN_ENABLED=true.
    Returns 404 in all other environments so it is invisible in staging/prod.

    Query param:
      role — one of: admin, qa_lead, qa_engineer, tester, viewer (default: admin)
      username — optional active username to authenticate as directly

    If the requested user does not exist yet (seed not run), a temporary account
    is created on the fly so developers can always access the UI after `make dev`.
    """
    if not settings.is_development or not settings.DEV_AUTO_LOGIN_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    target_role = _DEV_ROLE_MAP.get(role.lower())
    if target_role is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown role '{role}'. Valid values: {', '.join(_DEV_ROLE_MAP)}",
        )

    user = await _get_or_create_dev_user(
        db=db,
        target_role=target_role,
        role_slug=role,
        username=username,
    )
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    await db.refresh(user)
    _refuse_agent_sign_in(user)

    # dev-login skips the password, so it would also skip the second factor.
    # It is already unreachable outside APP_ENV=development, but "the dev
    # backdoor is an MFA bypass" is not a sentence worth leaving true — refuse
    # outright for an account that has deliberately enrolled a factor.
    if user.mfa_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "dev-login cannot be used for an account with MFA enabled. "
                "Sign in with the password + authenticator flow."
            ),
        )

    access_token = await issue_access_jwt(db, str(user.id))
    refresh_token = await issue_refresh_token(
        db, user.id, authentication_assurance=AuthenticationAssurance.PASSWORD
    )
    await db.commit()
    logger.info("dev-login: issued token for user_id=%s (%s)", user.id, role)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


#: Why demo sign-in refused a configured account. Each guard keeps a
#: misconfigured ``DEMO_USERNAME`` from turning the public demo into a
#: password-free door to something that matters.
DEMO_ACCOUNT_REFUSED = {
    "code": "demo_account_refused",
    "message": "The demo account is misconfigured. Demo sign-in is unavailable.",
}
DEMO_UNAVAILABLE = {
    "code": "demo_unavailable",
    "message": "The demo is being refreshed. Try again in a few minutes.",
}


@router.post("/demo-login", response_model=TokenResponse)
async def demo_login(db: AsyncSession = Depends(get_db)):
    """Public read-only demo: sign the visitor in as ``DEMO_USERNAME``, no password.

    Returns 404 unless ``DEMO_MODE`` is on and ``DEMO_USERNAME`` is set, so the
    route does not exist on a normal deployment. Refuses (403) an admin, a
    service account or an account with MFA: the demo account must be an
    ordinary user, because everyone on the internet signs in as it. Answers
    503 while the account is missing, which is the nightly reset window.
    Rate-limited per IP (``_AUTH_RATE_LIMITS``); the demo-mode middleware keeps
    the session read-only.
    """
    username = settings.DEMO_USERNAME.strip()
    if not settings.DEMO_MODE or not username:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    result = await db.execute(
        select(User)
        .where(User.username == username)
        .where(User.is_active == True)  # noqa: E712
        .limit(1)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=DEMO_UNAVAILABLE)

    # Serialize with password changes and revocation, like every other session
    # issuer (tests/regression/test_auth_session_serialization.py).
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    await db.refresh(user)
    _refuse_agent_sign_in(user)

    role = getattr(user.role, "value", user.role)
    if role == UserRole.ADMIN.value or user.is_service_account or user.mfa_enabled:
        logger.warning("demo-login: refused configured account user_id=%s (role=%s)", user.id, role)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DEMO_ACCOUNT_REFUSED)

    access_token = await issue_access_jwt(db, str(user.id))
    refresh_token = await issue_refresh_token(
        db, user.id, authentication_assurance=AuthenticationAssurance.PASSWORD
    )
    await db.commit()

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/first-time-reset", status_code=204)
async def first_time_reset(
    payload: FirstTimeResetRequest,
    current_user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """
    Forced password reset for self-registered users on first login.

    - Requires an interactive session (a JWT). An API key is refused with 403.
    - Only permitted when must_change_password=True on the account.
    - Does NOT require the current/registration password.
    - Clears the must_change_password flag after a successful change.
    """
    await db.execute(select(User.id).where(User.id == current_user.id).with_for_update())
    await db.refresh(current_user)
    if not current_user.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password reset not required for this account. Use change-password instead.",
        )
    if payload.new_password != payload.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Passwords do not match",
        )
    current_user.hashed_password = get_password_hash(payload.new_password)
    current_user.must_change_password = False
    # Revoke every access token and refresh token issued before this
    # password change so the bootstrap token used to call this endpoint
    # cannot be replayed after the password is set.
    await _revoke_refresh_family(db, current_user.id, reason="password_reset")
    try:
        await revoke_all_user_tokens(current_user.id, db)
    except RevocationUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Token revocation store unavailable; password reset was not applied") from exc
    _record_identity_event(db, IdentityEventType.PASSWORD_CHANGED, current_user.id, None, detail={"first_time": True})
    await db.commit()
    logger.info("First-time password reset completed: user_id=%s", current_user.id)
    return None


@router.post("/refresh", response_model=TokenResponse)
async def refresh_tokens(
    payload: RefreshRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Exchange a valid refresh token for a new access + refresh token pair (rotation).
    The old refresh token is not reusable after this call.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired refresh token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        # decode_token(expected_type="refresh") already rejects a non-refresh
        # token (e.g. an access token presented here) and verifies its signature
        # before these identity and assurance claims are trusted.
        data = decode_token(payload.refresh_token, expected_type="refresh")
        user_id: str = data.get("sub", "")
        jti: str = data.get("jti", "")
        if not user_id or not jti:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    try:
        # Tokens issued before assurance was recorded are password-equivalent:
        # they cannot claim an IdP or second factor that was never persisted.
        authentication_assurance = AuthenticationAssurance(
            data.get("auth_assurance", AuthenticationAssurance.PASSWORD.value)
        )
    except (TypeError, ValueError):
        raise credentials_exception

    try:
        uid = _uuid.UUID(user_id)
    except ValueError:
        raise credentials_exception

    # A session that has been refreshed past SESSION_ABSOLUTE_LIFETIME_HOURS
    # (off unless set) ends here: the person signs in again, which for an SSO
    # account means the identity provider is asked again.
    started_at = session_started_at(data)
    if session_is_past_its_lifetime(started_at):
        logger.info("Refresh rejected — session lifetime reached: user_id=%s", uid)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has reached its maximum length. Sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    result = await db.execute(select(User).where(User.id == uid).with_for_update())
    user = result.scalar_one_or_none()

    if user is None or not user.is_active or is_agent(user):
        raise credentials_exception

    # Re-evaluate SSO on every refresh just as password login does.  A token
    # issued before SSO became mandatory must not rotate into a fresh session;
    # only IdP-established sessions and the explicit admin fallback remain
    # renewable.  Legacy tokens have already been classified as PASSWORD
    # assurance above, so they fail this check as well.
    if (
        settings.SSO_ENABLED
        and authentication_assurance is not AuthenticationAssurance.SSO
    ):
        from app.services.sso_service import is_sso_enforced

        if await is_sso_enforced(db):
            is_admin = user.role == UserRole.ADMIN or str(user.role) == UserRole.ADMIN.value
            if not (is_admin and settings.SSO_ADMIN_FALLBACK_ENABLED):
                logger.info(
                    "Refresh rejected — SSO reauthentication required: user_id=%s",
                    user.id,
                )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="SSO is required for this account. Sign in again with SSO.",
                    headers={"WWW-Authenticate": "Bearer"},
                )

    # Re-evaluate MFA on every refresh. A password-only session that now needs a
    # second factor must return to sign-in to enroll or verify its authenticator.
    policy = await mfa_service.load_policy(db)
    requirement = await mfa_service.evaluate_login_requirement(
        db,
        user,
        policy,
        authentication_assurance=authentication_assurance,
    )
    if requirement is mfa_service.LoginRequirement.BROKEN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=mfa_service.SEED_UNREADABLE_DETAIL,
            headers={"X-Refresh-Retry-Safe": "1"},
        )
    if requirement in (
        mfa_service.LoginRequirement.CHALLENGE,
        mfa_service.LoginRequirement.ENROLL,
    ):
        logger.info("Refresh rejected — stronger assurance required: user_id=%s", user.id)
        detail = (
            "Multi-factor authentication is now required for your role. "
            "Sign in again to enroll an authenticator."
            if requirement is mfa_service.LoginRequirement.ENROLL
            else "Multi-factor authentication is required. Sign in again to verify your authenticator."
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        new_refresh = await rotate_refresh_token(
            db,
            uid,
            jti,
            authentication_assurance=authentication_assurance,
            session_started_at=started_at,
        )
    except RefreshTokenError as exc:
        await db.commit()  # persist any family revocation from replay detection
        logger.warning("Refresh token rejected for user_id=%s: %s", user.id, exc)
        if isinstance(exc, RefreshTokenReplayError):
            # A rotated refresh token came back: someone else holds a copy.
            # Revoking the refresh family (committed above) stops new access
            # tokens; this ends the ones already issued, on every device.
            # After the commit on purpose: if the cutoff cannot be written,
            # the family revocation must still stand.
            try:
                await revoke_all_user_tokens(user.id, db)
                await db.commit()
            except RevocationUnavailable:
                await db.rollback()
                logger.error(
                    "Refresh token replay: access tokens could not be revoked "
                    "(revocation store unavailable) user_id=%s", user.id,
                )
        raise credentials_exception

    new_access = await issue_access_jwt(db, str(user.id))
    await db.commit()

    return TokenResponse(
        access_token=new_access,
        refresh_token=new_refresh,
        token_type="bearer",
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(get_current_active_user)):
    """Return the authenticated user's profile."""
    return current_user


@router.get("/me/dismissals", response_model=UIDismissalListResponse)
async def list_my_dismissals(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """UI prompts this user has dismissed. Read-only; no project scope — a
    dismissal is a property of the person, not of a project."""
    keys = await ui_dismissal_service.list_dismissal_keys(db, current_user.id)
    return UIDismissalListResponse(dismissed=keys)


@router.post(
    "/me/dismissals",
    response_model=UIDismissalListResponse,
    status_code=status.HTTP_201_CREATED,
)
async def dismiss_prompt(
    payload: UIDismissalCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Dismiss a UI prompt for this user. Idempotent — dismissing twice is a
    no-op and still returns 201 with the full list."""
    await ui_dismissal_service.record_dismissal(
        db, current_user.id, payload.dismissal_key
    )
    await db.commit()
    keys = await ui_dismissal_service.list_dismissal_keys(db, current_user.id)
    return UIDismissalListResponse(dismissed=keys)


@router.patch("/me", response_model=UserResponse)
async def update_me(
    payload: SelfUpdateProfileRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Self-service profile update — any authenticated user can update their own
    full_name and avatar_color.  Email and username are read-only here."""
    if payload.full_name is not None:
        current_user.full_name = payload.full_name.strip() or None
    if payload.avatar_color is not None:
        current_user.avatar_color = payload.avatar_color
    await db.commit()
    await db.refresh(current_user)
    logger.info("Profile updated for user: %s", str(current_user.id))
    return current_user


class SessionRead(BaseModel):
    """One signed-in device or browser of the caller."""

    id: _uuid.UUID
    started_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    client_address: Optional[str] = None
    user_agent: Optional[str] = None


@router.get("/sessions", response_model=list[SessionRead])
async def list_my_sessions(
    limit: int = Query(50, ge=1, le=200, description="The most recently used sessions to return."),
    current_user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """The caller's live sessions, most recently used first. Interactive sessions only."""
    from app.services.refresh_token_service import list_sessions

    return (await list_sessions(db, current_user.id))[:limit]


# Any signed-in person may end their own sessions: VIEWER is the lowest role,
# stated so that the route is not one more write with no role at all.
@router.delete(
    "/sessions/{sign_in_id}", status_code=204, dependencies=[Depends(require_role(UserRole.VIEWER))]
)
async def end_my_session(
    sign_in_id: _uuid.UUID,
    current_user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """End one of the caller's sessions: that device cannot refresh again and signs in anew.

    Its current access token runs out its remaining minutes; use
    ``POST /auth/logout?all=true`` to end everything at once. 404 for an id
    that is not one of the caller's live sessions.
    """
    from app.services.refresh_token_service import revoke_session

    ended = await revoke_session(db, current_user.id, sign_in_id)
    if not ended:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    _record_identity_event(
        db, IdentityEventType.LOGOUT, current_user.id, None, detail={"session": str(sign_in_id), "scope": "one"}
    )
    await db.commit()
    return None


@router.post("/logout", status_code=204)
async def logout(
    everywhere: bool = Query(
        False,
        alias="all",
        description=(
            "Sign out everywhere: also end every other access token of this user, "
            "on every device. Without it only the access token that made the call ends."
        ),
    ),
    current_user: User = Depends(require_interactive_session),
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
):
    """
    Server-side logout — revokes the caller's access-token jti until its
    natural expiry and revokes all live refresh tokens for the user so the
    session cannot be re-minted via /auth/refresh. Interactive sessions only:
    an API key gets 403.

    ``?all=true`` is "sign out everywhere": it also writes the per-user cutoff,
    so every access token already issued to the user stops working at once.
    Plain logout leaves the user's other access tokens to expire on their own
    (they cannot be refreshed).
    """
    if everywhere:
        # Same order as a password change: take the user row lock so a sign-in
        # racing this call either finishes before the cutoff or waits for it.
        await db.execute(select(User.id).where(User.id == current_user.id).with_for_update())
        await _revoke_refresh_family(db, current_user.id, reason="logout_all")
        try:
            await revoke_all_user_tokens(current_user.id, db)
        except RevocationUnavailable as exc:
            await db.rollback()
            raise HTTPException(
                status_code=503,
                detail="Token revocation store unavailable; you were not signed out. Try again.",
            ) from exc
        _record_identity_event(db, IdentityEventType.LOGOUT_ALL, current_user.id, None)
        await db.commit()
        logger.info("User logged out everywhere: user_id=%s", current_user.id)
        return None

    try:
        payload = decode_token(token)
        jti = payload.get("jti")
        exp = payload.get("exp")
        if jti and exp:
            remaining = int(exp) - int(datetime.now(timezone.utc).timestamp())
            await revoke_jti(str(jti), remaining)
    except JWTError:
        # Token was accepted by get_current_user but can't be decoded now?
        # Skip the jti denylist entry — the refresh-token revocation below
        # still limits the blast radius.
        pass
    except RevocationUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Token revocation store unavailable; logout was not applied") from exc

    await _revoke_refresh_family(db, current_user.id, reason="logout")
    _record_identity_event(db, IdentityEventType.LOGOUT, current_user.id, None)
    await db.commit()

    logger.info("User logged out: user_id=%s", current_user.id)
    return None


@router.get("/users", response_model=list[UserResponse])
async def list_users(
    limit: int = Query(100, ge=1, le=500, description="Max users to return"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Return active users for assignee dropdowns (bounded).

    Only the people the caller works with: users in projects the credential
    can access, and themselves. An unrestricted admin sees everyone; a
    project-bound API key sees only members of its bound project.
    """
    # It returned every active user to anyone signed in, emails included,
    # members of other tenants' projects too (the UX redesign's browser E2E
    # pass, 2026-10-08).
    stmt = select(User).where(User.is_active == True)  # noqa: E712
    accessible_projects = await get_accessible_project_ids(db, current_user)
    if accessible_projects is not None:
        from app.models.postgres import ProjectMember  # noqa: PLC0415

        co_members = select(ProjectMember.user_id).where(
            ProjectMember.project_id.in_(accessible_projects)
        )
        # The owner of a project key can be an instance admin without being a
        # member. Do not widen that credential's directory with the owner row.
        if _api_key_bound_project(current_user) is not None:
            stmt = stmt.where(User.id.in_(co_members))
        else:
            stmt = stmt.where(or_(User.id == current_user.id, User.id.in_(co_members)))
    result = await db.execute(stmt.order_by(User.full_name).limit(limit))
    return result.scalars().all()


@router.post("/change-password", status_code=204)
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    current_user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """Change the current user's password. Interactive sessions only: an API key gets 403.

    A wrong current password counts toward the same account lockout as a failed
    sign-in, and a locked account answers 429 whatever was typed. Without that,
    a stolen access token could be used to guess the password with no limit.
    """
    await db.execute(select(User.id).where(User.id == current_user.id).with_for_update())
    await db.refresh(current_user)
    lock_expires = mfa_service.locked_until(current_user)
    if lock_expires is not None:
        raise _locked_response(lock_expires, attempts="password")
    if not verify_password(payload.current_password, current_user.hashed_password):
        logger.warning("Wrong current password on change-password (user_id=%s)", current_user.id)
        policy = await mfa_service.load_policy(db)
        locked = await mfa_service.register_failed_attempt(
            db, current_user, policy,
            reason="change_password",
            ip_address=request.client.host if request.client else None,
        )
        await db.commit()  # get_db rolls back on the raise below
        if locked is not None:
            raise _locked_response(locked, attempts="password")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )
    current_user.failed_login_attempts = 0
    current_user.hashed_password = get_password_hash(payload.new_password)
    # A password change is an explicit "revoke every existing session"
    # signal — wipe refresh tokens in Postgres and set the access-token
    # cutoff in Redis so every previously-issued JWT is rejected.
    await _revoke_refresh_family(db, current_user.id, reason="password_change")
    try:
        await revoke_all_user_tokens(current_user.id, db)
    except RevocationUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Token revocation store unavailable; password change was not applied") from exc
    _record_identity_event(db, IdentityEventType.PASSWORD_CHANGED, current_user.id, request, detail={"first_time": False})
    await db.commit()
    logger.info("Password changed: user_id=%s", current_user.id)
    return None
