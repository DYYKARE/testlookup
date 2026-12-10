"""SCIM 2.0 provisioning service — user create/update/deactivate with bearer token auth."""
import hashlib
import json
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_password_hash
from app.models.postgres import (
    FederatedIdentity,
    IdentityEvent,
    IdentityEventType,
    SCIMToken,
    SSOConfiguration,
    User,
    UserRole,
)
from app.services import scim_delete_setting
from app.services import subject_erasure_request_service as erasure_requests
from app.services import subject_erasure_service as erasure
from app.services import subject_rights_job_service as jobs
from app.services.sso_service import log_identity_event, resolve_role_from_groups
from app.services.subject_rights_vocab import ERROR_SENTENCES, SOURCE_SCIM
from app.services.user_account_guards import (
    USER_ERASED_DETAIL,
    USERNAME_RESERVED_DETAIL,
    assert_not_last_admin,
    is_erased,
    is_reserved_identity,
)

logger = logging.getLogger(__name__)

SCIM_MAX_PAGE_SIZE = 200

# The value must START with a non-space. With ``(.+)`` both `` +`` and the
# value could take the spaces after ``eq``, so a long run of spaces followed by
# a non-match (a newline) backtracked quadratically: 8,000 spaces took ~110 ms
# per request (CodeQL py/polynomial-redos). Valid filters match exactly as
# before -- `` +`` is greedy, so the value never began with a space anyway.
_SCIM_EQUALITY_FILTER = re.compile(
    r"^(?:urn:ietf:params:scim:schemas:core:2\.0:User:)?"
    r"(userName|email|emails\.value|externalId) +eq +(\S.*)$",
    re.IGNORECASE,
)


class SCIMUserNotFoundError(ValueError):
    """Raised when a SCIM user does not exist within the token's directory scope."""


class SCIMInvalidFilterError(ValueError):
    """Raised when a SCIM filter is unsupported or syntactically invalid."""


