"""User management endpoints — list, invite, role updates, project members."""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_principals import PRINCIPAL_AGENT, is_agent
from app.core.deps import get_current_active_user, require_project_access, require_role
from app.core.security import get_password_hash
from app.db.postgres import get_db
from app.core.permissions import (
    ADMIN_ONLY_GRANTS,
    assigned_roles,
    can_grant,
    clean_additional_roles,
    effective_grants,
    job_roles_in,
    missing_for_grant,
    normalize_role,
    user_roles,
)
from app.models.postgres import (
    IdentityEvent,
    IdentityEventType,
    Project,
    ProjectMember,
    SettingsAuditLog,
    User,
    UserInvitation,
    UserRole,
)
from app.models.schemas import (
    AddProjectMemberRequest,
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    InvitationMembershipView,
    InvitationSummary,
    InviteUserRequest,
    InviteUserResponse,
    PasswordResetLinkResponse,
    ProjectMemberResponse,
    UpdateProjectMemberRoleRequest,
    UpdateUserProfileRequest,
    UpdateUserRoleRequest,
    UpdateUserStatusRequest,
    UserListResponse,
)
from app.services import agent_principal_service, user_lockout
from app.services.access_audit_service import log_access_change
from app.services.account_links_service import (
    INVITATION_LIFETIME,
    INVITE_PATH,
    RESET_PATH,
    invitation_status,
    send_link_email,
)
from app.services.activity.service import ActorRef, record as record_activity
from app.services.notification.email_templates import render_invitation_email
from app.services.one_time_tokens import fragment_link, new_token
from app.services.password_reset_service import create_password_reset_token, email_password_reset
from app.services.sql_utils import escape_like
# W31 (contract §0.21): the last-admin rule MOVED to user_account_guards (the erasure reuses it); the old
# private name stays importable for this router and its tests.
from app.services.user_account_guards import assert_not_last_admin as _assert_not_last_admin
from app.services.user_account_guards import refuse_erased, refuse_reserved_username

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/users", tags=["User Management"])
projects_router = APIRouter(prefix="/api/v1/projects", tags=["User Management"])


def _normalize_user_role(value: UserRole | str) -> UserRole:
    """Convert a stored role string to a UserRole enum (``permissions.normalize_role``)."""
    return normalize_role(value)


def _refuse_agent_role(role: UserRole | str | None) -> None:
    """AGENT is assigned only through agent registration (enterprise roles E01), never to a person here."""
    if role is None:
        return
    try:
        is_agent = normalize_role(role) == UserRole.AGENT
    except ValueError:
        return  # the request schema refuses an unknown role first
    if is_agent:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The AGENT role is given to AI agents through agent registration, not to people",
        )


def _clean_extras(values, primary: UserRole | str | None) -> list[str]:
    """Extra job roles as stored (``permissions.clean_additional_roles``); 400 for anything else."""
    try:
        return clean_additional_roles(values, primary=primary)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _refuse_extras_for_agent(primary: UserRole | str, extras: list[str]) -> None:
    if extras and normalize_role(primary) == UserRole.AGENT:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An agent holds no extra roles")


def _stored_extras(value) -> list[str]:
    return [role.value for role in job_roles_in(value)]


AGENT_ACCOUNT_DETAIL = "This is an AI agent: manage it under Settings > AI agents"


def _refuse_agent_account(user: User) -> None:
    """E01: an agent's identity, grants and keys change only through ``/api/v1/agent-principals``."""
    if is_agent(user):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=AGENT_ACCOUNT_DETAIL)


async def _deactivate_sponsored_agents(db: AsyncSession, sponsor: User, actor: User) -> list:
    """E01-S02 AC4: a deactivated sponsor takes their agents and every agent key with them (same transaction)."""
    return await agent_principal_service.deactivate_agents_of_sponsor(
        db, sponsor, actor=actor, reason="sponsor deactivated"
    )


async def _granter_project_roles(
    db: AsyncSession, current_user: User, project_id: uuid.UUID
) -> Optional[tuple[UserRole, ...]]:
    """The caller's roles in ``project_id`` (None when not a member): what caps what they may hand out there.

    Asked only after ``_enforce_grant_ceiling`` has said the caller is not an ADMIN (an ADMIN grants anything).
    """
    row = (await db.execute(
        select(ProjectMember.role, ProjectMember.additional_roles).where(
            ProjectMember.user_id == current_user.id, ProjectMember.project_id == project_id,
        )
    )).one_or_none()
    if row is None:
        return None
    try:
        return assigned_roles(row[0], row[1])
    except ValueError:
        return (UserRole.VIEWER,)


_MAX_NAMED_PERMISSIONS = 5


