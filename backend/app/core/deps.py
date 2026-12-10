"""Dependencies for FastAPI (authentication, authorisation, webhook security)."""
import hashlib
import hmac
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.request_path import routed_path
from app.core.security import ExpiredSignatureError, JWTError, decode_token
from app.db.postgres import get_db
from app.core.agent_principals import (
    AGENT_CREDENTIAL_REFUSED,
    AGENT_PRINCIPALS_FLAG,
    agent_has_expired,
    agent_instance_grants,
    agent_project_grants,
    bind_agent_request_mode,
    bind_agent_scope,
    is_agent,
    load_agent_scope,
    sponsor_is_usable,
)
from app.core.permissions import (
    LADDER,
    Permission,
    assigned_roles,
    effective_grants,
    granted,
    has_permission,
    normalize_role,
    permission_refusal_detail,
    rank_index,
    user_roles,
)
from app.models.postgres import ApiKey, ProjectMember, User, UserRole

logger = logging.getLogger(__name__)

_API_KEY_BOUND_PROJECT_ATTR = "_testlookup_api_key_project_id"

# Which credential authenticated *this* request. Stashed on the loaded ``User``
# object exactly like ``_API_KEY_BOUND_PROJECT_ATTR`` above — the User row is
# loaded fresh from the request-scoped session by every auth dependency, so the
# attribute lives and dies with the request and needs no separate contextvar.
#
# It exists because the two facts are NOT the same: a *user-scoped* API key
# binds ``project_id = None``, which is indistinguishable from a JWT if you only
# look at the project binding. Downstream policy that must treat machine
# credentials differently (e.g. an MFA gate, which must never challenge a
# CI-embedded API key) needs the credential kind, not the project scope.
_CREDENTIAL_KIND_ATTR = "_testlookup_credential_kind"

CREDENTIAL_KIND_JWT = "jwt"
CREDENTIAL_KIND_API_KEY = "api_key"


@dataclass(frozen=True)
class AuthorizedTestCaseContext:
    """Server-resolved ownership for a test-case scoped operation."""

    test_case: object
    test_run: object
    run_id: uuid.UUID
    project_id: uuid.UUID

oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/login",
    scheme_name="JWT",
)

# CLI-5: Optional OAuth2 scheme for dual auth (JWT OR API key)
oauth2_scheme_optional = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/login",
    scheme_name="JWT",
    auto_error=False,
)

# Role hierarchy — higher index = more privileged. The five ranks only; job
# roles and AGENT are placed on it by ``permissions.rank_index`` (base rank
# VIEWER). Index it through ``rank_index``, never ``_ROLE_ORDER.index``.
_ROLE_ORDER: list[UserRole] = list(LADDER)


def _normalize_user_role(value: UserRole | str) -> UserRole:
    """Convert a stored role string to a UserRole enum.

    After migration 0045 cleaned legacy ``'UserRole.X'`` values, this is a
    simple str → enum conversion.  The ``UserRole.`` prefix guard is retained
    only as a safety net for any un-migrated rows.
    """
    return normalize_role(value)


def _bind_api_key_project(user: User, project_id: uuid.UUID | None) -> User:
    """Attach request-local API-key project scope to the loaded user object."""
    setattr(user, _API_KEY_BOUND_PROJECT_ATTR, project_id)
    return user


def _api_key_bound_project(user: User) -> uuid.UUID | None:
    value = getattr(user, _API_KEY_BOUND_PROJECT_ATTR, None)
    return value if isinstance(value, uuid.UUID) else None


def _bind_credential_kind(user: User, kind: str) -> User:
    """Record which credential authenticated this request on the user object."""
    setattr(user, _CREDENTIAL_KIND_ATTR, kind)
    return user


def credential_kind(user: User) -> str | None:
    """Return the credential that authenticated the current request.

    ``"jwt"`` (:data:`CREDENTIAL_KIND_JWT`) or ``"api_key"``
    (:data:`CREDENTIAL_KIND_API_KEY`); ``None`` when the ``User`` did not come
    from one of the auth dependencies (e.g. a row loaded by a service, or a
    test fixture that overrides the dependency wholesale). ``None`` means
    "unknown", never "jwt" — callers gating on *machine credential* should test
    ``== CREDENTIAL_KIND_API_KEY``, and callers gating on *interactive human*
    should test ``== CREDENTIAL_KIND_JWT``, so an unknown falls out of both.
    """
    value = getattr(user, _CREDENTIAL_KIND_ATTR, None)
    return value if value in (CREDENTIAL_KIND_JWT, CREDENTIAL_KIND_API_KEY) else None


# ── API-key scopes (QA-R3-11) ────────────────────────────────────────────────
#
# ``api_keys.scopes`` was read in exactly one place, the streaming ingest
# dependency. Everywhere else a key declared ``["stream:write"]`` acted with
# its owner's full role: through the routes that opt in with
# ``require_role(UserRole.ADMIN, allow_project_key=True)`` a CI streaming key
# deleted runs, reset its project, purged retention and removed members, and
# ``POST /api/v1/keys`` minted it an unrestricted, never-expiring replacement
# that outlived revoking it.
#
# The rule: a key with a NON-EMPTY scope list may do only what it lists. An
# empty list is a legacy full-access key, exactly as the streaming dependency
# has always treated it.

#: Lets a scoped key use a route that opts a project-bound key in with
#: ``require_role(UserRole.ADMIN, allow_project_key=True)``: deleting the
#: project's runs, resetting it, its retention and deletion jobs, member
#: removal, release/phase deletion, compliance packs, release-gate policies.
PROJECT_ADMIN_SCOPE = "project:admin"

#: What a scoped key without :data:`PROJECT_ADMIN_SCOPE` is told on such a route.
PROJECT_ADMIN_SCOPE_DETAIL = (
    f"This API key's scopes do not include {PROJECT_ADMIN_SCOPE!r}, which this "
    "endpoint requires. Mint a key with that scope (or use a signed-in session)."
)

#: Lets a scoped key WRITE (any method but GET/HEAD/OPTIONS) on a route gated
#: below QA_LEAD: signed-in-only and QA_ENGINEER routes, and the writes of the
#: project-scoped guards on them (re-audit N32). ``project:admin`` implies it.
PROJECT_WRITE_SCOPE = "project:write"

#: What a scoped key without :data:`PROJECT_WRITE_SCOPE` is told on a write.
PROJECT_WRITE_SCOPE_DETAIL = (
    f"This API key's scopes do not include {PROJECT_WRITE_SCOPE!r} (or "
    f"{PROJECT_ADMIN_SCOPE!r}), which a write through this endpoint requires. "
    "Mint a key with that scope (or use a signed-in session)."
)

#: Lets a key use the streaming ingest endpoints (``/api/v1/stream/*``).
STREAM_WRITE_SCOPE = "stream:write"
#: A scoped key's way of saying "reads only" (enterprise roles E01-S03): it holds
#: neither ``project:write`` nor ``project:admin``, so every write is refused.
PROJECT_READ_SCOPE = "project:read"

#: The complete server-side scope vocabulary (re-audit N31). ``POST
#: /api/v1/keys`` refuses any other name with a 422, so every scope a key can
#: be minted with is enforced somewhere:
#:
#: * ``stream:write``: the streaming ingest dependency
#:   (``get_streaming_api_key_context``). A key without it is refused there.
#: * the batch ingest routes (``/api/v1/ingest*`` and the stream-session routes): a scoped key
#:   needs ``stream:write``, ``project:write`` or ``project:admin`` (``ensure_ingest_scope``), so a
#:   ``project:read`` key cannot upload.
#: * ``project:write``: every non-safe request of a scoped key that reaches
#:   ``get_current_active_user`` (all role and project guards), unless the
#:   route is marked :func:`takes_scoped_key_writes`.
#: * ``project:admin``: ``require_role`` at QA_LEAD and above (any method) and
#:   ``require_project_role`` at QA_LEAD and above (writes); implies
#:   ``project:write``.
#:
#: An EMPTY list is a legacy full-access key and passes every check above.
API_KEY_SCOPES: dict[str, str] = {
    PROJECT_READ_SCOPE: "Read only: any write is refused (the usual scope of an AI agent's key)",
    STREAM_WRITE_SCOPE: "Stream test results (/api/v1/stream/*)",
    PROJECT_WRITE_SCOPE: "Write below the QA_LEAD role (runs, triage, suites, feedback, ...)",
    PROJECT_ADMIN_SCOPE: "Administer the key's project (QA_LEAD/ADMIN routes); implies project:write",
}

_API_KEY_GRANT_ATTR = "_testlookup_api_key_grant"


def _normalized_scopes(value) -> tuple[str, ...]:
    """``api_keys.scopes`` as a tuple of non-empty strings (JSON column: list, str or null)."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(str(scope) for scope in value if scope)


@dataclass(frozen=True)
class ApiKeyGrant:
    """What the API key that authenticated this request was granted.

    Stashed on the loaded ``User`` like the project binding, by
    ``_validate_api_key``; ``None`` for a JWT.
    """

    key_id: uuid.UUID
    scopes: tuple[str, ...]
    expires_at: datetime | None

    @property
    def is_scoped(self) -> bool:
        return bool(self.scopes)

    def allows(self, scope: str) -> bool:
        """An unscoped (legacy) key allows everything; a scoped one only what it lists."""
        return not self.scopes or scope in self.scopes

    def allows_write(self) -> bool:
        """``project:write``, or ``project:admin`` which implies it (re-audit N32)."""
        return self.allows(PROJECT_WRITE_SCOPE) or self.allows(PROJECT_ADMIN_SCOPE)


#: Methods a scoped key without ``project:admin`` may still use on a
#: project-scoped route (QA-R4-1): reads.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _refuse_scoped_key_without_project_admin(user: User) -> None:
    """403 when the request's API key is scoped and lacks ``project:admin``.

    The one check behind every scope refusal outside streaming (QA-R3-11,
    QA-R4-1, QA-R4-2). A JWT (no grant) and a legacy key (empty scope list)
    pass: ``ApiKeyGrant.allows`` treats an empty list as full access.
    """
    grant = api_key_grant(user)
    if grant is not None and not grant.allows(PROJECT_ADMIN_SCOPE):
        # Counted like any other role shortfall: a leaked CI key probing the
        # administration surface is the burst an operator wants to see.
        _count_auth_failure("insufficient_role")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=PROJECT_ADMIN_SCOPE_DETAIL,
        )


def _is_write(request) -> bool:
    """Any method but GET/HEAD/OPTIONS. No method (a hand-built request) is a
    write: refused with a 403, not an AttributeError's 500."""
    method = getattr(request, "method", None)
    return not isinstance(method, str) or method.upper() not in _SAFE_METHODS