def _reserved_value_refused() -> HTTPException:
    """W31 E-4: a userName / e-mail local part starting with ``erased-`` (the pseudonym space) — SCIM's
    own envelope (400 ``invalidValue``, the router's SCIMProjectionError shape)."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"detail": USERNAME_RESERVED_DETAIL, "scimType": "invalidValue"},
    )


def _erased_refused() -> HTTPException:
    """W31 §3.2: an erased account is never changed or restored by an IdP (SCIM 409)."""
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=USER_ERASED_DETAIL)


LAST_ADMIN_DEACTIVATION_DETAIL = (
    "This account is the last active administrator, so it was not deactivated or deleted. "
    "Make another administrator active first, then send the request again."
)
LAST_ADMIN_ROLE_DETAIL = (
    "This account is the last active administrator, so its role was not lowered. "
    "Make another administrator active first, then send the group change again."
)
IDENTITY_CHANGE_REFUSED_DETAIL = (
    "This SCIM token may not change a user's userName or e-mail. Use a token that is bound to the "
    "identity provider the account signs in with, or ask an administrator to change it."
)


async def _refuse_last_admin(db: AsyncSession, user: User, detail: str) -> None:
    """No SCIM token locks the instance out: the last active administrator is never deactivated, deleted
    or demoted over SCIM. The shared guard decides; its refusal becomes a SCIM 409 with a plain sentence."""
    try:
        await assert_not_last_admin(db, user)
    except HTTPException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc


def _refuse_identity_change(sso_config_id: uuid.UUID | None, current: str, new: str) -> None:
    """A userName or e-mail change needs a token bound to the directory the account is linked to.

    Every account can ask for a password-reset mail (a SCIM-created one too: its first password is random),
    so whoever sets the address can take the account over. A bound token only ever loads accounts linked to
    its own directory (:func:`_scope_user_query`), so "bound" is the whole test here. Re-sending the stored
    value in another letter case is not a change (a full PUT always repeats both)."""
    if sso_config_id is None and new != current.strip().casefold():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=IDENTITY_CHANGE_REFUSED_DETAIL)


def normalize_scim_pagination(start_index: int, count: int) -> tuple[int, int]:
    """Apply RFC 7644 pagination coercion and the provider page-size cap."""
    return max(1, start_index), min(SCIM_MAX_PAGE_SIZE, max(0, count))


def _canonical_scim_username(username: str) -> str:
    """Canonicalize the application username identity used by SCIM."""
    canonical = username.strip().casefold()
    if not canonical:
        raise ValueError("Username must be a non-empty value")
    return canonical


def _canonical_scim_email(email: str) -> str:
    """Canonicalize the application email identity used by SCIM."""
    canonical = email.strip().casefold()
    if not canonical:
        raise ValueError("Email must be a non-empty value")
    return canonical


def _canonical_scim_external_id(external_id: str) -> str:
    """Trim a case-exact SCIM external identifier and reject empty values."""
    canonical = external_id.strip()
    if not canonical:
        raise ValueError("External ID must be a non-empty value")
    return canonical


def _normalize_group_refs(groups: list | None) -> list[dict[str, str]]:
    """Normalize legacy string groups and canonical SCIM group references."""
    refs_by_value: dict[str, dict[str, str]] = {}
    for group in groups or []:
        if isinstance(group, str) and group:
            ref = {"value": group}
        elif isinstance(group, dict):
            value = group.get("value")
            display = group.get("display")
            if isinstance(value, str) and value:
                ref = {"value": value}
                if isinstance(display, str) and display:
                    ref["display"] = display
            else:
                continue
        else:
            continue
        existing = refs_by_value.get(ref["value"])
        if existing is not None:
            if "display" not in existing and "display" in ref:
                existing["display"] = ref["display"]
            continue
        refs_by_value[ref["value"]] = ref
    return list(refs_by_value.values())


def _group_refs_for_audit(groups: list | None) -> list[dict[str, str]]:
    """Return deterministic group references for comparisons and audit details."""
    return sorted(
        _normalize_group_refs(groups),
        key=lambda ref: (ref["value"], ref.get("display", "")),
    )


def _group_role_names(refs: list[dict[str, str]]) -> list[str]:
    return [ref.get("display") or ref["value"] for ref in refs]


def _group_ref_matches(candidate: dict[str, str], target: dict[str, str]) -> bool:
    """Match removals by stable value, with display fallback for legacy callers."""
    needles = {value for value in target.values() if value}
    return candidate["value"] in needles or candidate.get("display") in needles


# ── SCIM Token management ───────────────────────────────────────────────────


def _hash_token(raw_token: str) -> str:
    """SHA-256 hash of a SCIM bearer token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def create_scim_token(
    db: AsyncSession,
    name: str,
    created_by_id: uuid.UUID,
    sso_config_id: uuid.UUID | None = None,
    expires_days: int | None = None,
) -> tuple[SCIMToken, str]:
    """Create a new SCIM bearer token. Returns (token_record, raw_token)."""
    raw_token = f"scim_{secrets.token_urlsafe(32)}"
    token_hash = _hash_token(raw_token)
    token_hint = raw_token[:8] + "..."

    expires_at = None
    if expires_days:
        expires_at = datetime.now(timezone.utc) + timedelta(days=expires_days)

    scim_token = SCIMToken(
        name=name,
        token_hash=token_hash,
        token_hint=token_hint,
        sso_config_id=sso_config_id,
        created_by_id=created_by_id,
        expires_at=expires_at,
    )
    db.add(scim_token)
    await db.flush()
    return scim_token, raw_token


async def validate_scim_token(db: AsyncSession, bearer_token: str) -> Optional[SCIMToken]:
    """Validate a SCIM bearer token. Returns the SCIMToken record or None."""
    token_hash = _hash_token(bearer_token)
    result = await db.execute(
        select(SCIMToken).where(
            SCIMToken.token_hash == token_hash,
            SCIMToken.is_active == True,  # noqa: E712
        )
    )
    token = result.scalar_one_or_none()
    if token is None:
        return None

    # Check expiry
    if token.expires_at and token.expires_at < datetime.now(timezone.utc):
        return None

    # A token bound to an IdP is delegated authority from that configuration.
    # Replacing or disabling the IdP must therefore revoke that authority even
    # when the token row itself has not been manually revoked. An unbound token
    # has no configuration to follow; it reaches only the accounts provisioning
    # manages (see ``_scope_user_query``).
    if token.sso_config_id is not None:
        config_result = await db.execute(
            select(SSOConfiguration.is_active).where(
                SSOConfiguration.id == token.sso_config_id
            )
        )
        if config_result.scalar_one_or_none() is not True:
            return None

    # Update last_used_at
    token.last_used_at = datetime.now(timezone.utc)
    return token


# ── SCIM User operations ────────────────────────────────────────────────────