def _enforce_grant_ceiling(
    current_user: User,
    granted_role: UserRole,
    target_user_id: uuid.UUID,
    *,
    additional_roles: tuple[str, ...] | list[str] = (),
    granter_project_roles: Optional[tuple[UserRole, ...]] = None,
) -> bool:
    """Reject project-role grants that exceed the caller's authority. ``True`` when the caller is an ADMIN.

    A global ADMIN may grant any project role. Anyone else (QA_LEAD managing
    members) may grant only a role -- primary or extra -- whose permissions they
    hold themselves (``permissions.can_grant``: for two ladder roles, "not above
    your own rank", as before), and may not change their own membership role at
    all -- both close the project-scoped privilege-escalation path where a
    QA_LEAD mints a project-ADMIN (incl. self). AGENT is granted only through
    agent registration.

    ``granter_project_roles`` (the caller's membership in the project) caps the
    check the way it caps their writes: what they may do there is their
    instance permissions INTERSECTED with their project permissions (D-2).
    The refusal names the permissions the caller lacks. Returns ``True`` for an
    ADMIN (nothing more to check: callers then skip the project lookup) and
    ``False`` for anyone it let through on their permissions.
    """
    _refuse_agent_role(granted_role)
    if _normalize_user_role(current_user.role) == UserRole.ADMIN:
        return True
    if target_user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You cannot change your own project role",
        )
    missing: dict[str, list[str]] = {}
    admin_only: list[str] = []
    try:
        granter_roles = user_roles(current_user)
        grants = (
            effective_grants(granter_roles, granter_project_roles, is_write=True)
            if granter_project_roles is not None else None
        )
        for role in (granted_role, *additional_roles):
            if can_grant(granter_roles, role, grants=grants):
                continue
            if normalize_role(role) in ADMIN_ONLY_GRANTS:
                admin_only.append(normalize_role(role).value)  # D-17: whatever the granter holds
            else:
                missing[normalize_role(role).value] = missing_for_grant(granter_roles, role, grants=grants)
    except ValueError:
        missing = {"": []}
    if admin_only and not missing:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Only an administrator can give the {', '.join(admin_only)} role",
        )
    if missing:
        named = []
        for role, perms in missing.items():
            if not role or not perms:
                continue
            shown = ", ".join(perms[:_MAX_NAMED_PERMISSIONS])
            more = len(perms) - _MAX_NAMED_PERMISSIONS
            named.append(f"{role} needs {shown}" + (f" and {more} more" if more > 0 else ""))
        named.extend(f"{role} is given only by an administrator" for role in admin_only)
        detail = "You cannot grant a project role higher than your own"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail + (f" ({'; '.join(named)})" if named else ""),
        )
    return False


async def _enforce_member_grant(
    db: AsyncSession,
    current_user: User,
    project_id: uuid.UUID,
    granted_role: UserRole,
    target_user_id: uuid.UUID,
    *,
    additional_roles: tuple[str, ...] | list[str] = (),
) -> Optional[tuple[UserRole, ...]]:
    """The grant ceiling for a membership: first on the caller's instance roles, then capped by their roles in
    ``project_id``. Returns those project roles (``None`` for an ADMIN or a non-member) for a later check."""
    if _enforce_grant_ceiling(current_user, granted_role, target_user_id, additional_roles=additional_roles):
        return None
    project_roles = await _granter_project_roles(db, current_user, project_id)
    if project_roles is not None:
        _enforce_grant_ceiling(
            current_user, granted_role, target_user_id,
            additional_roles=additional_roles, granter_project_roles=project_roles,
        )
    return project_roles


def _build_project_member_response(member: ProjectMember, user: User) -> ProjectMemberResponse:
    return ProjectMemberResponse(
        id=member.id,
        user_id=member.user_id,
        project_id=member.project_id,
        role=_normalize_user_role(member.role),
        additional_roles=list(job_roles_in(getattr(member, "additional_roles", None))),
        created_at=member.created_at,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        # REL-02: the release Owner picker offers people, not the synthetic
        # per-project QA lead or a CI service account, and not a deactivated
        # user. Without the flags the client could not tell them apart.
        is_service_account=bool(getattr(user, "is_service_account", False)),
        is_synthetic=bool(getattr(user, "is_synthetic", False)),
        is_active=getattr(user, "is_active", True) is not False,
        source=getattr(member, "source", None) if isinstance(getattr(member, "source", None), str) else None,
    )


# ── User CRUD ────────────────────────────────────────────────

@router.get("", response_model=list[UserListResponse])
async def list_users(
    response: Response,
    is_active: Optional[bool] = Query(None),
    role: Optional[UserRole] = Query(None),
    q: Optional[str] = Query(
        None, max_length=100,
        description="Case-insensitive substring of the username, email or full name (ADM-03).",
    ),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=200, description="Items per page"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.QA_LEAD)),
):
    """List all users (paginated). Requires QA_LEAD or higher.

    The body stays a bare list (other callers read it); the number of users
    matching the filters, across every page, is the ``X-Total-Count`` header.
    """
    # AI agents are managed under Settings > AI agents (enterprise roles E01), not in the user directory.
    filters = [User.principal_type != PRINCIPAL_AGENT]
    if is_active is not None:
        filters.append(User.is_active == is_active)
    if role is not None:
        filters.append(User.role == role)
    needle = (q or "").strip()
    if needle:
        pattern = f"%{escape_like(needle)}%"
        filters.append(or_(
            User.username.ilike(pattern, escape="\\"),
            User.email.ilike(pattern, escape="\\"),
            User.full_name.ilike(pattern, escape="\\"),
        ))
    total = (await db.execute(select(func.count()).select_from(User).where(*filters))).scalar_one()
    response.headers["X-Total-Count"] = str(int(total or 0))
    stmt = (
        select(User).where(*filters).order_by(User.full_name, User.id)
        .offset((page - 1) * page_size).limit(page_size)
    )
    result = await db.execute(stmt)
    return result.scalars().all()