def _refuse_scoped_key_without_write_scope(user: User) -> None:
    """403 when the request's API key is scoped and holds neither
    ``project:write`` nor ``project:admin`` (re-audit N32)."""
    grant = api_key_grant(user)
    if grant is not None and not grant.allows_write():
        _count_auth_failure("insufficient_role")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=PROJECT_WRITE_SCOPE_DETAIL,
        )


def _refuse_scoped_key_write(request: Request, user: User, *, admin: bool = False) -> None:
    """The project-scoped guards' half of the rule: a write needs
    ``project:write``, or ``project:admin`` when ``admin`` (a guard at QA_LEAD
    and above)."""
    if not _is_write(request):
        return
    if admin:
        _refuse_scoped_key_without_project_admin(user)
    else:
        _refuse_scoped_key_without_write_scope(user)


_TAKES_SCOPED_KEY_WRITES_ATTR = "_testlookup_takes_scoped_key_writes"


def takes_scoped_key_writes(endpoint: Callable) -> Callable:
    """Mark a route handler that applies its own rules to a scoped key's writes.

    ``get_current_active_user`` refuses a scoped API key's non-safe request
    unless the key holds ``project:write`` (re-audit N32). A handler marked
    with this takes such a key anyway, because it already confines what the
    key can do: ``POST /api/v1/keys`` mints only a subset of the caller's
    scopes and expiry (a ``["stream:write"]`` CI key rotates itself), and
    ``DELETE /api/v1/keys/{key_id}`` lets a key without ``project:admin``
    revoke only itself. The set of marked handlers is pinned by
    ``tests/integration/test_scoped_key_writes_postgres.py``.
    """
    setattr(endpoint, _TAKES_SCOPED_KEY_WRITES_ATTR, True)
    return endpoint


def _route_takes_scoped_key_writes(request) -> bool:
    scope = getattr(request, "scope", None)
    endpoint = scope.get("endpoint") if isinstance(scope, dict) else None
    return getattr(endpoint, _TAKES_SCOPED_KEY_WRITES_ATTR, False) is True


# ── The role a write needs in the project it names ───────────────────────────
#
# A user has a role on the instance (``users.role``) and a role in each project
# they belong to (``project_members.role``). ``require_role(X)`` reads the
# first; the project guards used to check only that a membership row exists.
# So an instance QA lead who was added to one project as a viewer wrote to that
# project as a lead (security audit 2026-11-18).
#
# The rule: on a write, the LOWER of the two roles decides. A route's
# ``require_role`` minimum must also be held in the project the request names.
# An instance ADMIN passes. Reads, and routes with no ``require_role``, are
# unchanged.
#
# It is applied here, once, not route by route. ``get_current_active_user``
# reads the route's highest ``require_role`` minimum off the route's own
# dependency tree and records it on the request's user object; every project
# guard then holds the caller to it. Reading it from the route (not from
# ``require_role`` as it runs) makes the answer independent of the order in
# which FastAPI resolves a route's dependencies.

_MIN_ROLE_ATTR = "_testlookup_min_role"
#: The permission a ``require_role(..., permission=P)`` / ``require_permission(P)``
#: guard also accepts, and whether its handler checks conditional grants.
_PERMISSION_ATTR = "_testlookup_permission"
_CONDITIONAL_OK_ATTR = "_testlookup_conditional_ok"
_ROUTE_ROLE_FLOOR_ATTR = "_testlookup_route_role_floor"
_ROUTE_ROLE_REQUIREMENTS_ATTR = "_testlookup_route_role_requirements"
_PROJECT_ROLE_FLOOR_ATTR = "_testlookup_project_role_floor"
_PROJECT_ROLE_REQUIREMENTS_ATTR = "_testlookup_project_role_requirements"

#: One role guard on a route: (minimum rank, permission that also admits, conditional grants ok).
RoleRequirement = tuple[UserRole, Optional[Permission], bool]
_NOT_COMPUTED = object()


def _route_role_floor(request) -> UserRole | None:
    """The highest ``require_role`` minimum among the matched route's dependencies."""
    scope = getattr(request, "scope", None)
    route = scope.get("route") if isinstance(scope, dict) else None
    if route is None:
        return None
    cached = getattr(route, _ROUTE_ROLE_FLOOR_ATTR, _NOT_COMPUTED)
    if cached is not _NOT_COMPUTED:
        return cached if isinstance(cached, UserRole) else None
    floor_idx = -1
    seen: set[int] = set()
    pending = [getattr(route, "dependant", None)]
    while pending:
        dependant = pending.pop()
        if dependant is None or id(dependant) in seen:
            continue
        seen.add(id(dependant))
        role = getattr(getattr(dependant, "call", None), _MIN_ROLE_ATTR, None)
        if isinstance(role, UserRole):
            floor_idx = max(floor_idx, rank_index(role))
        pending.extend(getattr(dependant, "dependencies", None) or ())
    floor = LADDER[floor_idx] if floor_idx >= 0 else None
    try:
        setattr(route, _ROUTE_ROLE_FLOOR_ATTR, floor)
    except Exception:  # a route object that takes no attributes: recompute next time
        pass
    return floor


def _route_role_requirements(request) -> tuple[RoleRequirement, ...]:
    """Every role guard among the matched route's dependencies, as requirements.

    A route can carry more than one guard; with permissions each one is a
    separate (floor, permission) pair and the project check must hold the
    caller to all of them, not only to the highest floor.
    """
    scope = getattr(request, "scope", None)
    route = scope.get("route") if isinstance(scope, dict) else None
    if route is None:
        return ()
    cached = getattr(route, _ROUTE_ROLE_REQUIREMENTS_ATTR, _NOT_COMPUTED)
    if cached is not _NOT_COMPUTED:
        return cached if isinstance(cached, tuple) else ()
    found: list[RoleRequirement] = []
    seen: set[int] = set()
    pending = [getattr(route, "dependant", None)]
    while pending:
        dependant = pending.pop()
        if dependant is None or id(dependant) in seen:
            continue
        seen.add(id(dependant))
        call = getattr(dependant, "call", None)
        role = getattr(call, _MIN_ROLE_ATTR, None)
        if isinstance(role, UserRole):
            permission = getattr(call, _PERMISSION_ATTR, None)
            requirement = (
                role,
                permission if isinstance(permission, Permission) else None,
                getattr(call, _CONDITIONAL_OK_ATTR, False) is True,
            )
            if requirement not in found:
                found.append(requirement)
        pending.extend(getattr(dependant, "dependencies", None) or ())
    requirements = tuple(found)
    try:
        setattr(route, _ROUTE_ROLE_REQUIREMENTS_ATTR, requirements)
    except Exception:  # a route object that takes no attributes: recompute next time
        pass
    return requirements


def _bind_project_role_floor(user: User, request) -> User:
    """Record on the request's user the role its writes need in a project."""
    write = _is_write(request)
    floor = _route_role_floor(request) if write else None
    requirements = _route_role_requirements(request) if write else ()
    # Not guarded: if the minimum could not be recorded the project guards
    # would not apply it, so a failure here must fail the request, not pass.
    setattr(user, _PROJECT_ROLE_FLOOR_ATTR, floor)
    setattr(user, _PROJECT_ROLE_REQUIREMENTS_ATTR, requirements)
    return user


def _project_role_floor(user: User) -> UserRole | None:
    """The role this request needs in a project, or ``None`` for no extra check.

    ``None`` for a read, for a route with no ``require_role``, and for a user
    object that did not come through ``get_current_active_user`` (a row a
    service loaded, a test double).
    """
    value = getattr(user, _PROJECT_ROLE_FLOOR_ATTR, None)
    return value if isinstance(value, UserRole) else None


def _project_role_requirements(user: User) -> tuple[RoleRequirement, ...]:
    """The role guards this write must also pass in a project (``()`` for none)."""
    value = getattr(user, _PROJECT_ROLE_REQUIREMENTS_ATTR, ())
    return value if isinstance(value, tuple) else ()


def _names_a_permission(requirements: Sequence[RoleRequirement]) -> bool:
    return any(permission is not None for _, permission, _ in requirements)


def _is_instance_admin(user: User) -> bool:
    try:
        return _normalize_user_role(user.role) == UserRole.ADMIN
    except ValueError:
        return False


def _role_at_least(role: object, floor: UserRole) -> bool:
    try:
        normalized = _normalize_user_role(role if isinstance(role, UserRole) else str(role))
        return rank_index(normalized) >= rank_index(floor)
    except ValueError:
        return False


def _project_role_refusal(floor: UserRole) -> HTTPException:
    _count_auth_failure("insufficient_role")
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            f"Requires at least {floor.value} role for this project. Your role in this "
            "project is lower; ask a project QA lead or an administrator to raise it."
        ),
    )


def _permission_refusal(permission: Permission, *, in_project: bool) -> HTTPException:
    _count_auth_failure("insufficient_role")
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=permission_refusal_detail(permission, in_project=in_project),
    )


def _instance_holds(user: User, permission: Permission, *, allow_conditional: bool = False) -> bool:
    """Whether the caller's instance roles (primary + extra) grant ``permission``.

    An AI agent answers from its grants in its key's project, never from its role (E01-S04).
    """
    if is_agent(user):
        return granted(agent_instance_grants(user), permission, allow_conditional=allow_conditional)
    try:
        roles = user_roles(user)
    except ValueError:
        return False
    return has_permission(roles, permission, allow_conditional=allow_conditional)


def _requirements_refusal(
    user: User,
    member_role: UserRole | str,
    member_additional: object,
    requirements: Sequence[RoleRequirement],
    *,
    project_id: uuid.UUID | None = None,
) -> HTTPException | None:
    """Hold a member to every role guard of a write; ``None`` when they pass.

    A guard passes on the membership's rank (the rule before permissions) or
    on its permission, held in BOTH the caller's instance roles and project
    roles (the intersection: "the lower of the two decides"). An AI agent's
    permissions are its write grants in ``project_id`` (E01-S04).
    """
    grants = None
    if is_agent(user):
        member_role = UserRole.AGENT
        grants = dict(agent_project_grants(user, project_id, is_write=True))
    for min_role, permission, conditional_ok in requirements:
        if _role_at_least(member_role, min_role):
            continue
        if permission is not None:
            if grants is None:
                try:
                    grants = effective_grants(
                        user_roles(user), assigned_roles(member_role, member_additional), is_write=True
                    )
                except ValueError:
                    grants = {}
            if granted(grants, permission, allow_conditional=conditional_ok):
                continue
            return _permission_refusal(permission, in_project=True)
        return _project_role_refusal(min_role)
    return None