async def scim_create_user(
    db: AsyncSession,
    username: str,
    email: str,
    display_name: str | None = None,
    external_id: str | None = None,
    groups: list[str] | None = None,
    group_refs: list[dict[str, str]] | None = None,
    active: bool = True,
    sso_config_id: uuid.UUID | None = None,
    ip_address: str | None = None,
) -> User:
    """Create a new user via SCIM provisioning."""
    username = _canonical_scim_username(username)
    email = _canonical_scim_email(email)
    if is_reserved_identity(username=username, email=email):
        raise _reserved_value_refused()
    if external_id is not None:
        external_id = _canonical_scim_external_id(external_id)
    if sso_config_id is not None and external_id is not None:
        result = await db.execute(
            select(FederatedIdentity).where(
                FederatedIdentity.sso_config_id == sso_config_id,
                FederatedIdentity.external_id == external_id,
            )
        )
        if result.scalar_one_or_none():
            raise ValueError(f"External ID '{external_id}' already exists in this directory")
    # Check for existing user by email
    result = await db.execute(select(User).where(func.lower(User.email) == email))
    existing = result.scalar_one_or_none()
    if existing:
        raise ValueError(f"User with email '{email}' already exists")

    # Check for existing username
    result = await db.execute(select(User).where(func.lower(User.username) == username))
    if result.scalar_one_or_none():
        raise ValueError(f"User with username '{username}' already exists")

    # Resolve role from groups
    config = None
    if sso_config_id:
        cfg_result = await db.execute(
            select(SSOConfiguration).where(SSOConfiguration.id == sso_config_id)
        )
        config = cfg_result.scalar_one_or_none()

    role = UserRole.VIEWER
    if config and groups:
        role = resolve_role_from_groups(groups, config.role_mapping, config.default_role)

    user = User(
        email=email,
        username=username,
        full_name=display_name,
        hashed_password=get_password_hash(secrets.token_urlsafe(32)),
        role=role,
        is_active=active,
        must_change_password=False,
    )
    db.add(user)
    await db.flush()

    # Create federated identity link if SSO config provided
    if sso_config_id and external_id:
        fed_identity = FederatedIdentity(
            user_id=user.id,
            sso_config_id=sso_config_id,
            external_id=external_id,
            external_email=email,
            external_display_name=display_name,
            external_groups=group_refs if group_refs is not None else groups or [],
        )
        db.add(fed_identity)

    await log_identity_event(
        db,
        IdentityEventType.SCIM_USER_CREATED,
        user_id=user.id,
        sso_config_id=sso_config_id,
        detail={"email": email, "username": username, "role": str(role), "external_id": external_id},
        ip_address=ip_address,
    )

    return user