@router.get("/invitations", response_model=list[InvitationSummary])
async def list_invitations(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    include_closed: bool = Query(False, description="Also list used and revoked invitations"),
):
    """W17b ADM-01: pending (and expired) invitations, newest first. Never a token. ADMIN.

    Declared before ``/{user_id}`` so ``invitations`` is not parsed as a user id.
    """
    stmt = select(UserInvitation).order_by(UserInvitation.created_at.desc(), UserInvitation.id).limit(500)
    if not include_closed:
        stmt = stmt.where(UserInvitation.is_used == False, UserInvitation.revoked_at.is_(None))  # noqa: E712
    invitations = list((await db.execute(stmt)).scalars().all())
    return await _invitation_summaries(db, invitations)


@router.get("/{user_id}", response_model=UserListResponse)
async def get_user(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.QA_LEAD)),
):
    """Get a specific user by ID."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


@router.patch("/{user_id}/role", response_model=UserListResponse)
async def update_user_role(
    user_id: uuid.UUID,
    payload: UpdateUserRoleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Update a user's global role. Requires ADMIN."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    refuse_erased(user)  # W31: an erased account is never changed or restored (409, string detail)
    _refuse_agent_account(user)
    if user.id == current_user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot change your own role")
    _refuse_agent_role(payload.role)
    # Last-admin guard: refuse to strip ADMIN from the only other active admin.
    if _normalize_user_role(payload.role) != UserRole.ADMIN:
        await _assert_not_last_admin(db, user)
    old_role = str(user.role)
    user.role = payload.role
    kept = _stored_extras(getattr(user, "additional_roles", None))
    if kept:
        user.additional_roles = clean_additional_roles(kept, primary=payload.role) or None
    await log_access_change(db, "role_changed", current_user, target_user_id=user_id,
                            before_value={"role": old_role}, after_value={"role": str(payload.role)})
    await db.commit()
    await db.refresh(user)
    return user


@router.patch("/{user_id}/status", response_model=UserListResponse)
async def update_user_status(
    user_id: uuid.UUID,
    payload: UpdateUserStatusRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Activate or deactivate a user account. Requires ADMIN."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    refuse_erased(user)  # W31: an erased account cannot be re-activated
    _refuse_agent_account(user)
    if user.id == current_user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot deactivate your own account")
    # Last-admin guard: refuse to deactivate the only other active admin.
    if payload.is_active is False:
        await _assert_not_last_admin(db, user)
    old_active = user.is_active
    user.is_active = payload.is_active
    await log_access_change(db, "status_changed", current_user, target_user_id=user_id,
                            before_value={"is_active": old_active}, after_value={"is_active": payload.is_active})
    revoked_agent_keys = await _deactivate_sponsored_agents(db, user, current_user) if payload.is_active is False else []
    # Deactivation revokes, it does not pause: sessions, issued access tokens
    # and API keys go in this transaction, so re-activation resurrects none.
    revoked_credentials = (
        await user_lockout.stage_credential_revocation(db, user.id) if payload.is_active is False else None
    )
    await db.commit()
    await agent_principal_service.forget_revoked_keys(revoked_agent_keys)
    # Cached streaming credentials and open live sessions (best effort, never raises).
    await user_lockout.finish_credential_revocation(revoked_credentials)
    await db.refresh(user)
    return user


class RevokeSessionsRequest(BaseModel):
    """Whether the person's API keys go as well as their sessions."""

    include_api_keys: bool = False


class RevokeSessionsResponse(BaseModel):
    sessions_ended: int
    api_keys_revoked: int