async def enforce_project_role_floor(db: AsyncSession, user: User, project_id: uuid.UUID | None) -> None:
    """403 when this request is a write whose route minimum the caller does not
    hold in ``project_id``. A caller with no membership row is left to the
    calling guard, which already answers for that in its own words."""
    floor = _project_role_floor(user)
    if floor is None or project_id is None or _is_instance_admin(user):
        return
    from app.models.postgres import ProjectMember

    requirements = _project_role_requirements(user)
    if _names_a_permission(requirements):
        row = (
            await db.execute(
                select(ProjectMember.role, ProjectMember.additional_roles).where(
                    ProjectMember.user_id == user.id,
                    ProjectMember.project_id == project_id,
                )
            )
        ).one_or_none()
        if row is None:
            return
        refusal = _requirements_refusal(user, row[0], row[1], requirements, project_id=project_id)
        if refusal is not None:
            raise refusal
        return

    result = await db.execute(
        select(ProjectMember.role).where(
            ProjectMember.user_id == user.id,
            ProjectMember.project_id == project_id,
        )
    )
    role = result.scalar_one_or_none()
    if role is None:
        return
    if not _role_at_least(role, floor):
        raise _project_role_refusal(floor)


async def holds_role_for_project_write(
    db: AsyncSession,
    user: User,
    project_id: uuid.UUID | None,
    min_role: UserRole,
    permission: Permission | None = None,
) -> bool:
    """Whether ``user`` holds ``min_role`` on the instance AND in ``project_id``.

    For a handler whose minimum depends on the request body, so it cannot be a
    ``require_role`` dependency (a strategy edit needs TESTER, but changing its
    status needs QA_LEAD). Same rule as the guards apply: the lower of the two
    roles decides, and an instance ADMIN passes. A key with a scope list needs
    ``project:admin`` at QA_LEAD and above, as on a ``require_role`` route.

    ``permission`` also admits a caller below ``min_role`` who holds it, on the
    instance and in the project (as ``require_role(..., permission=...)``).
    """
    if permission is not None and permission.legacy_min_rank != min_role:
        raise ValueError(f"{permission.value} belongs to {permission.legacy_min_rank.value}, not {min_role.value}")
    if not _role_at_least(user.role, min_role) and not (
        permission is not None and _instance_holds(user, permission)
    ):
        return False
    if rank_index(min_role) >= rank_index(UserRole.QA_LEAD):
        grant = api_key_grant(user)
        if grant is not None and not grant.allows(PROJECT_ADMIN_SCOPE):
            return False
    if _is_instance_admin(user):
        return True
    if project_id is None:
        return False
    from app.models.postgres import ProjectMember

    if permission is not None:
        row = (
            await db.execute(
                select(ProjectMember.role, ProjectMember.additional_roles).where(
                    ProjectMember.user_id == user.id,
                    ProjectMember.project_id == project_id,
                )
            )
        ).one_or_none()
        return row is not None and _requirements_refusal(
            user, row[0], row[1], ((min_role, permission, False),), project_id=project_id
        ) is None
    role = (
        await db.execute(
            select(ProjectMember.role).where(
                ProjectMember.user_id == user.id,
                ProjectMember.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    return role is not None and _role_at_least(role, min_role)


async def _project_ids_with_role(db: AsyncSession, user: User, floor: UserRole) -> set[uuid.UUID]:
    """The caller's projects in which their membership role is at least ``floor``."""
    from app.models.postgres import ProjectMember

    # Every role whose rank reaches the floor: job roles count as VIEWER.
    roles = [role.value for role in UserRole if rank_index(role) >= rank_index(floor)]
    result = await db.execute(
        select(ProjectMember.project_id).where(
            ProjectMember.user_id == user.id,
            ProjectMember.role.in_(roles),
        )
    )
    return {row[0] for row in result.all()}


async def _project_ids_meeting(
    db: AsyncSession, user: User, requirements: Sequence[RoleRequirement]
) -> set[uuid.UUID]:
    """The caller's projects in which they pass every role guard of this write."""
    from app.models.postgres import ProjectMember

    result = await db.execute(
        select(ProjectMember.project_id, ProjectMember.role, ProjectMember.additional_roles).where(
            ProjectMember.user_id == user.id,
        )
    )
    return {
        row[0]
        for row in result.all()
        if _requirements_refusal(user, row[1], row[2], requirements, project_id=row[0]) is None
    }


async def _project_ids_for_write(db: AsyncSession, user: User, floor: UserRole) -> set[uuid.UUID]:
    """Projects this write may reach: by rank, or by the permissions its guards name."""
    requirements = _project_role_requirements(user)
    if _names_a_permission(requirements):
        return await _project_ids_meeting(db, user, requirements)
    return await _project_ids_with_role(db, user, floor)


def _bind_api_key_grant(user: User, grant: ApiKeyGrant | None) -> User:
    setattr(user, _API_KEY_GRANT_ATTR, grant)
    return user


def api_key_grant(user: User) -> ApiKeyGrant | None:
    """The authenticating API key's scopes and expiry, or ``None`` (a JWT, or a
    ``User`` that did not come from an auth dependency)."""
    value = getattr(user, _API_KEY_GRANT_ATTR, None)
    return value if isinstance(value, ApiKeyGrant) else None


def _enforce_api_key_project_binding(
    user: User,
    project_id: uuid.UUID | None,
    *,
    detail: str = "This API key is restricted to a different project",
) -> None:
    """403 when a project-bound API key reaches outside its own project.

    An unbound caller (a JWT, or a user-scoped key) is never refused here: role
    and membership are other checks' business. ``project_id=None`` names
    something that belongs to no single project (the system-default release
    policy, a chat session filed under no project, an unbound API key); a
    bound key is refused that too, since it is outside the one project the key
    names.
    """
    bound_project_id = _api_key_bound_project(user)
    if bound_project_id is not None and bound_project_id != project_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=detail)


def _count_auth_failure(reason: str) -> None:
    """Best-effort ``auth_failures_total`` increment. Never raises.

    The counter declared four reasons -- expired_token, invalid_token,
    insufficient_role, inactive_user -- and emitted none of them: its only call
    site was token_revocation._count, which emits two entirely different
    labels. Every dashboard or alert written against the documented vocabulary
    therefore matched zero series, permanently, while the rejections an
    operator most wants to see (a spike of expired tokens after a deploy, a
    burst of insufficient_role probing) were never counted at all.

    Mirrors token_revocation._count: telemetry must never break auth.
    """
    try:
        from app.core.metrics import auth_failures_total

        auth_failures_total.labels(reason=reason).inc()
    except Exception:  # noqa: BLE001 -- telemetry is not load-bearing
        pass


async def get_current_user(
    db: AsyncSession = Depends(get_db),
    token: str = Depends(oauth2_scheme),
) -> User:
    """Validate JWT access token and return the matching User row.

    In addition to signature/exp validation, this also consults the token
    revocation store so explicit logouts and password changes actually
    invalidate existing tokens before their natural expiry. See
    ``app/core/token_revocation.py`` for the revocation scopes.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = decode_token(token)
        user_id: str | None = payload.get("sub")
        if user_id is None:
            _count_auth_failure("invalid_token")
            raise credentials_exception
        if payload.get("type") != "access":
            _count_auth_failure("invalid_token")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token type — use an access token",
                headers={"WWW-Authenticate": "Bearer"},
            )
    except ExpiredSignatureError:
        # Caught before the generic JWTError below (it is a subclass): an
        # expired token is the ordinary end of a session, and telling it
        # apart from a malformed or forged one is the whole reason the
        # counter is labelled. Folding both into invalid_token would hide a
        # credential attack inside everyday expiry traffic.
        _count_auth_failure("expired_token")
        raise credentials_exception
    except JWTError:
        _count_auth_failure("invalid_token")
        raise credentials_exception

    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        _count_auth_failure("invalid_token")
        raise credentials_exception

    # Revocation checks. Fail-CLOSED when the revocation store is unreachable:
    # "we cannot verify whether this token was revoked" is not "it wasn't".
    # The answer is 503, not 401 — the credentials may be perfectly good; it is
    # the server that cannot check them, and a 401 would put the SPA in a
    # re-login loop that cannot succeed. See token_revocation.py for the
    # availability trade-off and the AUTH_REVOCATION_FAIL_OPEN escape hatch.
    from app.core.token_revocation import (
        RevocationUnavailable,
        is_jti_revoked,
        is_token_before_cutoff,
        unavailable_detail,
    )
    jti = payload.get("jti")
    iat = payload.get("iat")
    iat_value: Optional[float] = None
    if isinstance(iat, (int, float)):
        iat_value = float(iat)
    try:
        if jti and await is_jti_revoked(str(jti)):
            _count_auth_failure("invalid_token")
            raise credentials_exception
        if await is_token_before_cutoff(uid, iat_value):
            _count_auth_failure("invalid_token")
            raise credentials_exception
    except RevocationUnavailable as exc:
        # Name what failed: "revocation store unavailable" sent the 2026-10-13
        # investigation to Redis when the worker had simply run out of
        # database connections.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=unavailable_detail(exc),
            headers={"Retry-After": "5"},
        )

    result = await db.execute(select(User).where(User.id == uid))
    user = result.scalar_one_or_none()

    if user is None:
        # A well-formed token for a user row that no longer exists.
        _count_auth_failure("inactive_user")
        raise credentials_exception
    if is_agent(user):
        # An AI agent never holds a session token (E01-S03): every sign-in path refuses it, so a token
        # naming one was minted some other way. Refuse it like any unusable credential.
        _count_auth_failure("invalid_token")
        raise credentials_exception

    return _bind_api_key_grant(
        _bind_credential_kind(_bind_api_key_project(user, None), CREDENTIAL_KIND_JWT), None
    )


# ── CLI-5: Dual auth (JWT OR API Key) ────────────────────────────────────────


@dataclass
class ApiKeyContext:
    """Internal result of API key validation — carries project scope."""
    user: User
    project_id: uuid.UUID | None  # None for user-scoped keys


async def _refuse_unusable_agent_key(db: AsyncSession, user: User, api_key: ApiKey) -> None:
    """401 (one generic message) unless an AI agent's key may be used right now (E01-S03).

    The feature is on (``agent_principals``, the kill switch), the agent has not
    expired, its sponsor is active, and the key is what agent keys always are:
    bound to a project, scoped, expiring.
    """
    from app.services import feature_flags

    usable = (
        api_key.project_id is not None
        and bool(_normalized_scopes(api_key.scopes))
        and api_key.expires_at is not None
        and not agent_has_expired(user)
    )
    if usable:
        sponsor = await db.get(User, user.sponsor_user_id) if user.sponsor_user_id else None
        usable = sponsor_is_usable(sponsor)
    if usable:
        usable = await feature_flags.is_enabled(AGENT_PRINCIPALS_FLAG, db=db, project_id=api_key.project_id)
    if not usable:
        _count_auth_failure("invalid_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=AGENT_CREDENTIAL_REFUSED)


async def _validate_api_key(db: AsyncSession, raw_key: str) -> ApiKeyContext:
    """Validate an API key from the X-API-Key header and return context."""
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    result = await db.execute(
        select(ApiKey).where(ApiKey.key_hash == key_hash)
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        _count_auth_failure("invalid_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    if not api_key.is_active:
        _count_auth_failure("inactive_user")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="API key is inactive")
    if api_key.expires_at and api_key.expires_at < datetime.now(timezone.utc):
        _count_auth_failure("expired_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="API key has expired")

    # Load the owning user
    user_result = await db.execute(select(User).where(User.id == api_key.user_id))
    user = user_result.scalar_one_or_none()
    if not user or not user.is_active:
        _count_auth_failure("inactive_user")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="API key owner account is inactive")
    if is_agent(user):
        await _refuse_unusable_agent_key(db, user, api_key)
        bind_agent_scope(user, await load_agent_scope(db, user, api_key.project_id))

    # Touch last_used_at on the injected session WITHOUT committing here —
    # the auth dependency does not own this transaction. The request's get_db
    # dependency commits on success, so the timestamp persists with the
    # handler's own work instead of prematurely ending its transaction.
    api_key.last_used_at = datetime.now(timezone.utc)

    bound = _bind_credential_kind(
        _bind_api_key_project(user, api_key.project_id), CREDENTIAL_KIND_API_KEY
    )
    _bind_api_key_grant(
        bound,
        ApiKeyGrant(
            key_id=api_key.id,
            scopes=_normalized_scopes(api_key.scopes),
            expires_at=api_key.expires_at,
        ),
    )
    return ApiKeyContext(user=bound, project_id=api_key.project_id)


async def _bearer_user_or_fall_through(
    db: AsyncSession, bearer_token: str
) -> Optional[User]:
    """Resolve a bearer token, or return ``None`` to try the API-key path.

    **Only a 401 falls through.** ``get_current_user`` raises exactly three
    kinds of ``HTTPException`` (see its body):

      * **401** — signature/exp invalid, missing or unparseable ``sub``,
        non-``access`` token type, jti on the revocation denylist, ``iat``
        before the user's cutoff, or the user row is gone. All of these mean
        "this bearer token is not a usable credential", so trying the
        ``X-API-Key`` header instead is the right move — that fall-through is
        what lets a CLI send both headers and still authenticate.
      * **503** — the revocation store is unreachable, so we *cannot tell*
        whether the token was revoked. The credentials may be perfectly
        good; it is the server that cannot check them.

    Swallowing that 503 and re-raising the generic 401 below was a real
    defect: every authenticated route resolves through this dependency
    (``bootstrap.register_routers`` injects it router-wide), so a Redis
    outage arrived at the SPA as 401-everywhere, which logs the user out and
    burns a refresh — precisely the re-login loop that fail-closed revocation
    was designed to avoid (``core/token_revocation.py``). It must propagate
    unchanged, ``Retry-After`` header and all.

    Anything that is not 401 propagates, not just 503: a future 429 or 5xx
    from this path would carry the same "not a credential problem" meaning,
    and a 403 (should one ever be raised here) means "authenticated but not
    allowed" — never "try another credential". Non-``HTTPException`` errors
    (e.g. a DB failure) were never caught here and still are not.
    """
    try:
        return await get_current_user(db=db, token=bearer_token)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_401_UNAUTHORIZED:
            raise
        return None


async def get_current_user_or_api_key(
    db: AsyncSession = Depends(get_db),
    bearer_token: Optional[str] = Depends(oauth2_scheme_optional),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> User:
    """Authenticate via JWT Bearer token OR X-API-Key header.

    Tries JWT first (if Authorization header present), falls back to API key
    when — and only when — the bearer token fails with a 401. Raises 401 if
    neither credential is provided or valid.
    Returns User only (backward-compatible). Use ``get_api_key_context`` when
    you need the bound project_id, or ``credential_kind(user)`` when you need
    to know which credential authenticated the request.
    """
    # Try JWT first
    if bearer_token:
        user = await _bearer_user_or_fall_through(db, bearer_token)
        if user is not None:
            return user

    # Try API key
    if x_api_key:
        ctx = await _validate_api_key(db, x_api_key)
        return ctx.user

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required — provide Authorization Bearer token or X-API-Key header",
        headers={"WWW-Authenticate": "Bearer"},
    )


#: What a session on a temporary password may still reach: who am I, the
#: password changes, and signing out. Everything else answers 403
#: ``password_change_required`` until the password is changed.
PASSWORD_CHANGE_PATHS = frozenset({
    "/api/v1/auth/me",
    "/api/v1/auth/first-time-reset",
    "/api/v1/auth/change-password",
    "/api/v1/auth/logout",
})

PASSWORD_CHANGE_REQUIRED = {
    "code": "password_change_required",
    "message": "This account is on a temporary password. Change it to continue.",
}


def refuse_until_password_changed(user: User, path: str | None) -> None:
    """403 for a JWT session whose account must change its password.

    ``must_change_password`` was only a prompt on the login response and a
    redirect in the browser; the API served the token normally, so a user on
    an initial or admin-reset password could skip the change by calling the
    API (reference K3s install sweep, 2026-10-10). API keys are not refused: they are
    separate long-lived credentials for automation, and an admin resetting a
    person's password must not silently break their pipelines.
    """
    if not getattr(user, "must_change_password", False):
        return
    if credential_kind(user) != CREDENTIAL_KIND_JWT:
        return
    if path is not None and path in PASSWORD_CHANGE_PATHS:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PASSWORD_CHANGE_REQUIRED)


async def get_current_active_user(
    request: Request,
    current_user: User = Depends(get_current_user_or_api_key),
) -> User:
    """Return the current user from JWT or API key, raising 403 if disabled.

    **A scoped API key writes only with ``project:write`` (re-audit N32).**
    Scopes were enforced only by ``require_role`` at QA_LEAD+ and by the
    project guards' writes, so a ``["stream:write"]`` CI key still wrote
    through every route gated at QA_ENGINEER or merely signed in (suites,
    saved views, triage, feedback, notification preferences, AI generation)
    with its owner's role. Every role and project guard resolves through this
    dependency, so the rule lives here: a key with a NON-EMPTY scope list on
    any method but GET/HEAD/OPTIONS needs ``project:write`` or
    ``project:admin``, unless the handler is marked
    :func:`takes_scoped_key_writes`. A legacy key (empty list) and a JWT pass
    as before. The API-key ingest routes (``/api/v1/stream/*``,
    ``/api/v1/ingest*``, ``/ws/events``) authenticate through their own
    dependencies and never reach this one.
    """
    if not current_user.is_active:
        _count_auth_failure("inactive_user")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account",
        )
    refuse_until_password_changed(current_user, routed_path(request))
    if is_agent(current_user):
        bind_agent_request_mode(current_user, is_write=_is_write(request))
    if _is_write(request) and not _route_takes_scoped_key_writes(request):
        _refuse_scoped_key_without_write_scope(current_user)
    # A write also needs the route's role in the project it names; the project
    # guards read this (see "The role a write needs in the project it names").
    _bind_project_role_floor(current_user, request)
    return current_user


@dataclass
class StreamingApiKeyContext:
    """Context for the API-key-only streaming ingest endpoint.

    Distinct from ``ApiKeyContext`` because streaming has stricter requirements:
    project-scoped key + ``stream:write`` scope. Carries the api_key id/name so
    the server can label auto-created live sessions with a recognisable client.
    """
    user: User
    project_id: uuid.UUID
    api_key_id: uuid.UUID
    api_key_name: str


_STREAM_WRITE_SCOPE = STREAM_WRITE_SCOPE


async def get_streaming_api_key_context(
    db: AsyncSession = Depends(get_db),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> StreamingApiKeyContext:
    """Authenticate the streaming ingest endpoint using an API key only.

    Enforces three rules beyond the standard ``_validate_api_key`` checks:
      1. JWT auth is **not** accepted — streaming is API-key only so the same
         key can be safely embedded in CI configuration.
      2. The API key must be project-scoped — the server derives ``project_id``
         from the key, so the client never sends it.
      3. The API key must declare the ``stream:write`` scope. Legacy keys with
         an empty/null scopes list are treated as full-access (backwards
         compatible with keys minted before scope enforcement landed).
    """
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Streaming requires an X-API-Key header",
        )

    key_hash = hashlib.sha256(x_api_key.encode()).hexdigest()
    api_key = (
        await db.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
    ).scalar_one_or_none()
    if not api_key:
        _count_auth_failure("invalid_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    if not api_key.is_active:
        _count_auth_failure("inactive_user")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="API key is inactive")
    if api_key.expires_at and api_key.expires_at < datetime.now(timezone.utc):
        _count_auth_failure("expired_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="API key has expired")
    if api_key.project_id is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="Streaming requires a project-scoped API key. Re-issue the key with a project binding.",
        )

    scopes = api_key.scopes or []
    if scopes and _STREAM_WRITE_SCOPE not in scopes:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=f"API key lacks the {_STREAM_WRITE_SCOPE!r} scope",
        )

    user = (
        await db.execute(select(User).where(User.id == api_key.user_id))
    ).scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="API key owner account is inactive",
        )
    if is_agent(user):
        await _refuse_unusable_agent_key(db, user, api_key)
        bind_agent_scope(user, await load_agent_scope(db, user, api_key.project_id))

    # See _validate_api_key: touch the timestamp but let get_db own the commit.
    api_key.last_used_at = datetime.now(timezone.utc)

    # Record the credential kind only. Deliberately NOT _bind_api_key_project:
    # this path has never bound the project onto the user object (it returns
    # project_id on the context instead), and binding it here would silently
    # change how the project-scoped guards treat a streaming request.
    _bind_credential_kind(user, CREDENTIAL_KIND_API_KEY)

    return StreamingApiKeyContext(
        user=user,
        project_id=api_key.project_id,
        api_key_id=api_key.id,
        api_key_name=api_key.name,
    )


async def get_api_key_context(
    db: AsyncSession = Depends(get_db),
    bearer_token: Optional[str] = Depends(oauth2_scheme_optional),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
) -> tuple[User, uuid.UUID | None]:
    """Authenticate via JWT or API key and return (user, bound_project_id).

    Returns:
        (user, None) for JWT auth or user-scoped API key.
        (user, project_uuid) for project-scoped API key.

    Callers must enforce the project_id constraint when non-None.

    Fall-through to the API key happens only for a 401 from the bearer path —
    see ``_bearer_user_or_fall_through`` for why 503 must not be laundered
    into 401 here.
    """
    if bearer_token:
        user = await _bearer_user_or_fall_through(db, bearer_token)
        if user is not None:
            # The API-key branch refuses a deactivated owner; the bearer branch
            # did not, so a deactivated user's unexpired JWT (up to 12 h) kept
            # ingesting and opening live runs (E2E 2026-10-10).
            if not user.is_active:
                _count_auth_failure("inactive_user")
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Inactive user account",
                )
            # Ingest and live runs are never on the password-change list.
            refuse_until_password_changed(user, None)
            return user, None

    if x_api_key:
        ctx = await _validate_api_key(db, x_api_key)
        return ctx.user, ctx.project_id

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required — provide Authorization Bearer token or X-API-Key header",
        headers={"WWW-Authenticate": "Bearer"},
    )


#: What a project-bound API key is told by an ADMIN route that has not opted in
#: -- ``require_role(UserRole.ADMIN)`` and ``require_instance_admin()``, which
#: are now the same check.
PROJECT_KEY_NOT_INSTANCE_ADMIN_DETAIL = (
    "This API key is bound to one project; this endpoint spans every project "
    "and needs an instance administrator"
)


def require_role(
    min_role: UserRole,
    *,
    allow_project_key: bool = False,
    permission: Permission | None = None,
    conditions_checked_in_handler: bool = False,
) -> Callable:
    """
    Return a FastAPI dependency that enforces a minimum role level.

    Usage:
        @router.post("", dependencies=[Depends(require_role(UserRole.QA_LEAD))])
        # or
        current_user: User = Depends(require_role(UserRole.QA_ENGINEER))

    **ADMIN is closed to a project-bound API key unless the route opts in
    (re-audit N20).** The role compared here is the key OWNER's, and only an
    ADMIN can bind a key to a project, so nearly every project-bound key is an
    ADMIN credential: a CI pipeline's. With the role alone deciding, a key
    leaked from one team's pipeline could create an instance administrator
    (``POST /api/v1/users``) and, logged in as it, read and write every
    tenant. So ``require_role(UserRole.ADMIN)`` refuses, with 403, a request
    whose user carries an API-key project binding: the attribute
    ``_bind_api_key_project`` sets, which ``require_instance_admin`` already
    checked. A JWT and a user-scoped key carry no binding and pass as before.

    ``allow_project_key=True`` lets such a key back in. Pass it only where the
    route itself confines the key to its own project (a
    ``require_project_access()`` / ``require_run_access()`` /
    ``require_release_access()`` guard on the path id, ``resolve_project_scope``
    on the resource's project, or an explicit
    ``_enforce_api_key_project_binding``), and list the route in the reviewed
    allow-list of ``tests/regression/test_admin_routes_refuse_project_keys.py``,
    which fails until you do.

    **QA_LEAD is closed to a project-bound key the same way (re-audit N26).**
    A bound key's owner is almost always an ADMIN, so it passed every
    ``require_role(UserRole.QA_LEAD)`` route, and many of those span every
    project: the user directory, ``POST /api/v1/projects``, the training
    export, the instance settings reads, integration probes, AI-eval. A route
    at QA_LEAD that confines the key to its own project opts in with
    ``allow_project_key=True`` and is listed in the same allow-list; one that
    does not is refused without anyone having to remember a flag.

    Below QA_LEAD nothing changes. Those roles never refused a bound key, so
    the flag would mean nothing there, and passing it is a ``ValueError``.

    **QA_LEAD and above also need the key's scopes to allow it (QA-R3-11,
    QA-R4-1, QA-R4-2).** A key with a non-empty scope list gets 403 unless the
    list holds :data:`PROJECT_ADMIN_SCOPE` (``project:admin``), bound or not,
    opted in or not. The check used to run only on opted-in routes, so an
    unbound ``["stream:write"]`` key of an ADMIN created instance
    administrators through plain ``require_role(UserRole.ADMIN)``, and a bound
    one administered its project through ``require_role(UserRole.QA_LEAD)``.
    A legacy key with an empty list stays full-access, and a JWT has no scopes
    at all. Below QA_LEAD the scopes are not read here; the project-scoped
    guards refuse such a key's writes (see ``_refuse_scoped_key_write``).

    **``permission`` admits the roles that are not rungs (enterprise roles
    E00).** A caller below ``min_role`` passes when their roles grant
    ``permission``; ``permission.legacy_min_rank`` must equal ``min_role``, so
    for the five ladder roles nothing changes. Prefer ``require_permission(P)``,
    which picks ``min_role`` for you. A conditional grant (for example a
    DEVELOPER's "failures I own") counts only with
    ``conditions_checked_in_handler=True``, and the handler then owes a
    ``permissions.check_condition`` on the resource. Key and scope rules are
    computed from ``min_role`` as before.
    """
    if min_role not in LADDER:
        raise ValueError(f"require_role takes a rank ({', '.join(r.value for r in LADDER)}), not {min_role!r}")
    if permission is not None and permission.legacy_min_rank != min_role:
        raise ValueError(
            f"{permission.value} belongs to {permission.legacy_min_rank.value}, not {min_role.value}: "
            "use require_permission() so the floor cannot drift"
        )
    min_idx = rank_index(min_role)
    at_least_qa_lead = min_idx >= rank_index(UserRole.QA_LEAD)
    if allow_project_key and not at_least_qa_lead:
        raise ValueError(
            "allow_project_key applies only to require_role(UserRole.QA_LEAD) and "
            f"UserRole.ADMIN; {min_role.value} never refuses a project-bound API key"
        )
    refuse_project_key = at_least_qa_lead and not allow_project_key
    refuse_scoped_key = at_least_qa_lead

    async def _check(
        current_user: User = Depends(get_current_active_user),
    ) -> User:
        try:
            user_idx = rank_index(_normalize_user_role(current_user.role))
        except ValueError:
            _count_auth_failure("insufficient_role")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        if user_idx < min_idx:
            if permission is not None:
                if not _instance_holds(
                    current_user, permission, allow_conditional=conditions_checked_in_handler
                ):
                    raise _permission_refusal(permission, in_project=False)
            else:
                _count_auth_failure("insufficient_role")
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Requires at least {min_role.value} role",
                )
        if refuse_project_key and _api_key_bound_project(current_user) is not None:
            # Counted like any other role shortfall: a leaked CI key probing
            # the admin surface is exactly the burst an operator wants to see.
            _count_auth_failure("insufficient_role")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=PROJECT_KEY_NOT_INSTANCE_ADMIN_DETAIL,
            )
        if refuse_scoped_key:
            _refuse_scoped_key_without_project_admin(current_user)
        return current_user

    # Read by ``_route_role_floor``: on a write the project guards hold the
    # caller to this role in the project the request names as well.
    setattr(_check, _MIN_ROLE_ATTR, min_role)
    setattr(_check, _PERMISSION_ATTR, permission)
    setattr(_check, _CONDITIONAL_OK_ATTR, conditions_checked_in_handler)
    return _check


def require_permission(
    permission: Permission,
    *,
    conditions_checked_in_handler: bool = False,
) -> Callable:
    """A ``require_role`` guard whose floor comes from the permission catalogue.

    ``require_permission(Permission.RELEASE_WRITE)`` is
    ``require_role(UserRole.QA_LEAD, permission=Permission.RELEASE_WRITE)``:
    the five ladder roles are answered by rank exactly as before, and the job
    roles that hold the permission are admitted too. The returned dependency
    IS a ``require_role`` closure, so the role-floor snapshot
    (``tests/test_security_role_floor.py``), the per-role access matrix and the
    write-route checks read it unchanged.

    It takes no ``allow_project_key``: a route that lets a project-bound key in
    keeps ``require_role(UserRole.X, allow_project_key=True, permission=P)``,
    the form the opt-in review ratchet
    (``tests/regression/test_admin_routes_refuse_project_keys.py``) reads, and
    ``require_role`` refuses a ``P`` whose floor is not ``X``.
    """
    return require_role(
        permission.legacy_min_rank,
        permission=permission,
        conditions_checked_in_handler=conditions_checked_in_handler,
    )


INGEST_MIN_ROLE = UserRole.QA_ENGINEER


def ensure_ingest_role(user: User) -> None:
    """Writing test results needs QA_ENGINEER, whatever the credential.

    The ingest and live-session routes authenticate with
    ``get_api_key_context`` (JWT or API key) and checked project membership
    only, so a VIEWER or TESTER member posted results, attached them to a
    release, merged them into a CI run sharing the build number, and closed
    other members' live runs (E2E 2026-10-10). The UI has always reserved
    Upload for QA_ENGINEER, and only QA_ENGINEER+ may create an API key, so a
    CI key -- its owner's role -- passes unchanged.
    """
    try:
        idx = rank_index(_normalize_user_role(user.role))
    except ValueError:
        idx = -1
    if idx < rank_index(INGEST_MIN_ROLE):
        _count_auth_failure("insufficient_role")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires at least {INGEST_MIN_ROLE.value} role to submit test results",
        )
    ensure_ingest_scope(user)


#: What a caller whose role in the project is too low is told by an ingest route.
INGEST_PROJECT_ROLE_DETAIL = (
    f"Requires at least {INGEST_MIN_ROLE.value} role in this project to submit test results"
)


async def ensure_ingest_role_in_project(db: AsyncSession, user: User, project_id: uuid.UUID | None) -> None:
    """Submitting results into ``project_id`` needs the ingest role THERE too.

    ``ensure_ingest_role`` reads the instance role only, and the ingest routes carry no ``require_role``
    dependency for the per-project floor to be derived from, so their project check was membership alone: an
    instance QA_ENGINEER who is a VIEWER in a project could upload results into it. The rule everywhere else
    is that the lower of the two roles decides (``holds_role_for_project_write``); it is applied here once the
    route knows the project. An instance ADMIN passes, as does an ADMIN's project-bound CI key.
    """
    ensure_ingest_role(user)
    if not await holds_role_for_project_write(db, user, project_id, INGEST_MIN_ROLE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=INGEST_PROJECT_ROLE_DETAIL)


#: What a scoped key that holds no write scope is told by an ingest route.
INGEST_SCOPE_REQUIRED_DETAIL = (
    f"This API key cannot submit test results: it holds none of the scopes {STREAM_WRITE_SCOPE!r}, "
    f"{PROJECT_WRITE_SCOPE!r} or {PROJECT_ADMIN_SCOPE!r}. Mint a key with {STREAM_WRITE_SCOPE!r} for a pipeline."
)


def ensure_ingest_scope(user: User) -> None:
    """Submitting results is a write: a scoped key needs a scope that grants one.

    The ingest routes authenticate with ``get_api_key_context``, which never reads the key's scopes; the write
    rule lives in ``get_current_active_user``, which they do not resolve (a ``stream:write`` pipeline key must
    keep working here). So a key minted as ``project:read`` -- "read only: any write is refused" -- uploaded
    runs all the same. A scoped key is now accepted here only with ``stream:write``, ``project:write`` or
    ``project:admin``. A session and an unscoped (legacy) key are unaffected.
    """
    grant = api_key_grant(user)
    if grant is None or not grant.is_scoped:
        return
    if grant.allows(STREAM_WRITE_SCOPE) or grant.allows_write():
        return
    # Not counted in auth_failures_total: its reason vocabulary is fixed, and the other scope refusals
    # (the streaming dependency, the scoped-key write rule) are not counted there either.
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=INGEST_SCOPE_REQUIRED_DETAIL)


def require_development_environment() -> None:
    """404 "Not found" unless ``APP_ENV`` is ``development``.

    The gate for routes that write synthetic data and have no job in a real
    installation: the dev seed router and the debug router. Staging and
    production answer 404, the same as a route that does not exist. The seed
    handlers call it first thing (after authentication). The debug router
    mounts it as its first dependency, so there it answers before
    authentication, and a caller without a token learns nothing either.
    """
    if not settings.is_development:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def require_instance_admin() -> Callable:
    """ADMIN, and not through an API key bound to one project.

    Added for the admin-maintenance router (re-audit M2, QA), whose data and
    effects span every tenant. Since re-audit N20 that is what
    ``require_role(UserRole.ADMIN)`` means by default, so this is a named alias
    for it: the spelling for a route that must never opt in with
    ``allow_project_key=True``. The maintenance router's AST test pins it.
    """
    return require_role(UserRole.ADMIN)


def require_project_role(
    min_role: UserRole,
    *,
    permission: Permission | None = None,
    conditions_checked_in_handler: bool = False,
) -> Callable:
    """
    Dependency that checks project-level role from project_members table,
    falling back to the user's global role when no project membership exists.

    The project_id is read from path params. If no project_id in path,
    falls back to global role check.

    ``permission`` admits a caller below ``min_role`` whose roles grant it: on
    a read the project roles, on a write the instance and project roles
    together (the intersection), with no membership the instance roles.
    """
    from app.models.postgres import ProjectMember  # local import to avoid circular

    if min_role not in LADDER:
        raise ValueError(f"require_project_role takes a rank, not {min_role!r}")
    if permission is not None and permission.legacy_min_rank != min_role:
        raise ValueError(f"{permission.value} belongs to {permission.legacy_min_rank.value}, not {min_role.value}")
    min_idx = rank_index(min_role)

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> User:
        # At QA_LEAD and above a write administers the project: project:admin.
        _refuse_scoped_key_write(
            request, current_user, admin=min_idx >= rank_index(UserRole.QA_LEAD)
        )
        membership = None
        project_id_str = request.path_params.get("project_id")
        if project_id_str:
            try:
                project_uuid = uuid.UUID(project_id_str)
                result = await db.execute(
                    select(ProjectMember).where(
                        ProjectMember.user_id == current_user.id,
                        ProjectMember.project_id == project_uuid,
                    )
                )
                membership = result.scalar_one_or_none()
                if membership:
                    effective_role = _normalize_user_role(membership.role)
                    # On a write the lower of the two roles decides (see "The
                    # role a write needs in the project it names"): a project
                    # lead whose instance role is lower does not write as a
                    # lead. An instance ADMIN is not held to a membership role.
                    instance_role = _normalize_user_role(current_user.role)
                    if instance_role == UserRole.ADMIN:
                        effective_role = instance_role
                    elif _is_write(request) and (
                        rank_index(instance_role) < rank_index(effective_role)
                    ):
                        effective_role = instance_role
                else:
                    effective_role = _normalize_user_role(current_user.role)
            except ValueError:
                effective_role = _normalize_user_role(current_user.role)
        else:
            effective_role = _normalize_user_role(current_user.role)

        try:
            user_idx = rank_index(effective_role)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")

        if user_idx < min_idx:
            if permission is not None:
                if not _project_permission_held(
                    current_user, membership, permission,
                    is_write=_is_write(request), allow_conditional=conditions_checked_in_handler,
                ):
                    raise _permission_refusal(permission, in_project=True)
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires at least {min_role.value} role for this project",
            )
        return current_user

    return _check


def _project_permission_held(
    user: User, membership: ProjectMember | None, permission: Permission, *, is_write: bool, allow_conditional: bool
) -> bool:
    """``require_project_role``'s permission branch (see its docstring)."""
    if is_agent(user):
        project_id = getattr(membership, "project_id", None) if membership is not None else None
        return granted(
            agent_project_grants(user, project_id, is_write=is_write), permission,
            allow_conditional=allow_conditional,
        )
    try:
        instance = user_roles(user)
        project = (
            assigned_roles(membership.role, getattr(membership, "additional_roles", None))
            if membership is not None
            else None
        )
    except ValueError:
        return False
    grants = effective_grants(instance, project, is_write=is_write)
    return granted(grants, permission, allow_conditional=allow_conditional)


# ── Project / run-scoped access (BL-01: tenant isolation) ────────────────────

async def get_accessible_project_ids(
    db: AsyncSession,
    user: User,
) -> set[uuid.UUID] | None:
    """
    Return the set of project IDs this user can access, or None if the user
    is ADMIN (meaning unrestricted access).

    Non-admin users can only access projects they are a member of.

    Membership is authorization state, so Postgres is consulted on every
    request. Redis entries are never accepted as authority: a failed cache
    invalidation or a stale in-flight writer must not preserve revoked access.
    """
    from app.models.postgres import ProjectMember

    bound_project_id = _api_key_bound_project(user)
    floor = _project_role_floor(user)
    if bound_project_id is not None:
        if _is_instance_admin(user):
            return {bound_project_id}
        if floor is None:
            # A read through a key whose owner is not an ADMIN: a bound key
            # never reaches further than its owner, so the owner must still be
            # a member of the key's project (the path guards --
            # ``require_project_access``, ``require_run_access`` -- ask the same
            # question). Asked of the database each time, like every membership.
            member = await db.execute(
                select(ProjectMember.project_id).where(
                    ProjectMember.user_id == user.id, ProjectMember.project_id == bound_project_id,
                )
            )
            return {bound_project_id} if member.first() is not None else set()
        # A write through a key whose owner is not an ADMIN: the owner must
        # hold the route's role in the key's project too.
        return {bound_project_id} & await _project_ids_for_write(db, user, floor)

    if _normalize_user_role(user.role) == UserRole.ADMIN:
        return None  # ADMIN sees everything

    if floor is not None:
        # A write on a route with a role minimum reaches only the projects in
        # which the caller holds that role (by rank, or by a permission the
        # route names). Asked of the database each time, like the
        # membership-only read below.
        return await _project_ids_for_write(db, user, floor)

    result = await db.execute(
        select(ProjectMember.project_id).where(ProjectMember.user_id == user.id)
    )
    return {row[0] for row in result.all()}


async def resolve_project_scope(
    db: AsyncSession,
    user: User,
    requested_project_id: Optional[str],
) -> tuple[Optional[uuid.UUID], Optional[set[uuid.UUID]]]:
    """
    Resolve the effective project scope for a query, enforcing tenant isolation.

    Returns a tuple ``(project_id, allowed_project_ids)``:

    - ADMIN, no request  → ``(None, None)``               — unrestricted
    - ADMIN, specific    → ``(UUID, None)``               — unrestricted, pinned to one project
    - Non-admin, no req  → ``(None, {member_ids})``       — scoped to user's memberships
    - Non-admin, specific & allowed → ``(UUID, None)``    — pinned, access verified
    - Non-admin, specific & denied  → raises HTTP 403
    - Non-admin with zero memberships → ``(None, set())`` — caller returns empty results

    The two return slots are mutually exclusive: callers filter by ``project_id``
    when set, otherwise by ``allowed_project_ids.in_(...)`` when non-None.
    """
    parsed: Optional[uuid.UUID] = None
    if requested_project_id:
        try:
            parsed = uuid.UUID(requested_project_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid project ID",
            )

    accessible = await get_accessible_project_ids(db, user)
    # ADMIN: accessible is None, no restriction
    if accessible is None:
        return parsed, None

    # Non-admin
    if parsed is not None:
        if parsed not in accessible:
            # A member whose role in this project is below the route's minimum
            # is told so; anyone else gets the access refusal as before.
            await enforce_project_role_floor(db, user, parsed)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this project",
            )
        return parsed, None

    # Non-admin, no specific project → scope to membership set
    return None, accessible


async def invalidate_membership_cache(user_id: uuid.UUID) -> None:
    """Delete a legacy cached project membership set for a user.

    Authorization reads Postgres directly. This cleanup remains for rolling
    deployments and subject erasure, but its success is not an access control.
    """
    try:
        from app.db.redis_client import get_redis
        redis = get_redis()
        await redis.delete(f"membership:{user_id}")
    except Exception:
        pass  # Best-effort invalidation


def require_project_access(project_id_param: str = "project_id"):
    """
    Dependency that verifies the current user has access to a project.
    ADMIN bypasses. Non-members get 403.

    A write (any method but GET/HEAD/OPTIONS) through a scoped API key also
    needs ``project:admin`` (QA-R4-1), checked before the ADMIN bypass. The
    streaming and upload routes do not use this guard (they authenticate with
    ``get_api_key_context`` / ``get_streaming_api_key_context``), so a
    ``stream:write`` key keeps ingesting; a route-walker test pins that.
    """
    from app.models.postgres import ProjectMember

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> User:
        _refuse_scoped_key_write(request, current_user)
        bound_project_id = _api_key_bound_project(current_user)
        if bound_project_id is None and _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user

        project_id_str = request.path_params.get(project_id_param)
        if not project_id_str:
            return current_user

        try:
            project_uuid = uuid.UUID(project_id_str)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid project ID")

        _enforce_api_key_project_binding(current_user, project_uuid)
        if _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user

        result = await db.execute(
            select(ProjectMember.id).where(
                ProjectMember.user_id == current_user.id,
                ProjectMember.project_id == project_uuid,
            )
        )
        if not result.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this project",
            )
        await enforce_project_role_floor(db, current_user, project_uuid)
        return current_user

    return _check


def require_run_access():
    """
    Dependency that resolves a run's project and checks membership.
    Reads `run_id` from path params, verifies project access.
    """
    from app.models.postgres import ProjectMember, TestRun

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> User:
        _refuse_scoped_key_write(request, current_user)
        bound_project_id = _api_key_bound_project(current_user)
        if bound_project_id is None and _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user

        run_id_str = request.path_params.get("run_id")
        if not run_id_str:
            return current_user

        try:
            run_uuid = uuid.UUID(run_id_str)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid run ID")

        result = await db.execute(
            select(TestRun.project_id).where(TestRun.id == run_uuid)
        )
        project_id = result.scalar_one_or_none()
        if not project_id:
            # D-86 (2026-11-21): a run that is still streaming has a
            # LiveSession row (its id is the run's canonical UUID) before the
            # drainer writes the TestRun. GET /runs/{id} answers for it with
            # an in-progress payload, but only if this guard lets it through:
            # take the project from the session, then check membership as for
            # any run.
            from app.models.postgres import LiveSession

            live = await db.execute(
                select(LiveSession.project_id).where(LiveSession.id == run_uuid)
            )
            project_id = live.scalar_one_or_none()
        if not project_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test run not found")

        if bound_project_id is not None and bound_project_id != project_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Test run not found",
            )
        if _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user

        membership = await db.execute(
            select(ProjectMember.id).where(
                ProjectMember.user_id == current_user.id,
                ProjectMember.project_id == project_id,
            )
        )
        if not membership.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Test run not found",
            )
        await enforce_project_role_floor(db, current_user, project_id)
        return current_user

    return _check


async def resolve_authorized_test_case(
    db: AsyncSession,
    current_user: User,
    test_case_id: uuid.UUID,
) -> AuthorizedTestCaseContext:
    """Resolve a test through its run and enforce tenant/API-key membership."""
    from app.models.postgres import ProjectMember, TestCase, TestRun

    result = await db.execute(
        select(TestCase, TestRun)
        .join(TestRun, TestRun.id == TestCase.test_run_id)
        .where(TestCase.id == test_case_id)
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Test case not found",
        )
    test_case, test_run = row
    project_id = test_run.project_id
    _enforce_api_key_project_binding(
        current_user,
        project_id,
        detail="This API key is restricted to a different project",
    )
    if _normalize_user_role(current_user.role) != UserRole.ADMIN:
        membership = await db.execute(
            select(ProjectMember.id).where(
                ProjectMember.user_id == current_user.id,
                ProjectMember.project_id == project_id,
            )
        )
        if membership.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this test case''s project",
            )
        await enforce_project_role_floor(db, current_user, project_id)
    return AuthorizedTestCaseContext(
        test_case=test_case,
        test_run=test_run,
        run_id=test_case.test_run_id,
        project_id=project_id,
    )


def _make_project_scoped_guard(
    model_getter: Callable,
    id_param: str,
    guard_name: str,
    not_found_detail: str,
    deny_detail: str,
):
    """Factory for "load a project-scoped resource and check membership" guards.

    The three resource-specific wrappers (``require_release_access`` etc.)
    share the same three-step logic:

      1. Extract a UUID path param named ``id_param``.
      2. ``SELECT project_id FROM <table> WHERE id = :pid`` to find the
         owning project.
      3. Check ``ProjectMember`` for the current user against that project.
         ADMIN bypasses.

    ``model_getter`` is a callable that returns the SQLAlchemy model class,
    so we can lazy-import the model inside and avoid circular imports at
    module load time.

    We override ``_check.__qualname__`` with the caller's ``guard_name`` so
    the architectural ratchet (which identifies guards by qualname substring
    match) can tell the three wrappers apart.
    """
    from app.models.postgres import ProjectMember

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> User:
        _refuse_scoped_key_write(request, current_user)
        bound_project_id = _api_key_bound_project(current_user)
        if bound_project_id is None and _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user

        raw = request.path_params.get(id_param)
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"{guard_name} wired on route missing {{{id_param}}}",
            )
        try:
            resource_uuid = uuid.UUID(raw)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {id_param}")

        model = model_getter()
        result = await db.execute(
            select(model.project_id).where(model.id == resource_uuid)
        )
        project_id = result.scalar_one_or_none()
        if project_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)

        _enforce_api_key_project_binding(current_user, project_id)
        if _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user

        membership = await db.execute(
            select(ProjectMember.id).where(
                ProjectMember.user_id == current_user.id,
                ProjectMember.project_id == project_id,
            )
        )
        if membership.scalar_one_or_none() is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=deny_detail)
        await enforce_project_role_floor(db, current_user, project_id)
        return current_user

    # Make the guard identifiable by name in the architectural ratchet,
    # which inspects ``call.__qualname__`` for substring matches.
    _check.__qualname__ = f"{guard_name}.<locals>._check"
    return _check


def require_release_access():
    """Verify the caller is a member of the project that owns ``{release_id}``."""
    def _model():
        from app.models.postgres import Release
        return Release

    return _make_project_scoped_guard(
        _model,
        id_param="release_id",
        guard_name="require_release_access",
        not_found_detail="Release not found",
        deny_detail="You do not have access to this release",
    )


def require_report_export_access():
    """VIZ-607: the caller is a member of the project that owns ``{export_id}``.

    Any reader of the project may download its exports, as any reader may
    export the report: there is no export permission in the role ladder.
    """
    def _model():
        from app.models.postgres import ReportExport
        return ReportExport

    return _make_project_scoped_guard(
        _model,
        id_param="export_id",
        guard_name="require_report_export_access",
        not_found_detail="Export not found",
        deny_detail="You do not have access to this export",
    )


def require_knowledge_source_access():
    """Verify the caller is a member of the project that owns ``{source_id}``."""
    def _model():
        from app.models.postgres import KnowledgeSource
        return KnowledgeSource

    return _make_project_scoped_guard(
        _model,
        id_param="source_id",
        guard_name="require_knowledge_source_access",
        not_found_detail="Knowledge source not found",
        deny_detail="You do not have access to this knowledge source",
    )


def require_generation_batch_access():
    """Verify the caller is a member of the project that owns ``{batch_id}``."""
    def _model():
        from app.models.postgres import GenerationBatch
        return GenerationBatch

    return _make_project_scoped_guard(
        _model,
        id_param="batch_id",
        guard_name="require_generation_batch_access",
        not_found_detail="Generation batch not found",
        deny_detail="You do not have access to this generation batch",
    )


def require_live_session_access():
    """Verify the caller is a member of the project that owns ``{session_id}``.

    :class:`LiveSession` carries ``project_id`` directly, so the generic
    project-scoped factory fits it cleanly.
    """
    def _model():
        from app.models.postgres import LiveSession
        return LiveSession

    return _make_project_scoped_guard(
        _model,
        id_param="session_id",
        guard_name="require_live_session_access",
        not_found_detail="Live session not found",
        deny_detail="You do not have access to this live session",
    )


def require_api_key_owner():
    """Resolve an :class:`ApiKey` by ``{key_id}`` and verify caller ownership.

    API keys are owned by a single user via ``user_id``; ADMIN bypasses.
    Unlike the project-scoped guards this one does not need ``ProjectMember``
    resolution — the owner check is a single-column comparison.
    """
    from app.models.postgres import ApiKey

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> User:
        raw = request.path_params.get("key_id")
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="require_api_key_owner wired on route missing {key_id}",
            )
        try:
            key_uuid = uuid.UUID(raw)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid key_id")

        owner_id = (await db.execute(
            select(ApiKey.user_id).where(ApiKey.id == key_uuid)
        )).scalar_one_or_none()
        if owner_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")

        # A project-bound caller manages only keys bound to its own project
        # (re-audit N20). Without this, the ADMIN return below let a CI key act
        # on its owner's keys for every other project, and on unbound ones.
        # Asked only for a bound caller, so every other request issues exactly
        # the one query it always did.
        if _api_key_bound_project(current_user) is not None:
            key_project_id = (await db.execute(
                select(ApiKey.project_id).where(ApiKey.id == key_uuid)
            )).scalar_one_or_none()
            _enforce_api_key_project_binding(
                current_user,
                key_project_id,
                detail=(
                    "This API key is bound to one project; it can only manage "
                    "keys bound to that project"
                ),
            )

        if _normalize_user_role(current_user.role) == UserRole.ADMIN:
            return current_user
        if owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not own this API key",
            )
        return current_user

    return _check


def require_session_access():
    """Resolve a chat session by ``{session_id}`` and verify ownership.

    Returns the loaded :class:`ChatSession` so the handler does not need to
    re-query. Creator-only semantics: the owning user (and ADMIN) may read,
    delete, and post to a session; no one else, even fellow project members.

    Unlike the older ``require_*_access`` helpers this dependency returns the
    resource instead of the current user, so handlers can consume it directly:

        async def delete_session(
            session: ChatSession = Depends(require_session_access()),
            db: AsyncSession = Depends(get_db),
        ):
            ...
    """
    from app.models.postgres import ChatSession

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> "ChatSession":
        raw = request.path_params.get("session_id")
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="require_session_access wired on non-session route",
            )
        try:
            session_uuid = uuid.UUID(raw)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid session ID")

        result = await db.execute(select(ChatSession).where(ChatSession.id == session_uuid))
        session = result.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")

        # A project-bound API key reaches only chat filed under its own project,
        # and never another project's through the ADMIN bypass below (re-audit
        # N20). A session filed under no project is refused too: it can hold
        # anything its owner asked about. No-op for an unbound caller.
        _enforce_api_key_project_binding(current_user, session.project_id)
        is_admin = _normalize_user_role(current_user.role) == UserRole.ADMIN
        if not is_admin and session.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this chat session",
            )
        if not is_admin and session.project_id is not None:
            accessible = await get_accessible_project_ids(db, current_user)
            if accessible is not None and session.project_id not in accessible:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You no longer have access to this chat session's project",
                )
        return session

    return _check


def require_link_access():
    """Resolve a :class:`ReportShareLink` by ``{link_id}`` and verify access.

    Access is granted to the link's creator, any member of the owning
    project, and ADMIN. Returns the loaded link so the handler does not
    need to re-query.
    """
    from app.models.postgres import ProjectMember, ReportShareLink

    async def _check(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_active_user),
    ) -> "ReportShareLink":
        raw = request.path_params.get("link_id")
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="require_link_access wired on non-link route",
            )
        try:
            link_uuid = uuid.UUID(raw)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid link ID")

        result = await db.execute(select(ReportShareLink).where(ReportShareLink.id == link_uuid))
        link = result.scalar_one_or_none()
        if link is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share link not found")

        # A project-bound API key reaches only its own project's share links,
        # and never another project's through the ADMIN bypass below (re-audit
        # N20). No-op for an unbound caller.
        _enforce_api_key_project_binding(current_user, link.project_id)
        is_admin = _normalize_user_role(current_user.role) == UserRole.ADMIN
        if is_admin or link.created_by_id == current_user.id:
            return link

        membership = await db.execute(
            select(ProjectMember.id).where(
                ProjectMember.user_id == current_user.id,
                ProjectMember.project_id == link.project_id,
            )
        )
        if not membership.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this share link",
            )
        await enforce_project_role_floor(db, current_user, link.project_id)
        return link

    return _check


async def verify_webhook_secret(
    x_webhook_secret: Optional[str] = Header(None, alias="X-Webhook-Secret"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> None:
    """Validate the shared webhook secret MinIO sends (guards /webhooks/minio only).

    MinIO cannot add a custom header to a notification. Its webhook target's
    ``auth_token`` is sent as ``Authorization: Bearer <token>`` -- so before
    re-audit R15 a real MinIO notification never carried ``X-Webhook-Secret``
    and was refused, every time. Either form is accepted; ``X-Webhook-Secret``
    stays for callers already using it. A MinIO operator sets the target's
    ``auth_token`` to WEBHOOK_SECRET. The bundled versitygw store's event
    webhook sends no auth header, so it is not wired to this endpoint.
    """
    expected = str(settings.WEBHOOK_SECRET or "")
    presented: list[str] = []
    if x_webhook_secret is not None:
        presented.append(str(x_webhook_secret))
    if authorization is not None:
        scheme, _, token = str(authorization).partition(" ")
        if scheme.lower() == "bearer" and token:
            presented.append(token.strip())
    # compare_digest, not ==: a plain comparison short-circuits on the first
    # differing byte, which leaks the secret's prefix to a caller who can time
    # the response (re-audit H1). An unset secret matches nothing.
    #
    # Bytes, not str: compare_digest raises TypeError for a str holding a
    # non-ASCII character, which was a public 500 on this unauthenticated
    # route. The server decodes a header as latin-1, so encoding it back gives
    # the bytes the caller sent; a value that cannot be encoded is a mismatch.
    expected_bytes = expected.encode("utf-8")
    matched = False
    for candidate in presented:
        try:
            candidate_bytes = candidate.encode("latin-1")
        except UnicodeEncodeError:
            continue
        matched = hmac.compare_digest(candidate_bytes, expected_bytes) or matched
    if not expected or not matched:
        logger.warning("Webhook request with invalid secret rejected")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid webhook secret",
        )


#: The ONE answer the release QUERY axis gives for a release the caller may
#: not read — whether it is theirs, someone else's, or nothing at all. Two
#: different answers would be an existence oracle over every release id.
RELEASE_NOT_READABLE = "You do not have access to this release"


async def resolve_release_query_scope(
    db: AsyncSession,
    release_id: Optional[str],
    current_user: "User",
) -> Optional[str]:
    """Validate an optional ``release_id`` QUERY parameter (S4a).

    Returns the id unchanged when the caller may read it, ``None`` when no
    release was requested, and raises otherwise.

    **Why this is not ``require_release_access``.** That guard reads a PATH
    parameter and is wired as a ``Depends``. The release axis arrives as an
    optional query parameter on endpoints that already carry their own scoped
    path or query id, and the architectural authorization ratchet checks
    evidence per-ROUTE rather than per-ID — it stops at the first scoped
    parameter it can satisfy. So a route taking both ``project_id`` and
    ``release_id`` passes the ratchet with the release entirely unchecked, and
    nothing anywhere would report it.

    Called explicitly rather than as a dependency because the check must not
    run when the parameter is absent: that path has to stay byte-identical to
    pre-S4a behaviour (NFR1), including issuing no extra query.

    **403 for both a release that does not exist and one the caller cannot
    reach.** It used to answer 404 for the first, which made this parameter an
    existence oracle: an outsider could enumerate release ids and read
    "unknown" off a 404 and "exists, not yours" off a 403, learning the id
    space of projects they cannot see. The project half of the same request
    already refuses both the same way (``resolve_project_scope`` 403s an
    unknown project id as readily as a forbidden one), so a release answering
    differently was also the inconsistency it was trying to avoid. The
    ``release_id`` PATH guard (``require_release_access``) still 404s: that is
    a resource identifier on its own route, shared with a dozen non-analytics
    endpoints and their tests, and is a separate change.
    """
    if release_id is None:
        return None

    from app.core.release_filter import UNATTRIBUTED, is_unattributed

    if is_unattributed(release_id):
        # Names no release, so there is nothing to look up and nothing to
        # authorize: the answer is "runs this project has that no release
        # claims", and the project scoping the caller already passed still
        # applies. Normalised so every downstream comparison sees one spelling.
        return UNATTRIBUTED

    from app.models.postgres import Release

    try:
        release_uuid = uuid.UUID(str(release_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail="Invalid release_id") from exc

    release = (
        await db.execute(select(Release).where(Release.id == release_uuid))
    ).scalar_one_or_none()
    if release is None:
        # Same code, same words as "forbidden": the two must be
        # indistinguishable or the parameter answers "does this id exist?".
        raise HTTPException(status_code=403, detail=RELEASE_NOT_READABLE)

    accessible = await get_accessible_project_ids(db, current_user)
    # ``None`` means admin — no membership restriction.
    if accessible is not None and release.project_id not in accessible:
        raise HTTPException(status_code=403, detail=RELEASE_NOT_READABLE)
    return str(release_uuid)


async def resolve_release_query_scopes(
    db: AsyncSession,
    release_ids: Sequence[Optional[str]],
    current_user: "User",
) -> list[str]:
    """:func:`resolve_release_query_scope` for a LIST of ids, in one query.

    Answers exactly what calling the single form on each id in order would:
    the first id (in request order) that is malformed is a 422, unknown a 404,
    unreadable a 403 -- and nothing is returned for any id then. Otherwise the
    resolved ids, in order, duplicates collapsed, ``None`` entries skipped.

    One ``SELECT ... WHERE id IN (...)`` (an expanding bind) and at most one
    membership lookup, instead of one of each per id: the analytics scope
    accepts up to 20 releases (``viz_contracts.MAX_RELEASES``).
    """
    from app.core.release_filter import UNATTRIBUTED, is_unattributed
    from app.models.postgres import Release

    parsed: list[tuple[str, Optional[uuid.UUID]]] = []
    for release_id in release_ids:
        if release_id is None:
            continue
        if is_unattributed(release_id):
            parsed.append((UNATTRIBUTED, None))
            continue
        try:
            parsed.append((str(release_id), uuid.UUID(str(release_id))))
        except (ValueError, TypeError, AttributeError):
            # Kept in place: an earlier unknown/forbidden id must still win.
            parsed.append((str(release_id), None))

    wanted = sorted({ruid for _raw, ruid in parsed if ruid is not None}, key=str)
    owners: dict[uuid.UUID, uuid.UUID] = {}
    if wanted:
        rows = await db.execute(
            select(Release.id, Release.project_id).where(Release.id.in_(wanted))
        )
        owners = {row[0]: row[1] for row in rows.all()}

    accessible: set[uuid.UUID] | None = None
    fetched = False
    out: list[str] = []
    for raw, ruid in parsed:
        if raw == UNATTRIBUTED and ruid is None:
            resolved = UNATTRIBUTED
        elif ruid is None:
            raise HTTPException(status_code=422, detail="Invalid release_id")
        elif ruid not in owners:
            # 403, not 404: see ``resolve_release_query_scope``. Unknown and
            # forbidden must be one answer or the list is an existence oracle.
            raise HTTPException(status_code=403, detail=RELEASE_NOT_READABLE)
        else:
            if not fetched:
                accessible, fetched = await get_accessible_project_ids(db, current_user), True
            # ``None`` means admin -- no membership restriction.
            if accessible is not None and owners[ruid] not in accessible:
                raise HTTPException(status_code=403, detail=RELEASE_NOT_READABLE)
            resolved = str(ruid)
        if resolved not in out:
            out.append(resolved)
    return out


# ── Interactive sessions only ───────────────────────────────────────────────


GOVERNANCE_NEEDS_A_PERSON_DETAIL = (
    "This deployment requires a signed-in person for governance decisions "
    "(GOVERNANCE_REQUIRES_INTERACTIVE_SESSION). Sign in and repeat the action; "
    "an API key cannot make it."
)


async def governance_by_a_person(
    current_user: User = Depends(get_current_active_user),
) -> None:
    """Refuse an API key on a governance decision when the deployment asks for a person.

    A release verdict override, a quarantine approval and a gate-policy change
    decide what ships. By default they accept the same credentials as any
    QA-lead or administrator write, a project's CI key included. With
    ``GOVERNANCE_REQUIRES_INTERACTIVE_SESSION`` on, only a signed-in session
    passes, so each decision has a person behind it. An unknown credential
    kind is refused, as in :func:`require_interactive_session`.
    """
    if settings.GOVERNANCE_REQUIRES_INTERACTIVE_SESSION and credential_kind(current_user) != CREDENTIAL_KIND_JWT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=GOVERNANCE_NEEDS_A_PERSON_DETAIL)


async def require_interactive_session(
    request: Request,
    current_user: User = Depends(get_current_active_user),
) -> User:
    """A signed-in session (password or SSO), never an API key.

    For routes that change how the account itself signs in: setting or
    changing the password, and signing out. An API key is a credential for
    automation and is exempt from the forced-password-change gate, so without
    this a leaked key could set its owner's password on
    ``/auth/first-time-reset`` and become a full interactive login.

    Written as ``== CREDENTIAL_KIND_JWT`` so an unknown credential kind
    (``None``: a user object that did not come through the auth dependencies)
    is refused rather than assumed interactive. The MFA routes apply the same
    test through ``mfa_service.mfa_gate_applies``.
    """
    if credential_kind(current_user) != CREDENTIAL_KIND_JWT:
        if routed_path(request).endswith("/auth/logout"):
            detail = (
                "Signing out is only for an interactive session. "
                "An API key has no session to end: revoke the key instead."
            )
        else:
            detail = (
                "Password settings can only be changed from an interactive session. "
                "Sign in with your password instead of an API key."
            )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return current_user