async def scim_update_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    username: str | None = None,
    email: str | None = None,
    display_name: str | None = None,
    external_id: str | None = None,
    active: bool | None = None,
    groups: list[str] | None = None,
    group_refs: list[dict[str, str]] | None = None,
    group_operations: list[tuple[str, list[dict[str, str]] | None]] | None = None,
    sso_config_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    full_replace: bool = False,
    clear_display_name: bool = False,
) -> User:
    """Update an existing user via SCIM."""
    query = select(User).where(User.id == user_id)
    query = _scope_user_query(query, sso_config_id)
    result = await db.execute(query)
    user = result.scalar_one_or_none()
    if user is None:
        raise SCIMUserNotFoundError(f"User {user_id} not found")
    deactivation_only = (
        active is False and username is None and email is None and display_name is None
        and external_id is None and groups is None and group_refs is None and not group_operations
        and not full_replace and not clear_display_name
    )
    if is_erased(user) and not deactivation_only:
        # W31: PUT / PATCH (incl. active=true) of an erased account → 409; DELETE (deactivate) stays a no-op.
        # An IdP-bound token never reaches here for an erased row: the erasure deleted its federated link.
        raise _erased_refused()

    if external_id is not None:
        external_id = _canonical_scim_external_id(external_id)
    if sso_config_id is not None and external_id is not None:
        duplicate_result = await db.execute(
            select(FederatedIdentity).where(
                FederatedIdentity.sso_config_id == sso_config_id,
                FederatedIdentity.external_id == external_id,
                FederatedIdentity.user_id != user_id,
            )
        )
        if duplicate_result.scalar_one_or_none():
            raise ValueError(f"External ID '{external_id}' already exists in this directory")

    fed = None
    if group_operations:
        if sso_config_id is None:
            raise ValueError("SCIM group add/remove operations require an IdP-bound token")
        fed_result = await db.execute(
            select(FederatedIdentity).where(
                FederatedIdentity.user_id == user_id,
                FederatedIdentity.sso_config_id == sso_config_id,
            )
        )
        fed = fed_result.scalar_one_or_none()
        if fed is None:
            raise SCIMUserNotFoundError(f"User {user_id} not found")

        patched_refs = _normalize_group_refs(fed.external_groups)
        for operation, refs in group_operations:
            if operation == "replace":
                patched_refs = _normalize_group_refs(refs)
            elif operation == "add":
                for ref in _normalize_group_refs(refs):
                    if not any(existing["value"] == ref["value"] for existing in patched_refs):
                        patched_refs.append(ref)
            elif operation == "remove":
                targets = _normalize_group_refs(refs)
                patched_refs = [
                    candidate
                    for candidate in patched_refs
                    if not any(_group_ref_matches(candidate, target) for target in targets)
                ]
        group_refs = patched_refs
        groups = _group_role_names(patched_refs)

    changes: dict = {}
    if username is not None:
        username = _canonical_scim_username(username)
    if username is not None and username != user.username:
        _refuse_identity_change(sso_config_id, user.username, username)
        if is_reserved_identity(username=username):
            raise _reserved_value_refused()
        # Check uniqueness
        dup = await db.execute(
            select(User).where(func.lower(User.username) == username, User.id != user_id)
        )
        if dup.scalar_one_or_none():
            raise ValueError(f"Username '{username}' is already taken")
        changes["username"] = {"old": user.username, "new": username}
        user.username = username

    if email is not None:
        email = _canonical_scim_email(email)
    if email is not None and email != user.email:
        _refuse_identity_change(sso_config_id, user.email, email)
        if is_reserved_identity(email=email):
            raise _reserved_value_refused()
        dup = await db.execute(
            select(User).where(func.lower(User.email) == email, User.id != user_id)
        )
        if dup.scalar_one_or_none():
            raise ValueError(f"Email '{email}' is already taken")
        changes["email"] = {"old": user.email, "new": email}
        user.email = email

    if clear_display_name or full_replace or display_name is not None:
        next_display_name = None if clear_display_name else display_name
        if next_display_name != user.full_name:
            changes["display_name"] = {
                "old": user.full_name,
                "new": next_display_name,
            }
            user.full_name = next_display_name

    if active is not None:
        old_active = user.is_active
        if old_active and not active:
            await _refuse_last_admin(db, user, LAST_ADMIN_DEACTIVATION_DETAIL)
        user.is_active = active
        if old_active and not active:
            changes["deactivated"] = True
            # Enterprise roles E01-S02: a deactivated sponsor takes their AI agents and agent keys along.
            from app.services.agent_principal_service import deactivate_agents_of_sponsor

            await deactivate_agents_of_sponsor(db, user, actor=None, reason="sponsor deactivated by SCIM")
            # A deprovisioned person's own credentials go too, in this transaction; the route ends
            # their live sessions after its commit (``user_lockout.finish_staged``).
            from app.services import user_lockout

            await user_lockout.stage_for_caller_commit(db, user.id)
        elif not old_active and active:
            changes["reactivated"] = True

    # Update role from groups if config available
    if groups is not None and sso_config_id:
        cfg_result = await db.execute(
            select(SSOConfiguration).where(SSOConfiguration.id == sso_config_id)
        )
        config = cfg_result.scalar_one_or_none()
        if config:
            new_role = resolve_role_from_groups(groups, config.role_mapping, config.default_role)
            if user.role != new_role:
                if new_role != UserRole.ADMIN:
                    await _refuse_last_admin(db, user, LAST_ADMIN_ROLE_DETAIL)
                changes["role"] = {"old": str(user.role), "new": str(new_role)}
                user.role = new_role

    # Update federated identity attributes owned by this directory.
    if sso_config_id and (
        groups is not None
        or external_id is not None
        or email is not None
        or display_name is not None
        or clear_display_name
    ):
        if fed is None:
            fed_result = await db.execute(
                select(FederatedIdentity).where(
                    FederatedIdentity.user_id == user_id,
                    FederatedIdentity.sso_config_id == sso_config_id,
                )
            )
            fed = fed_result.scalar_one_or_none()
        if fed:
            if external_id is not None and external_id != fed.external_id:
                changes["external_id"] = {"old": fed.external_id, "new": external_id}
                fed.external_id = external_id
            if groups is not None:
                next_group_refs = _normalize_group_refs(
                    group_refs if group_refs is not None else groups
                )
                old_group_refs = _group_refs_for_audit(fed.external_groups)
                new_group_refs = _group_refs_for_audit(next_group_refs)
                if new_group_refs != old_group_refs:
                    changes["groups"] = {
                        "old": old_group_refs,
                        "new": new_group_refs,
                    }
                fed.external_groups = next_group_refs
            if email and email != fed.external_email:
                changes["directory_email"] = {
                    "old": fed.external_email,
                    "new": email,
                }
                fed.external_email = email
            if clear_display_name or full_replace or display_name is not None:
                next_external_display_name = (
                    None if clear_display_name else display_name
                )
                if next_external_display_name != fed.external_display_name:
                    changes["directory_display_name"] = {
                        "old": fed.external_display_name,
                        "new": next_external_display_name,
                    }
                    fed.external_display_name = next_external_display_name

    # Determine event type
    event_type = IdentityEventType.SCIM_USER_UPDATED
    if changes.get("deactivated"):
        event_type = IdentityEventType.SCIM_USER_DEACTIVATED
    elif changes.get("reactivated"):
        event_type = IdentityEventType.SCIM_USER_REACTIVATED

    await log_identity_event(
        db,
        event_type,
        user_id=user.id,
        sso_config_id=sso_config_id,
        detail=changes or {"no_changes": True},
        ip_address=ip_address,
    )

    return user