# activity: none - instance-level account action, no project; audited in access_audit_log
@router.post("/{user_id}/revoke-sessions", response_model=RevokeSessionsResponse)
async def revoke_user_sessions(
    user_id: uuid.UUID,
    payload: Optional[RevokeSessionsRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Sign a person out on every device without deactivating them. Requires ADMIN.

    Every access token issued so far stops working and every refresh token is
    deleted. With ``include_api_keys`` their active API keys are switched off
    too (they mint new ones). The account stays active. 503 when the token
    cutoff cannot be written: nothing is revoked then.
    """
    from app.core.token_revocation import RevocationUnavailable

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    with_keys = bool(payload and payload.include_api_keys)
    try:
        revoked = await (
            user_lockout.stage_credential_revocation(db, user.id) if with_keys
            else user_lockout.stage_session_revocation(db, user.id)
        )
    except RevocationUnavailable as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Token revocation store unavailable; no session was ended",
        ) from exc
    await log_access_change(
        db, "sessions_revoked", current_user, target_user_id=user_id,
        after_value={"sessions_ended": revoked.sessions, "api_keys_revoked": len(revoked.key_hashes)},
    )
    await db.commit()
    await user_lockout.finish_credential_revocation(revoked)
    return RevokeSessionsResponse(sessions_ended=revoked.sessions, api_keys_revoked=len(revoked.key_hashes))


@router.patch("/{user_id}", response_model=UserListResponse)
async def update_user_profile(
    user_id: uuid.UUID,
    payload: UpdateUserProfileRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Update a user's profile attributes. Requires ADMIN. Only non-None fields are applied."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    refuse_erased(user)  # W31: an erased account is never changed or restored
    _refuse_agent_account(user)
    # W31 (E-4): the pseudonym space "erased-…" is reserved — checked only for a value that CHANGES
    refuse_reserved_username(
        username=payload.username if payload.username not in (None, user.username) else None,
        email=payload.email if payload.email not in (None, user.email) else None,
    )

    # Access changes made here are recorded like the dedicated /role and
    # /status routes record them: one access-audit row per field that really
    # changes, written just before the commit so a refused request leaves none.
    access_changes: list[tuple[str, dict, dict]] = []

    # Check email uniqueness if changing
    if payload.email is not None and payload.email != user.email:
        # Without regard to case, and never against the user's own row (so a
        # user's own address may change case).
        existing = await db.execute(
            select(User.id)
            .where(func.lower(User.email) == str(payload.email).lower(), User.id != user.id)
            .limit(1)
        )
        if existing.first() is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already in use")
        access_changes.append(("email_changed", {"email": str(user.email)}, {"email": str(payload.email)}))
        user.email = payload.email

    # Check username uniqueness if changing
    if payload.username is not None and payload.username != user.username:
        existing = await db.execute(select(User).where(User.username == payload.username))
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username already in use")
        access_changes.append(
            ("username_changed", {"username": user.username}, {"username": payload.username})
        )
        user.username = payload.username

    if payload.full_name is not None:
        user.full_name = payload.full_name

    if payload.role is not None:
        if user.id == current_user.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot change your own role")
        _refuse_agent_role(payload.role)
        if _normalize_user_role(payload.role) != UserRole.ADMIN:
            await _assert_not_last_admin(db, user)
        if str(user.role) != str(payload.role):
            access_changes.append(("role_changed", {"role": str(user.role)}, {"role": str(payload.role)}))
        user.role = payload.role

    # Enterprise roles D-16: extra job roles. Only the primary role gives the rank; an extra role only adds
    # permissions. Re-cleaned when the primary role changes (a primary role is never also an extra one).
    # getattr: an older caller's payload (or a test double) may not carry the field at all -- omitted keeps them.
    requested_extras = getattr(payload, "additional_roles", None)
    if requested_extras is not None or payload.role is not None:
        if requested_extras is not None and user.id == current_user.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot change your own role")
        before_extras = _stored_extras(getattr(user, "additional_roles", None))
        wanted = requested_extras if requested_extras is not None else before_extras
        after_extras = _clean_extras(wanted, primary=user.role)
        _refuse_extras_for_agent(user.role, after_extras)
        if after_extras != before_extras:
            access_changes.append((
                "additional_roles_changed",
                {"additional_roles": before_extras},
                {"additional_roles": after_extras},
            ))
        user.additional_roles = after_extras or None

    if payload.is_active is not None:
        if user.id == current_user.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot deactivate your own account")
        if payload.is_active is False:
            await _assert_not_last_admin(db, user)
        if bool(user.is_active) != payload.is_active:
            access_changes.append(
                ("status_changed", {"is_active": user.is_active}, {"is_active": payload.is_active})
            )
        user.is_active = payload.is_active

    for action, before_value, after_value in access_changes:
        await log_access_change(db, action, current_user, target_user_id=user_id,
                                before_value=before_value, after_value=after_value)
    revoked_agent_keys = await _deactivate_sponsored_agents(db, user, current_user) if payload.is_active is False else []
    # Same as update_user_status: deactivation revokes every credential.
    revoked_credentials = (
        await user_lockout.stage_credential_revocation(db, user.id) if payload.is_active is False else None
    )
    await db.commit()
    await agent_principal_service.forget_revoked_keys(revoked_agent_keys)
    await user_lockout.finish_credential_revocation(revoked_credentials)
    await db.refresh(user)
    logger.info("user_profile_updated", user_id=str(user_id), by=str(current_user.id))
    return user


@router.post("", response_model=AdminCreateUserResponse, status_code=201)
async def admin_create_user(
    payload: AdminCreateUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Admin creates a user directly with a temporary password. Requires ADMIN."""
    refuse_reserved_username(username=payload.username, email=payload.email)  # W31 E-4
    # E-mail without regard to case; ``first()`` because the e-mail and the
    # username may clash with two different accounts (one 409, not a 500).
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

    _refuse_agent_role(payload.role)
    extras = _clean_extras(getattr(payload, "additional_roles", None), primary=payload.role)
    temp_password = secrets.token_urlsafe(12)
    logger.info("admin_creating_user", role=str(payload.role), by=str(current_user.id))
    user = User(
        email=payload.email,
        username=payload.username,
        full_name=payload.full_name,
        hashed_password=get_password_hash(temp_password),
        role=payload.role,
        additional_roles=extras or None,
        must_change_password=True,
    )
    db.add(user)
    await db.flush()
    # Who created which account, with which role: it was a log line only, also for a new ADMIN.
    db.add(IdentityEvent(
        event_type=IdentityEventType.USER_CREATED, user_id=user.id, actor_id=current_user.id,
        detail={"role": str(getattr(payload.role, "value", payload.role)), "additional_roles": list(extras or [])},
        success=True,
    ))
    await db.commit()
    await db.refresh(user)

    return AdminCreateUserResponse(
        id=user.id,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        role=user.role,
        additional_roles=list(job_roles_in(user.additional_roles)),
        is_active=user.is_active,
        created_at=user.created_at,
        temp_password=temp_password,
    )


@router.post("/invite", response_model=InviteUserResponse, status_code=201)
async def invite_user(
    payload: InviteUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Invite a user by email with a role and optional project memberships. Requires ADMIN.

    W17b ADM-01: only ``sha256(token)`` is stored; the link carries the token in
    a URL fragment; the link is emailed when SMTP is configured and always
    returned so the admin can copy it (the offline path).
    """
    email = str(payload.email)
    refuse_reserved_username(email=email)  # W31 E-4: an "erased-…" local part is reserved
    existing = await db.execute(select(User).where(func.lower(User.email) == email.lower()))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")

    existing_invite = await db.execute(
        select(UserInvitation).where(
            func.lower(UserInvitation.email) == email.lower(),
            UserInvitation.is_used == False,  # noqa: E712
            UserInvitation.revoked_at.is_(None),
            UserInvitation.expires_at > datetime.now(timezone.utc),
        )
    )
    if existing_invite.scalars().first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active invitation already exists for this email. Resend or revoke it from Pending invitations.",
        )

    _refuse_agent_role(payload.role)
    extras = _clean_extras(getattr(payload, "additional_roles", None), primary=payload.role)
    memberships = await _validated_invite_memberships(db, payload)

    raw, token_hash = new_token()
    invitation = UserInvitation(
        email=email,
        role=payload.role,
        additional_roles=extras or None,
        token=None,
        token_hash=token_hash,
        invited_by_id=current_user.id,
        expires_at=datetime.now(timezone.utc) + INVITATION_LIFETIME,
        project_memberships=memberships or None,
    )
    db.add(invitation)
    await db.flush()
    for m in memberships:
        await record_activity(
            db,
            project_id=m["project_id"],
            event_type="invitation.sent",
            actor=ActorRef.from_user(current_user),
            entity_id=invitation.id,
            entity_label=email,
            context={"role": m["role"]},
        )
    _record_invitation_event(db, IdentityEventType.USER_INVITED, invitation, current_user)
    await db.commit()
    await db.refresh(invitation)

    link = fragment_link(INVITE_PATH, raw)
    email_sent = await _email_invitation(invitation, current_user, link)
    logger.info("invitation_created", invitation_id=str(invitation.id), email_sent=email_sent, by=str(current_user.id))
    return InviteUserResponse(
        id=invitation.id,
        email=invitation.email,
        role=invitation.role,
        additional_roles=list(job_roles_in(getattr(invitation, "additional_roles", None))),
        expires_at=invitation.expires_at,
        invitation_link=link,
        email_sent=email_sent,
    )


async def _validated_invite_memberships(db: AsyncSession, payload: InviteUserRequest) -> list[dict]:
    """Each requested project must exist and be active; one entry per project."""
    out: dict[str, dict] = {}
    for m in payload.project_memberships:
        project = (
            await db.execute(select(Project).where(Project.id == m.project_id))
        ).scalar_one_or_none()
        if project is None or not getattr(project, "is_active", True):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
        _refuse_agent_role(m.role)
        entry: dict[str, object] = {"project_id": str(m.project_id), "role": _normalize_user_role(m.role).value}
        member_extras = _clean_extras(m.additional_roles, primary=m.role)
        if member_extras:
            entry["additional_roles"] = member_extras
        out[str(m.project_id)] = entry
    return list(out.values())


async def _email_invitation(invitation: UserInvitation, inviter: User, link: str) -> bool:
    expires = invitation.expires_at.strftime("%Y-%m-%d %H:%M UTC")
    inviter_name = inviter.full_name or inviter.username
    role = _normalize_user_role(invitation.role).value.replace("_", " ").title()
    html_body = render_invitation_email(inviter_name, role, link, expires)
    text_body = (
        f"{inviter_name} invited you to join TestLookup as {role}.\n\n"
        f"Accept the invitation: {link}\n\nThis invitation expires on {expires}."
    )
    return await send_link_email(invitation.email, "You are invited to TestLookup", html_body, text_body)


async def _invitation_summaries(db: AsyncSession, invitations: list[UserInvitation]) -> list[InvitationSummary]:
    inviter_ids = {i.invited_by_id for i in invitations if i.invited_by_id}
    project_ids: set[uuid.UUID] = set()
    for inv in invitations:
        for m in inv.project_memberships or []:
            try:
                project_ids.add(uuid.UUID(str(m.get("project_id"))))
            except (ValueError, AttributeError):
                continue
    names: dict[uuid.UUID, str] = {}
    if inviter_ids:
        rows = await db.execute(select(User.id, User.full_name, User.username).where(User.id.in_(inviter_ids)))
        names = {r.id: (r.full_name or r.username) for r in rows}
    projects: dict[str, str] = {}
    if project_ids:
        rows = await db.execute(select(Project.id, Project.name).where(Project.id.in_(project_ids)))
        projects = {str(r.id): r.name for r in rows}
    now = datetime.now(timezone.utc)
    return [
        InvitationSummary(
            id=inv.id,
            email=inv.email,
            role=_normalize_user_role(inv.role),
            additional_roles=_stored_extras(getattr(inv, "additional_roles", None)),
            status=invitation_status(inv, now),
            expires_at=inv.expires_at,
            created_at=inv.created_at,
            used_at=inv.used_at,
            revoked_at=inv.revoked_at,
            invited_by_name=names.get(inv.invited_by_id) if inv.invited_by_id else None,
            project_memberships=[
                InvitationMembershipView(
                    project_id=m["project_id"],
                    project_name=projects.get(str(m["project_id"])),
                    role=str(m.get("role") or ""),
                    additional_roles=_stored_extras(m.get("additional_roles")),
                )
                for m in (inv.project_memberships or [])
                if isinstance(m, dict) and m.get("project_id")
            ],
        )
        for inv in invitations
    ]


def _record_invitation_event(
    db: AsyncSession, event_type: IdentityEventType, invitation: UserInvitation, actor: User,
) -> None:
    """Stage one identity event for an invitation an administrator sent or revoked; the caller commits.

    No account exists yet, so ``user_id`` is empty; the invitation's id and role identify it. The
    invited e-mail address is not copied here (it stays on the invitation row).
    """
    from app.models.postgres import IdentityEvent

    db.add(IdentityEvent(
        event_type=event_type, user_id=None, actor_id=actor.id, success=True,
        detail={"invitation_id": str(invitation.id), "role": str(getattr(invitation.role, "value", invitation.role))},
    ))


async def _get_invitation_for_update(db: AsyncSession, invitation_id: uuid.UUID) -> UserInvitation:
    invitation = (
        await db.execute(select(UserInvitation).where(UserInvitation.id == invitation_id).with_for_update())
    ).scalar_one_or_none()
    if invitation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")
    return invitation


@router.post("/invitations/{invitation_id}/revoke", response_model=InvitationSummary)
async def revoke_invitation(
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Kill an invitation link. A used invitation cannot be revoked (the account exists). ADMIN."""
    invitation = await _get_invitation_for_update(db, invitation_id)
    if invitation_status(invitation) == "used":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This invitation was already accepted")
    if invitation.revoked_at is None:
        invitation.revoked_at = datetime.now(timezone.utc)
        _record_invitation_event(db, IdentityEventType.INVITATION_REVOKED, invitation, current_user)
    await db.commit()
    await db.refresh(invitation)
    logger.info("invitation_revoked", invitation_id=str(invitation.id), by=str(current_user.id))
    return (await _invitation_summaries(db, [invitation]))[0]


@router.post("/invitations/{invitation_id}/resend", response_model=InviteUserResponse)
async def resend_invitation(
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Issue a new link (new token, new expiry); the previous link stops working. ADMIN.

    Also the only way to get a copyable link again: the raw token is never
    stored, so an old link cannot be shown twice.
    """
    invitation = await _get_invitation_for_update(db, invitation_id)
    state = invitation_status(invitation)
    if state in ("used", "revoked"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This invitation was {'accepted' if state == 'used' else 'revoked'}; send a new invitation instead",
        )
    raw, token_hash = new_token()
    invitation.token_hash = token_hash
    invitation.expires_at = datetime.now(timezone.utc) + INVITATION_LIFETIME
    await db.commit()
    await db.refresh(invitation)
    link = fragment_link(INVITE_PATH, raw)
    email_sent = await _email_invitation(invitation, current_user, link)
    logger.info("invitation_resent", invitation_id=str(invitation.id), email_sent=email_sent, by=str(current_user.id))
    return InviteUserResponse(
        id=invitation.id,
        email=invitation.email,
        role=invitation.role,
        additional_roles=list(job_roles_in(getattr(invitation, "additional_roles", None))),
        expires_at=invitation.expires_at,
        invitation_link=link,
        email_sent=email_sent,
    )


@router.post("/{user_id}/password-reset-link", response_model=PasswordResetLinkResponse, status_code=201)
async def issue_password_reset_link(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """W17b ADM-02: a single-use reset link for another user. ADMIN.

    The administrator never sees or sets the password. Older unused links for
    the user stop working. Refused for the caller's own account (change-password
    exists for that). Audited without the token.
    """
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use Change password for your own account",
        )
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    refuse_erased(user)  # W31: before the deactivated check — an erased account is never restored
    _refuse_agent_account(user)
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The account is deactivated; activate it first")

    raw, expires_at = await create_password_reset_token(db, user, issued_by=current_user)
    db.add(
        SettingsAuditLog(
            setting_key=f"user:{user.id}",
            action="password_reset_issued",
            actor_id=current_user.id,
            actor_name=current_user.username,
            changed_fields=["password_reset_link"],
        )
    )
    await db.commit()
    link = fragment_link(RESET_PATH, raw)
    email_sent = await email_password_reset(user.email, link, issued_by_admin=True)
    logger.info("password_reset_link_issued", user_id=str(user.id), email_sent=email_sent, by=str(current_user.id))
    return PasswordResetLinkResponse(link=link, email_sent=email_sent, expires_at=expires_at)


# ── User Memberships (aggregated — replaces N+1 per-project fetch) ────────────

@router.get("/{user_id}/memberships")
async def get_user_memberships(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.QA_LEAD)),
):
    """
    Return all project memberships for a user in a single query.
    Replaces the N+1 pattern of fetching each project's members individually.
    """
    result = await db.execute(
        select(ProjectMember, Project)
        .join(Project, ProjectMember.project_id == Project.id)
        .where(ProjectMember.user_id == user_id, Project.is_active.is_(True))
        .order_by(Project.name)
    )
    rows = result.all()
    return [
        {
            "project_id": str(pm.project_id),
            "project_name": p.name,
            "role": _normalize_user_role(pm.role).value,
            "additional_roles": _stored_extras(getattr(pm, "additional_roles", None)),
            "created_at": pm.created_at.isoformat() if pm.created_at else None,
        }
        for pm, p in rows
    ]


@router.get("/{user_id}/access-audit")
async def get_user_access_audit(
    user_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_role(UserRole.QA_LEAD)),
):
    """Return access audit trail for a specific user."""
    from app.services.access_audit_service import get_access_audit_log
    return await get_access_audit_log(db, target_user_id=user_id, limit=limit)


# ── Project Members ───────────────────────────────────────────

@projects_router.get("/{project_id}/members", response_model=list[ProjectMemberResponse])
async def list_project_members(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
    _: User = Depends(require_project_access()),
):
    """List all members of a project."""
    # Verify project exists
    proj_result = await db.execute(select(Project).where(Project.id == project_id))
    if not proj_result.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    result = await db.execute(
        select(ProjectMember, User)
        .join(User, ProjectMember.user_id == User.id)
        .where(ProjectMember.project_id == project_id)
        .order_by(User.full_name)
    )
    rows = result.all()

    return [
        _build_project_member_response(member, user)
        for member, user in rows
    ]


@projects_router.post("/{project_id}/members", response_model=ProjectMemberResponse, status_code=201)
async def add_project_member(
    project_id: uuid.UUID,
    payload: AddProjectMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.QA_LEAD, allow_project_key=True)),
    _: User = Depends(require_project_access()),
):
    """Add a user to a project with a role. Requires QA_LEAD or higher."""
    # Verify project
    proj_result = await db.execute(select(Project).where(Project.id == project_id))
    if not proj_result.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    # Verify user
    user_result = await db.execute(select(User).where(User.id == payload.user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    refuse_erased(user)  # W31: an erased account never regains a membership
    _refuse_agent_account(user)  # E01: an agent's projects come from its registration only

    # Privilege-escalation guard: a non-admin cannot grant a project role (or an
    # extra role) above their own, nor add themselves above their current standing.
    _refuse_agent_role(payload.role)
    extras = _clean_extras(getattr(payload, "additional_roles", None), primary=payload.role)
    await _enforce_member_grant(db, current_user, project_id, payload.role, payload.user_id, additional_roles=extras)

    # Check not already a member
    existing = await db.execute(
        select(ProjectMember).where(
            ProjectMember.user_id == payload.user_id,
            ProjectMember.project_id == project_id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User is already a member of this project",
        )

    normalized_role = _normalize_user_role(payload.role)
    logger.info("adding_project_member", project_id=str(project_id), user_id=str(payload.user_id), role=normalized_role.value, by=str(current_user.id))
    member = ProjectMember(
        user_id=payload.user_id, project_id=project_id, role=normalized_role.value,
        additional_roles=extras or None,
    )
    db.add(member)
    added: dict = {"role": normalized_role.value}
    if extras:
        added["additional_roles"] = extras
    await log_access_change(db, "member_added", current_user, target_user_id=payload.user_id,
                            project_id=project_id, after_value=added)
    await db.commit()
    await db.refresh(member)

    # P3-2: Invalidate membership cache for the added user
    from app.core.deps import invalidate_membership_cache
    await invalidate_membership_cache(payload.user_id)

    return _build_project_member_response(member, user)


@projects_router.patch("/{project_id}/members/{user_id}", response_model=ProjectMemberResponse)
async def update_project_member_role(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: UpdateProjectMemberRoleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.QA_LEAD, allow_project_key=True)),
    _: User = Depends(require_project_access()),
):
    """Update a project member's role. Requires QA_LEAD or higher."""
    # Privilege-escalation guard: a non-admin cannot grant a project role above
    # their own, nor change their own membership role.
    _refuse_agent_role(payload.role)
    granter_project_roles = await _enforce_member_grant(db, current_user, project_id, payload.role, user_id)

    result = await db.execute(
        select(ProjectMember, User)
        .join(User, ProjectMember.user_id == User.id)
        .where(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id)
    )
    row = result.one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project membership not found")

    member, user = row
    refuse_erased(user)  # W31 (an erased account's memberships are deleted; defence in depth)
    _refuse_agent_account(user)
    # Extra roles: omitted keeps them (re-cleaned against the new primary role). Only a NEWLY added extra
    # role passes the ceiling -- removing one lowers access and keeping one an admin gave is not a grant.
    previous_extras = _stored_extras(getattr(member, "additional_roles", None))
    requested_extras = getattr(payload, "additional_roles", None)
    wanted_extras = requested_extras if requested_extras is not None else previous_extras
    new_extras = _clean_extras(wanted_extras, primary=payload.role)
    _enforce_grant_ceiling(
        current_user, payload.role, user_id,
        additional_roles=[r for r in new_extras if r not in previous_extras],
        granter_project_roles=granter_project_roles,
    )
    # Captured BEFORE the mutation: `member` is a live ORM object, so reading
    # `member.role` after the assignment would record the new value as the old
    # one and the audit row would show a change from X to X.
    previous_role = member.role
    # The UserRole member (a str enum: its value is the stored text), as the
    # column is typed and as update_user_role assigns User.role above.
    member.role = _normalize_user_role(payload.role)
    member.additional_roles = new_extras or None
    logger.info("updating_project_member_role", project_id=str(project_id), user_id=str(user_id),
                before=previous_role, after=member.role, by=str(current_user.id))
    # A privilege change inside a project was not audited at all, while the
    # grant beside it was. An admin could escalate a member to a higher project
    # role and the access trail showed only the original, lower grant.
    before_value: dict = {"role": previous_role}
    after_value: dict = {"role": member.role}
    if previous_extras or new_extras:
        before_value["additional_roles"] = previous_extras
        after_value["additional_roles"] = new_extras
    await log_access_change(db, "member_role_changed", current_user, target_user_id=user_id,
                            project_id=project_id,
                            before_value=before_value,
                            after_value=after_value)
    await db.commit()
    await db.refresh(member)

    # P3-2: Invalidate membership cache for the updated user
    from app.core.deps import invalidate_membership_cache
    await invalidate_membership_cache(user_id)

    return _build_project_member_response(member, user)


@projects_router.delete("/{project_id}/members/{user_id}", status_code=204)
async def remove_project_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    # N20: require_project_access() confines a project-bound key to {project_id}.
    current_user: User = Depends(require_role(UserRole.ADMIN, allow_project_key=True)),
    _: User = Depends(require_project_access()),
):
    """Remove a user from a project. Requires ADMIN."""
    result = await db.execute(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project membership not found")
    if str(getattr(member.role, "value", member.role)) == UserRole.AGENT.value:
        # E01: only agent registration gives (and its PATCH takes away) an AGENT membership.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=AGENT_ACCOUNT_DETAIL)
    # Read the role off the row before it is deleted -- afterwards there is
    # nothing left to say WHAT was revoked, only that something was.
    revoked_role = member.role
    logger.info("removing_project_member", project_id=str(project_id), user_id=str(user_id),
                role=revoked_role, by=str(current_user.id))
    # Revocation was the one membership event with no audit row. The trail
    # recorded who was granted access and never who lost it, so it could show a
    # user as a current member of a project they had been removed from -- the
    # exact question an access review asks.
    await log_access_change(db, "member_removed", current_user, target_user_id=user_id,
                            project_id=project_id,
                            before_value={"role": revoked_role},
                            after_value=None)
    await db.delete(member)
    # A key the person bound to this project does not outlive their membership. An instance
    # administrator needs no membership to reach a project, so their bound keys (the usual CI
    # credential) stay.
    removed_user = await db.get(User, user_id)
    revoked_keys = None
    if removed_user is None or str(getattr(removed_user.role, "value", removed_user.role)) != UserRole.ADMIN.value:
        revoked_keys = await user_lockout.stage_project_key_revocation(db, user_id, project_id)
        # Their open failures and the suites they own in this project go back
        # to unassigned, in the same transaction: an assignment is not a grant
        # that outlives the membership.
        from app.services.failed_test_assignment_service import release_work_of_removed_member

        released = await release_work_of_removed_member(db, project_id, user_id)
        logger.info("released_removed_member_work", project_id=str(project_id), user_id=str(user_id), **released)
    await db.commit()
    await user_lockout.finish_key_revocation(revoked_keys)
    # Unassigning failures changes what the assignment reports count; after
    # the commit, so a cached report is not rebuilt from the old rows.
    from app.services.cache_service import bump_analytics_epoch
    await bump_analytics_epoch(project_id)

    # P3-2: Invalidate membership cache for the removed user
    from app.core.deps import invalidate_membership_cache
    await invalidate_membership_cache(user_id)

    # End the live sessions the removed user opened in this project: their
    # session tokens are not re-checked against membership (best effort).
    from app.services import stream_service
    await stream_service.revoke_session_tokens_for_project_member(project_id, user_id)

    return None
