"""AI agents as principals: who an agent is and what it may do (enterprise roles E01-S03/S04).

An agent is a ``users`` row with ``principal_type='agent'``, the role AGENT and a
human sponsor (migration 0267). It authenticates only with an API key minted by
``POST /api/v1/agent-principals/{id}/keys``: always bound to one project, always
scoped, always expiring. ``_validate_api_key`` (``core/deps.py``) calls
:func:`load_agent_scope` for every request such a key makes and binds the result
to the request's user; the permission checks then read it instead of the role:

* rank: always VIEWER (the AGENT base rank, epic E00), so a route admits an agent
  only where it names a permission the agent holds;
* permissions in the key's project:
  ``(AGENT base ∪ grants) ∩ sponsor's effective permissions ∖ AGENT_FORBIDDEN``
  (``permissions.agent_effective_grants``), computed once per request, so a
  sponsor who loses a permission takes it from their agents on the next request;
* anywhere else: nothing.

A user object that did not come through the API-key path (a row a service
loaded, a test double) has no scope bound and holds nothing as an agent: fail
closed.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import (
    AGENT_FORBIDDEN,
    Conditions,
    Permission,
    agent_effective_grants,
    assigned_roles,
    effective_grants,
    user_roles,
)

PRINCIPAL_HUMAN = "human"
PRINCIPAL_AGENT = "agent"

#: The flag that turns the whole feature on; OFF is the kill switch: agent keys answer 401 and the
#: agent-principal routes answer 404.
AGENT_PRINCIPALS_FLAG = "agent_principals"

#: Registration: expiry default and ceiling (days).
AGENT_DEFAULT_TTL_DAYS = 90
AGENT_MAX_TTL_DAYS = 365
#: Agent keys: expiry default and ceiling (days).
AGENT_KEY_DEFAULT_TTL_DAYS = 7
AGENT_KEY_MAX_TTL_DAYS = 30

#: The one message every refused agent credential gets (no hint which check failed).
AGENT_CREDENTIAL_REFUSED = "Agent credential is not valid"

_SCOPE_ATTR = "_testlookup_agent_scope"
_WRITE_ATTR = "_testlookup_agent_request_is_write"


def is_agent(user: Any) -> bool:
    """Whether ``user`` is an AI agent principal (by ``principal_type``, never by the role string)."""
    return getattr(user, "principal_type", None) == PRINCIPAL_AGENT


@dataclass(frozen=True)
class AgentScope:
    """What one agent may do in the project its key is bound to, for this request."""

    project_id: uuid.UUID | None
    read: Mapping[Permission, Conditions] = field(default_factory=dict)
    write: Mapping[Permission, Conditions] = field(default_factory=dict)

    def grants(self, project_id: uuid.UUID | None, *, is_write: bool) -> Mapping[Permission, Conditions]:
        if self.project_id is None or project_id != self.project_id:
            return {}
        return self.write if is_write else self.read


_EMPTY = AgentScope(project_id=None)


def bind_agent_scope(user: Any, scope: AgentScope) -> None:
    setattr(user, _SCOPE_ATTR, scope)


def agent_scope(user: Any) -> AgentScope:
    """The scope bound for this request, or an empty one (holds nothing)."""
    value = getattr(user, _SCOPE_ATTR, None)
    return value if isinstance(value, AgentScope) else _EMPTY


def bind_agent_request_mode(user: Any, *, is_write: bool) -> None:
    setattr(user, _WRITE_ATTR, bool(is_write))


def agent_instance_grants(user: Any) -> Mapping[Permission, Conditions]:
    """An agent's answer to an instance-level permission check: its grants in its key's project.

    A request whose mode was never recorded counts as a write (the narrower set).
    """
    scope = agent_scope(user)
    is_write = getattr(user, _WRITE_ATTR, True)
    return scope.grants(scope.project_id, is_write=is_write is not False)


def agent_project_grants(user: Any, project_id: uuid.UUID | None, *, is_write: bool) -> Mapping[Permission, Conditions]:
    return agent_scope(user).grants(project_id, is_write=is_write)


def agent_has_expired(user: Any, now: datetime | None = None) -> bool:
    expires = getattr(user, "agent_expires_at", None)
    if not isinstance(expires, datetime):
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires <= (now or datetime.now(timezone.utc))


def sponsor_is_usable(sponsor: Any) -> bool:
    return bool(sponsor is not None and sponsor.is_active and getattr(sponsor, "erased_at", None) is None)


async def sponsor_grants(
    db: AsyncSession, sponsor: Any, project_id: uuid.UUID, *, is_write: bool
) -> dict[Permission, Conditions]:
    """The sponsor's effective grants in ``project_id`` (an instance ADMIN: their instance grants)."""
    from app.models.postgres import ProjectMember, UserRole

    try:
        instance = user_roles(sponsor)
    except ValueError:
        return {}
    if UserRole.ADMIN in instance:
        return effective_grants(instance, None, is_write=is_write)
    row = (
        await db.execute(
            select(ProjectMember.role, ProjectMember.additional_roles).where(
                ProjectMember.user_id == sponsor.id, ProjectMember.project_id == project_id
            )
        )
    ).one_or_none()
    if row is None:
        return {}
    try:
        return effective_grants(instance, assigned_roles(row[0], row[1]), is_write=is_write)
    except ValueError:
        return {}


async def registered_permissions(db: AsyncSession, agent_id: uuid.UUID, project_id: uuid.UUID) -> set[Permission]:
    from app.models.postgres import AgentPermissionGrant

    values = (
        await db.execute(
            select(AgentPermissionGrant.permission).where(
                AgentPermissionGrant.agent_user_id == agent_id, AgentPermissionGrant.project_id == project_id
            )
        )
    ).scalars().all()
    out: set[Permission] = set()
    for value in values:
        try:
            perm = Permission(value)
        except ValueError:
            continue  # a permission retired from the catalogue grants nothing
        if perm not in AGENT_FORBIDDEN:
            out.add(perm)
    return out


async def load_agent_scope(db: AsyncSession, agent: Any, project_id: uuid.UUID | None) -> AgentScope:
    """Compute what ``agent`` may do in ``project_id`` right now (empty when anything is missing)."""
    from app.models.postgres import ProjectMember, User

    if project_id is None or not is_agent(agent) or agent.sponsor_user_id is None:
        return _EMPTY
    member = (
        await db.execute(
            select(ProjectMember.id).where(ProjectMember.user_id == agent.id, ProjectMember.project_id == project_id)
        )
    ).scalar_one_or_none()
    if member is None:
        return _EMPTY
    sponsor = await db.get(User, agent.sponsor_user_id)
    if not sponsor_is_usable(sponsor):
        return _EMPTY
    registered = await registered_permissions(db, agent.id, project_id)
    read = agent_effective_grants(registered, await sponsor_grants(db, sponsor, project_id, is_write=False))
    write = agent_effective_grants(registered, await sponsor_grants(db, sponsor, project_id, is_write=True))
    return AgentScope(project_id=project_id, read=read, write=write)