async def scim_delete_user(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    sso_config_id: uuid.UUID | None,
    scim_token_id: uuid.UUID | None,
    ip_address: str | None,
) -> Optional[uuid.UUID]:
    """SCIM ``DELETE /Users/{id}`` (W38, W31 F-2; contract D-8..D-10). Returns the erasure job's id when this call
    STARTED an erasure (the route dispatches the worker after its commit), else None. Stages only; the route
    commits ONE transaction. The token's scope and the 404 are :func:`_scope_user_query`'s.

    The last active administrator is never deactivated here, in either mode: the call is refused with 409
    (:func:`_refuse_last_admin`) and the account stays active.

    * ``deactivate`` (the operator setting's default): today's soft delete, byte-identical —
      :func:`scim_update_user` with ``active=False`` (``SCIM_USER_DEACTIVATED`` / ``SCIM_USER_UPDATED
      {"no_changes": true}``).
    * ``erase``, D-10 (idempotent): a live erasure job → one ``SCIM_USER_UPDATED {"no_changes": true,
      "erasure_job_id"}``, nothing else; an erased person → today's no-op.
    * ``erase``, D-9 (never leaves the account active): a refused erasure (``not_a_person``,
      ``export_blocks_erasure``) → today's deactivation + ``SCIM_ERASURE_REFUSED``
      (``success=False``, ``detail={"code"}``) so an administrator sees it and can erase by hand.
      The one exception is ``last_admin``: the deactivation is refused too (409) and nothing is recorded.
    * ``erase``: the W31 erasure with no human actor — job ``source="scim"`` (``requested_by_id`` NULL), the person's
      pending erasure request accepted (``decided_by_id`` NULL), the lock-out (audit row actor NULL, ``after_value``
      + ``{"via": "scim", "scim_token_id"}`` and the request id), then ``SCIM_USER_ERASURE_STARTED``
      ``{job_id, scim_token_id}``.
    """
    if await scim_delete_setting.get_action(db) != scim_delete_setting.ACTION_ERASE:
        await scim_update_user(
            db=db, user_id=user_id, active=False, sso_config_id=sso_config_id, ip_address=ip_address,
        )
        return None
    # The person's row FOR UPDATE first (the erasure route's lock order: user → job / request), in today's scope.
    query = _scope_user_query(select(User).where(User.id == user_id), sso_config_id)
    result = await db.execute(query.with_for_update().execution_options(populate_existing=True))
    user = result.scalar_one_or_none()
    if user is None:
        raise SCIMUserNotFoundError(f"User {user_id} not found")
    token = str(scim_token_id) if scim_token_id is not None else None
    live = await jobs.live_job(db, subject_id=user.id, kind=jobs.KIND_ERASURE)
    if live is not None:
        await _erasure_already_started(db, user, live.id, sso_config_id, ip_address)
        return None
    if is_erased(user):
        await scim_update_user(
            db=db, user_id=user.id, active=False, sso_config_id=sso_config_id, ip_address=ip_address,
        )
        return None
    code = await erasure.refusal(db, subject=user, actor=None)
    if code is not None:
        await scim_update_user(
            db=db, user_id=user.id, active=False, sso_config_id=sso_config_id, ip_address=ip_address,
        )
        await log_identity_event(
            db, IdentityEventType.SCIM_ERASURE_REFUSED, user_id=user.id, sso_config_id=sso_config_id,
            detail={"code": code}, ip_address=ip_address, success=False, error_message=ERROR_SENTENCES[code],
        )
        logger.info("scim_erasure_refused user_id=%s code=%s", user.id, code)
        return None
    try:
        job = await jobs.create_erasure_job(db, subject=user, actor=None, source=SOURCE_SCIM)
    except jobs.ErasureRunning as running:
        await _erasure_already_started(db, user, running.job_id, sso_config_id, ip_address)
        return None
    closed = await erasure_requests.close_pending_for(db, subject_id=user.id, job_id=job.id, decided_by_id=None)
    audit_extra: dict[str, Optional[str]] = {"via": "scim", "scim_token_id": token}
    if closed is not None:
        audit_extra["request_id"] = str(closed)
    await erasure.stage_lockout(db, subject=user, actor=None, job=job, audit_extra=audit_extra)
    await log_identity_event(
        db, IdentityEventType.SCIM_USER_ERASURE_STARTED, user_id=user.id, sso_config_id=sso_config_id,
        detail={"job_id": str(job.id), "scim_token_id": token}, ip_address=ip_address,
    )
    logger.info("scim_erasure_started user_id=%s job_id=%s", user.id, job.id)
    return job.id


