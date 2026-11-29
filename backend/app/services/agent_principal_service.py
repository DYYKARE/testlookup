"""Register, scope, revoke and key AI agent principals (enterprise roles E01-S02/S03).

An agent is a ``users`` row (``principal_type='agent'``, role AGENT, a human
sponsor), a ``project_members`` row with the role AGENT in each project it works
in, and ``agent_permission_grants`` rows saying what it may do there. What it may
actually do on a request is computed in ``app/core/agent_principals.py``.

Every function here only flushes; the router owns the commit
(``tests/test_architectural_transaction_boundaries.py``). Refusals raise
:class:`AgentPrincipalError` with the HTTP status the router answers. Every
change writes an ``identity_events`` row naming the actor, with the grants before
and after.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_principals import (
    AGENT_KEY_DEFAULT_TTL_DAYS,
    AGENT_KEY_MAX_TTL_DAYS,
    AGENT_MAX_TTL_DAYS,
    PRINCIPAL_AGENT,
    PRINCIPAL_HUMAN,
    is_agent,
    sponsor_grants,
    sponsor_is_usable,
)
from app.core.permissions import AGENT_FORBIDDEN, Permission
from app.core.security import get_password_hash
from app.models.postgres import (
    AgentPermissionGrant,
    ApiKey,
    IdentityEventType,
    Project,
    ProjectMember,
    User,
    UserRole,
)
from app.services.activity.service import ActorRef, record as record_activity
from app.services.sso_service import log_identity_event

#: The scopes an agent key may carry. Never ``project:admin``: an agent administers nothing.
AGENT_KEY_SCOPES: tuple[str, ...] = ("project:read", "project:write", "stream:write")

#: ``project_members.source`` for the memberships registration creates.
MEMBERSHIP_SOURCE = "agent_registration"

#: The synthetic e-mail domain of agent accounts (nobody signs in as one).
AGENT_EMAIL_DOMAIN = "agents.testlookup.local"


class AgentPrincipalError(Exception):
    def __init__(self, status_code: int, detail: object) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class RevokedKey:
    key_id: uuid.UUID
    key_hash: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _actor_name(actor: Optional[User]) -> Optional[str]:
    return actor.username if actor is not None else None


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (slug or "agent")[:40]


def parse_permissions(values: Iterable[str]) -> list[Permission]:
    """The requested grants as catalogue permissions; 422 for unknown names or AGENT_FORBIDDEN ones."""
    unknown: list[str] = []
    out: list[Permission] = []
    for value in values:
        try:
            perm = Permission(value)
        except ValueError:
            unknown.append(str(value))
            continue
        if perm not in out:
            out.append(perm)
    if unknown:
        raise AgentPrincipalError(422, f"Unknown permission(s): {', '.join(sorted(unknown))}")
    forbidden = sorted(p.value for p in out if p in AGENT_FORBIDDEN)
    if forbidden:
        raise AgentPrincipalError(
            422,
            "An AI agent can never hold: " + ", ".join(forbidden)
            + " (signing, deciding, approving, administering, deleting and minting keys stay with people)",
        )
    return out


async def _load_sponsor(db: AsyncSession, sponsor_id: Optional[uuid.UUID]) -> User:
    sponsor = await db.get(User, sponsor_id) if sponsor_id is not None else None
    if sponsor is None:
        raise AgentPrincipalError(404, "Sponsor not found")
    if is_agent(sponsor) or sponsor.is_service_account or sponsor.is_synthetic:
        raise AgentPrincipalError(422, "A sponsor must be a person, not an agent or a service account")
    if not sponsor_is_usable(sponsor):
        raise AgentPrincipalError(422, "The sponsor's account is deactivated")
    return sponsor


async def _load_projects(db: AsyncSession, project_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Project]:
    wanted = list(dict.fromkeys(project_ids))
    rows = (await db.execute(select(Project).where(Project.id.in_(wanted)))).scalars().all()
    found = {p.id: p for p in rows if p.is_active}
    missing = [str(pid) for pid in wanted if pid not in found]
    if missing:
        raise AgentPrincipalError(404, f"Project(s) not found: {', '.join(missing)}")
    return {pid: found[pid] for pid in wanted}


async def _check_within_sponsor(
    db: AsyncSession, sponsor: User, projects: dict[uuid.UUID, Project], permissions: Sequence[Permission]
) -> None:
    """422 naming every (project, permission) the sponsor does not hold there; the sponsor must read each project."""
    beyond: list[str] = []
    for pid, project in projects.items():
        held = await sponsor_grants(db, sponsor, pid, is_write=True)
        readable = await sponsor_grants(db, sponsor, pid, is_write=False)
        if Permission.PROJECT_READ not in readable:
            beyond.append(f"{project.name}: the sponsor is not a member")
            continue
        missing = sorted(p.value for p in permissions if p not in held)
        if missing:
            beyond.append(f"{project.name}: {', '.join(missing)}")
    if beyond:
        raise AgentPrincipalError(
            422, "An agent may not hold more than its sponsor. The sponsor lacks: " + "; ".join(beyond)
        )


async def grants_by_project(db: AsyncSession, agent_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, dict[uuid.UUID, list[str]]]:
    """agent id -> project id -> granted permission names (projects with no grants included)."""
    out: dict[uuid.UUID, dict[uuid.UUID, list[str]]] = {aid: {} for aid in agent_ids}
    if not agent_ids:
        return out
    members = (
        await db.execute(
            select(ProjectMember.user_id, ProjectMember.project_id).where(ProjectMember.user_id.in_(agent_ids))
        )
    ).all()
    for user_id, project_id in members:
        out[user_id].setdefault(project_id, [])
    rows = (
        await db.execute(
            select(AgentPermissionGrant.agent_user_id, AgentPermissionGrant.project_id, AgentPermissionGrant.permission)
            .where(AgentPermissionGrant.agent_user_id.in_(agent_ids))
            .order_by(AgentPermissionGrant.permission)
        )
    ).all()
    for agent_id, project_id, permission in rows:
        out[agent_id].setdefault(project_id, []).append(permission)
    return out


async def _record(
    db: AsyncSession, project_ids: Iterable[uuid.UUID], event_type: str, actor: Optional[User], agent: User,
    context: dict[str, str],
) -> None:
    """One activity row per affected project (the project feed shows who registered, changed or revoked it)."""
    actor_ref = ActorRef.from_user(actor) if actor is not None else ActorRef.system("agent_principals")
    for pid in project_ids:
        await record_activity(
            db, project_id=pid, event_type=event_type, actor=actor_ref, entity_id=agent.id,
            entity_label=agent.full_name or agent.username, context=context,
        )


def _permission_list(perms: Iterable[str]) -> str:
    return ", ".join(sorted(perms)) or "reads only"


def _grants_snapshot(grants: dict[uuid.UUID, list[str]]) -> dict[str, list[str]]:
    return {str(pid): sorted(perms) for pid, perms in sorted(grants.items(), key=lambda kv: str(kv[0]))}


async def _replace_grants(
    db: AsyncSession, agent: User, projects: dict[uuid.UUID, Project], permissions: Sequence[Permission], actor: User
) -> None:
    """Make the agent a member of exactly ``projects`` with exactly ``permissions`` in each."""
    await db.execute(delete(AgentPermissionGrant).where(AgentPermissionGrant.agent_user_id == agent.id))
    existing = set(
        (await db.execute(select(ProjectMember.project_id).where(ProjectMember.user_id == agent.id))).scalars().all()
    )
    gone = existing - set(projects)
    if gone:
        await db.execute(
            delete(ProjectMember).where(ProjectMember.user_id == agent.id, ProjectMember.project_id.in_(gone))
        )
    for pid in projects:
        if pid not in existing:
            db.add(ProjectMember(user_id=agent.id, project_id=pid, role=UserRole.AGENT.value, source=MEMBERSHIP_SOURCE))
        for perm in permissions:
            db.add(AgentPermissionGrant(
                agent_user_id=agent.id, project_id=pid, permission=perm.value, granted_by_user_id=actor.id,
            ))
    await db.flush()


async def register_agent(
    db: AsyncSession,
    *,
    actor: User,
    name: str,
    purpose: str,
    sponsor_user_id: uuid.UUID,
    project_ids: Sequence[uuid.UUID],
    permissions: Sequence[str],
    expires_days: int,
) -> User:
    perms = parse_permissions(permissions)
    if not 1 <= expires_days <= AGENT_MAX_TTL_DAYS:
        raise AgentPrincipalError(422, f"expires_days must be between 1 and {AGENT_MAX_TTL_DAYS}")
    sponsor = await _load_sponsor(db, sponsor_user_id)
    projects = await _load_projects(db, project_ids)
    await _check_within_sponsor(db, sponsor, projects, perms)

    username = f"agent-{_slug(name)}-{secrets.token_hex(3)}"
    agent = User(
        id=uuid.uuid4(),
        email=f"{username}@{AGENT_EMAIL_DOMAIN}",
        username=username,
        full_name=name.strip(),
        # Random and never shown: no password sign-in matches it, and every sign-in path refuses an agent anyway.
        hashed_password=get_password_hash(secrets.token_urlsafe(48)),
        role=UserRole.AGENT.value,
        is_active=True,
        principal_type=PRINCIPAL_AGENT,
        sponsor_user_id=sponsor.id,
        agent_purpose=purpose.strip(),
        agent_expires_at=_now() + timedelta(days=expires_days),
    )
    db.add(agent)
    await db.flush()
    await _replace_grants(db, agent, projects, perms, actor)
    after = await grants_by_project(db, [agent.id])
    await log_identity_event(
        db, IdentityEventType.AGENT_REGISTERED, user_id=agent.id, actor_id=actor.id, actor_name=_actor_name(actor),
        detail={
            "name": agent.full_name, "sponsor_user_id": str(sponsor.id), "purpose": agent.agent_purpose,
            "expires_at": agent.agent_expires_at.isoformat() if agent.agent_expires_at else None,
            "before": {}, "after": _grants_snapshot(after[agent.id]),
        },
    )
    await _record(db, projects, "agent.registered", actor, agent,
                  {"sponsor": sponsor.username, "permissions": _permission_list(p.value for p in perms)})
    return agent


async def list_agents(db: AsyncSession, *, sponsor_id: Optional[uuid.UUID] = None, limit: int = 200) -> list[User]:
    stmt = select(User).where(User.principal_type == PRINCIPAL_AGENT)
    if sponsor_id is not None:
        stmt = stmt.where(User.sponsor_user_id == sponsor_id)
    stmt = stmt.order_by(User.created_at.desc(), User.id).limit(limit)
    return list((await db.execute(stmt)).scalars().all())


async def get_agent(db: AsyncSession, agent_id: uuid.UUID) -> User:
    agent = await db.get(User, agent_id)
    if agent is None or not is_agent(agent):
        raise AgentPrincipalError(404, "Agent not found")
    return agent


async def update_agent(
    db: AsyncSession,
    agent: User,
    *,
    actor: User,
    purpose: Optional[str] = None,
    project_ids: Optional[Sequence[uuid.UUID]] = None,
    permissions: Optional[Sequence[str]] = None,
    expires_days: Optional[int] = None,
) -> User:
    if not agent.is_active:
        raise AgentPrincipalError(409, "The agent is revoked; register a new one")
    before = (await grants_by_project(db, [agent.id]))[agent.id]
    changed: list[str] = []
    if project_ids is not None or permissions is not None:
        current_perms = sorted({p for perms in before.values() for p in perms})
        perms = parse_permissions(permissions if permissions is not None else current_perms)
        projects = await _load_projects(db, project_ids if project_ids is not None else list(before))
        sponsor = await _load_sponsor(db, agent.sponsor_user_id)
        await _check_within_sponsor(db, sponsor, projects, perms)
        await _replace_grants(db, agent, projects, perms, actor)
        changed.append("grants")
    if purpose is not None:
        agent.agent_purpose = purpose.strip()
        changed.append("purpose")
    if expires_days is not None:
        if not 1 <= expires_days <= AGENT_MAX_TTL_DAYS:
            raise AgentPrincipalError(422, f"expires_days must be between 1 and {AGENT_MAX_TTL_DAYS}")
        agent.agent_expires_at = _now() + timedelta(days=expires_days)
        changed.append("expires_at")
    await db.flush()
    after = (await grants_by_project(db, [agent.id]))[agent.id]
    await log_identity_event(
        db, IdentityEventType.AGENT_UPDATED, user_id=agent.id, actor_id=actor.id, actor_name=_actor_name(actor),
        detail={
            "changed": changed, "before": _grants_snapshot(before), "after": _grants_snapshot(after),
            "expires_at": agent.agent_expires_at.isoformat() if agent.agent_expires_at else None,
        },
    )
    if "grants" in changed:
        for pid in set(before) | set(after):
            permissions = _permission_list(after[pid]) if pid in after else "nothing (removed from this project)"
            await _record(db, [pid], "agent.grants_changed", actor, agent, {"permissions": permissions})
    return agent


async def _revoke_keys(db: AsyncSession, agent_ids: Sequence[uuid.UUID]) -> list[RevokedKey]:
    if not agent_ids:
        return []
    rows = (
        await db.execute(
            update(ApiKey)
            .where(ApiKey.user_id.in_(agent_ids), ApiKey.is_active.is_(True))
            .values(is_active=False)
            .returning(ApiKey.id, ApiKey.key_hash)
        )
    ).all()
    return [RevokedKey(key_id=row[0], key_hash=row[1]) for row in rows]


async def revoke_agent(db: AsyncSession, agent: User, *, actor: Optional[User], reason: str,
                       event: IdentityEventType = IdentityEventType.AGENT_REVOKED) -> list[RevokedKey]:
    """Deactivate the agent and every key it has; record why. Revoking a revoked agent changes nothing."""
    was_active = agent.is_active
    agent.is_active = False
    revoked = await _revoke_keys(db, [agent.id])
    await db.flush()
    if was_active or revoked:
        await log_identity_event(
            db, event, user_id=agent.id, actor_id=actor.id if actor else None, actor_name=_actor_name(actor),
            detail={"reason": reason, "revoked_keys": len(revoked), "sponsor_user_id": str(agent.sponsor_user_id)},
        )
        projects = (await grants_by_project(db, [agent.id]))[agent.id]
        await _record(db, projects, "agent.revoked", actor, agent, {"reason": reason})
    return revoked


async def deactivate_agents_of_sponsor(
    db: AsyncSession, sponsor: User, *, actor: Optional[User], reason: str
) -> list[RevokedKey]:
    """A deactivated (or erased) sponsor takes their agents and every agent key with them, in the caller's
    transaction (E01-S02 AC4)."""
    agents = (
        await db.execute(
            select(User).where(User.sponsor_user_id == sponsor.id, User.principal_type == PRINCIPAL_AGENT,
                               User.is_active.is_(True))
        )
    ).scalars().all()
    revoked: list[RevokedKey] = []
    for agent in agents:
        revoked.extend(await revoke_agent(
            db, agent, actor=actor, reason=reason, event=IdentityEventType.AGENT_SPONSOR_DEACTIVATED,
        ))
    # Keys of agents already inactive are revoked too: nothing of a deactivated sponsor's keeps working.
    stale = [a for a in (await db.execute(
        select(User.id).where(User.sponsor_user_id == sponsor.id, User.principal_type == PRINCIPAL_AGENT)
    )).scalars().all()]
    revoked.extend(await _revoke_keys(db, stale))
    return revoked


async def count_active_agents_of(db: AsyncSession, sponsor_id: uuid.UUID) -> int:
    return int((await db.execute(
        select(func.count()).select_from(User).where(
            User.sponsor_user_id == sponsor_id, User.principal_type == PRINCIPAL_AGENT, User.is_active.is_(True)
        )
    )).scalar_one())


async def revoke_all_agents(db: AsyncSession, *, actor: User, reason: str) -> tuple[int, list[RevokedKey]]:
    """Incident response: deactivate every agent and every agent key (E01-S07)."""
    agents = (await db.execute(
        select(User).where(User.principal_type == PRINCIPAL_AGENT, User.is_active.is_(True))
    )).scalars().all()
    revoked: list[RevokedKey] = []
    for agent in agents:
        revoked.extend(await revoke_agent(db, agent, actor=actor, reason=reason))
    every = (await db.execute(select(User.id).where(User.principal_type == PRINCIPAL_AGENT))).scalars().all()
    revoked.extend(await _revoke_keys(db, list(every)))
    return len(agents), revoked


async def mint_agent_key(
    db: AsyncSession,
    agent: User,
    *,
    actor: User,
    project_id: uuid.UUID,
    name: str,
    scopes: Sequence[str],
    expires_days: int = AGENT_KEY_DEFAULT_TTL_DAYS,
) -> tuple[ApiKey, str]:
    """A key for the agent, bound to one of its projects, scoped, expiring (never after the agent does)."""
    if not agent.is_active:
        raise AgentPrincipalError(409, "The agent is revoked; register a new one")
    wanted = list(dict.fromkeys(s.strip() for s in scopes if s and s.strip()))
    if not wanted:
        raise AgentPrincipalError(422, "An agent key needs at least one scope: " + ", ".join(AGENT_KEY_SCOPES))
    bad = sorted(set(wanted) - set(AGENT_KEY_SCOPES))
    if bad:
        raise AgentPrincipalError(
            422, f"An agent key cannot have: {', '.join(bad)}. Allowed: {', '.join(AGENT_KEY_SCOPES)}"
        )
    if not 1 <= expires_days <= AGENT_KEY_MAX_TTL_DAYS:
        raise AgentPrincipalError(422, f"expires_days must be between 1 and {AGENT_KEY_MAX_TTL_DAYS}")
    member = (await db.execute(
        select(ProjectMember.id).where(ProjectMember.user_id == agent.id, ProjectMember.project_id == project_id)
    )).scalar_one_or_none()
    if member is None:
        raise AgentPrincipalError(422, "The agent is not registered for that project")
    sponsor = await _load_sponsor(db, agent.sponsor_user_id)
    expires_at = _now() + timedelta(days=expires_days)
    if agent.agent_expires_at is not None:
        agent_end = agent.agent_expires_at
        if agent_end.tzinfo is None:
            agent_end = agent_end.replace(tzinfo=timezone.utc)
        expires_at = min(expires_at, agent_end)
    raw_key = f"qai_{secrets.token_urlsafe(32)}"
    api_key = ApiKey(
        id=uuid.uuid4(),
        user_id=agent.id,
        project_id=project_id,
        name=name.strip(),
        key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
        key_hint=raw_key[:8] + "...",
        scopes=wanted,
        expires_at=expires_at,
    )
    db.add(api_key)
    await db.flush()
    await log_identity_event(
        db, IdentityEventType.AGENT_KEY_CREATED, user_id=agent.id, actor_id=actor.id, actor_name=_actor_name(actor),
        detail={
            "key_id": str(api_key.id), "key_hint": api_key.key_hint, "project_id": str(project_id),
            "scopes": wanted, "expires_at": expires_at.isoformat(), "sponsor_user_id": str(sponsor.id),
        },
    )
    await _record(db, [project_id], "agent.key_created", actor, agent, {"scopes": ", ".join(wanted)})
    return api_key, raw_key



async def forget_revoked_keys(revoked: Sequence[RevokedKey]) -> None:
    """After the commit: drop each revoked key's cached authorization and end its live sessions now
    (``routers/api_keys.py`` does the same for a revoked key)."""
    if not revoked:
        return
    from app.services import stream_service
    from app.services.live_event_authz import forget_streaming_key_hash

    for key in revoked:
        await forget_streaming_key_hash(key.key_hash)
        await stream_service.revoke_session_tokens_for_api_key(key.key_id)

async def key_stats(db: AsyncSession, agent_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, tuple[int, Optional[datetime]]]:
    """agent id -> (active keys, last time any key was used)."""
    if not agent_ids:
        return {}
    rows = (await db.execute(
        select(
            ApiKey.user_id,
            func.count(ApiKey.id).filter(ApiKey.is_active.is_(True)),
            func.max(ApiKey.last_used_at),
        ).where(ApiKey.user_id.in_(agent_ids)).group_by(ApiKey.user_id)
    )).all()
    return {row[0]: (int(row[1] or 0), row[2]) for row in rows}


__all__ = [
    "AGENT_KEY_SCOPES", "AgentPrincipalError", "PRINCIPAL_HUMAN", "RevokedKey", "count_active_agents_of",
    "deactivate_agents_of_sponsor", "forget_revoked_keys", "get_agent", "grants_by_project", "key_stats", "list_agents",
    "mint_agent_key", "parse_permissions", "register_agent", "revoke_agent", "revoke_all_agents", "update_agent",
]