async def _erasure_already_started(
    db: AsyncSession, user: User, job_id: uuid.UUID | None, sso_config_id: uuid.UUID | None, ip_address: str | None,
) -> None:
    """D-10: an IdP's retry while the erasure is queued / running is a no-op success — ONE ``SCIM_USER_UPDATED``
    row naming the live job, nothing else (no second job, no second lock-out)."""
    await log_identity_event(
        db, IdentityEventType.SCIM_USER_UPDATED, user_id=user.id, sso_config_id=sso_config_id,
        detail={"no_changes": True, "erasure_job_id": str(job_id) if job_id is not None else None},
        ip_address=ip_address,
    )


def _scope_user_query(query, sso_config_id: uuid.UUID | None):
    """Restrict a user query to the accounts a SCIM token may read and write.

    * A token bound to an SSO configuration: the accounts linked to that directory.
    * An unbound token: the accounts provisioning manages. That is an account SCIM created (a
      ``SCIM_USER_CREATED`` identity event names it; :func:`scim_create_user` writes that row in the same
      transaction as the user, every time, and nothing else writes one) or an account with a federated link
      to any directory. A local-only account, a local administrator included, is out of scope and answers
      404 like any unknown id.

    Every user read and write in this module, and the group routes' member lookups, go through here.
    """
    if sso_config_id is not None:
        return query.where(
            User.id.in_(
                select(FederatedIdentity.user_id).where(
                    FederatedIdentity.sso_config_id == sso_config_id
                )
            )
        )
    return query.where(
        or_(
            User.id.in_(select(FederatedIdentity.user_id)),
            User.id.in_(
                select(IdentityEvent.user_id).where(
                    IdentityEvent.event_type == IdentityEventType.SCIM_USER_CREATED,
                    IdentityEvent.user_id.is_not(None),
                )
            ),
        )
    )


async def scim_visible_user_ids(
    db: AsyncSession,
    user_ids: set[uuid.UUID],
    sso_config_id: uuid.UUID | None,
) -> set[uuid.UUID]:
    """The subset of ``user_ids`` the token may read and write (the group routes' member check)."""
    if not user_ids:
        return set()
    query = _scope_user_query(select(User.id).where(User.id.in_(list(user_ids))), sso_config_id)
    return set((await db.execute(query)).scalars().all())


async def scim_get_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    sso_config_id: uuid.UUID | None = None,
) -> Optional[User]:
    """Get a user by ID for SCIM responses."""
    query = _scope_user_query(select(User).where(User.id == user_id), sso_config_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def scim_list_users(
    db: AsyncSession,
    start_index: int = 1,
    count: int = 100,
    filter_str: str | None = None,
    sso_config_id: uuid.UUID | None = None,
) -> tuple[list[User], int]:
    """List users for SCIM with optional filter. Returns (users, total_count)."""
    start_index, count = normalize_scim_pagination(start_index, count)
    query = _scope_user_query(select(User), sso_config_id)

    # Basic SCIM filter support: userName eq "value" or email eq "value".
    # An unrecognised filter must NOT silently return the whole directory —
    # that surprises an IdP expecting a narrowed result. Return empty instead.
    if filter_str:
        parsed_filter = _parse_scim_filter(filter_str)
        if parsed_filter is None:
            logger.warning("Unsupported or invalid SCIM filter: %s", filter_str)
            raise SCIMInvalidFilterError("The supplied SCIM filter is invalid or unsupported")
        attribute, value = parsed_filter
        if attribute == "username":
            query = query.where(func.lower(User.username) == value.strip().casefold())
        elif attribute in {"email", "emails.value"}:
            query = query.where(func.lower(User.email) == value.casefold())
        else:
            external_id = value.strip()
            if not external_id:
                return [], 0
            fed_result = await db.execute(
                select(FederatedIdentity.user_id).where(
                    FederatedIdentity.external_id == external_id,
                    *(
                        [FederatedIdentity.sso_config_id == sso_config_id]
                        if sso_config_id is not None
                        else []
                    ),
                )
            )
            user_ids = [row[0] for row in fed_result.all()]
            if not user_ids:
                return [], 0
            query = query.where(User.id.in_(user_ids))

    # Total count
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    # RFC 7644 permits count=0 when a client needs only totalResults.
    if count == 0:
        return [], total

    # Paginate (SCIM uses 1-based indexing)
    offset = max(0, start_index - 1)
    query = query.order_by(User.created_at, User.id).offset(offset).limit(count)
    result = await db.execute(query)
    users = list(result.scalars().all())

    return users, total


async def scim_identity_map(
    db: AsyncSession,
    user_ids: list[uuid.UUID],
    sso_config_id: uuid.UUID | None,
) -> dict[uuid.UUID, FederatedIdentity]:
    """Batch-load response identity metadata for one bound SCIM directory."""
    if sso_config_id is None or not user_ids:
        return {}
    result = await db.execute(
        select(FederatedIdentity).where(
            FederatedIdentity.user_id.in_(user_ids),
            FederatedIdentity.sso_config_id == sso_config_id,
        )
    )
    return {identity.user_id: identity for identity in result.scalars().all()}


def _parse_scim_filter(filter_str: str) -> tuple[str, str] | None:
    """Parse one complete supported SCIM equality predicate."""
    match = _SCIM_EQUALITY_FILTER.fullmatch(filter_str.strip())
    if match is None:
        return None
    try:
        value = json.loads(match.group(2))
    except json.JSONDecodeError:
        return None
    if not isinstance(value, str) or not value:
        return None
    return match.group(1).lower(), value


def _extract_scim_filter_value(filter_str: str) -> str | None:
    """Return a supported filter value for compatibility with existing callers."""
    parsed_filter = _parse_scim_filter(filter_str)
    return parsed_filter[1] if parsed_filter is not None else None


def user_to_scim_resource(
    user: User,
    base_url: str = "",
    federated_identity: FederatedIdentity | None = None,
) -> dict:
    """Convert a User model to a SCIM 2.0 User resource dict."""
    resource = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "id": str(user.id),
        "userName": user.username,
        "displayName": user.full_name or user.username,
        "active": user.is_active,
        "emails": [
            {"value": user.email, "type": "work", "primary": True}
        ],
        "name": {
            "formatted": user.full_name or user.username,
        },
        "meta": {
            "resourceType": "User",
            "created": user.created_at.isoformat() if user.created_at else None,
            "lastModified": (user.updated_at or user.created_at).isoformat() if user.created_at else None,
            "location": f"{base_url}/api/v1/scim/v2/Users/{user.id}" if base_url else f"/api/v1/scim/v2/Users/{user.id}",
        },
    }
    if federated_identity is not None:
        resource["externalId"] = federated_identity.external_id
        resource["groups"] = _normalize_group_refs(federated_identity.external_groups)
    return resource
