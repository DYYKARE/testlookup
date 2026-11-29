"""AI agents as governed principals (enterprise roles E01-S02/S03/S07).

* ``GET   /api/v1/agent-principals`` -- every agent (ADMIN); ``?mine=true`` -- the
  agents the caller sponsors (any signed-in person).
* ``POST  /api/v1/agent-principals`` -- register an agent for a sponsor, limited to
  named projects and permissions, expiring (ADMIN).
* ``GET   /api/v1/agent-principals/{id}`` -- one agent (ADMIN or its sponsor).
* ``PATCH /api/v1/agent-principals/{id}`` -- grants, projects, purpose, expiry (ADMIN).
* ``POST  /api/v1/agent-principals/{id}/revoke`` -- deactivate it and every key,
  with a reason (ADMIN or its sponsor).
* ``POST  /api/v1/agent-principals/{id}/keys`` -- mint a key: bound to one of its
  projects, scoped, expiring (ADMIN or its sponsor). The plaintext is returned once.
* ``POST  /api/v1/agent-principals/revoke-all`` -- incident response: every agent
  and every agent key (ADMIN).

No project-bound API key and no agent may use these routes (agents never manage
agents or mint keys: SoD-1). The ``agent_principals`` flag off answers 404 here and
401 to every agent key (``core/deps.py``). Every change writes an identity event
with the actor and the grants before and after. The router owns the commit.
"""
from __future__ import annotations

import uuid
from typing import Optional, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_principals import AGENT_PRINCIPALS_FLAG, is_agent, sponsor_is_usable
from app.core.deps import (
    _api_key_bound_project,
    get_accessible_project_ids,
    get_current_active_user,
    require_instance_admin,
    require_role,
)
from app.core.permissions import Permission, has_permission, user_roles
from app.db.postgres import get_db
from app.models.postgres import Project, User, UserRole
from app.models.schemas import (
    AgentKeyCreate,
    AgentPrincipalCreate,
    AgentPrincipalResponse,
    AgentPrincipalRevoke,
    AgentPrincipalRevokeAllResponse,
    AgentPrincipalUpdate,
    AgentProjectGrant,
    ApiKeyCreatedResponse,
)
from app.services import agent_principal_service as agents
from app.services import feature_flags

router = APIRouter(prefix="/api/v1/agent-principals", tags=["AI Agent Principals"])

NOT_FOR_KEYS_OR_AGENTS = "AI agents are managed by people signed in, not by a project-bound API key or an agent"
ADMIN_OR_SPONSOR = "Only an administrator or the agent's sponsor may do this"


async def _feature_on(db: AsyncSession, user: User) -> None:
    if not await feature_flags.is_enabled(AGENT_PRINCIPALS_FLAG, db=db, user=user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def _refuse_keys_and_agents(user: User) -> None:
    if is_agent(user) or _api_key_bound_project(user) is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_FOR_KEYS_OR_AGENTS)


def _manages_agents(user: User) -> bool:
    """``agent.manage``: administrators (it is never an agent's, and never a lead's)."""
    try:
        return has_permission(user_roles(user), Permission.AGENT_MANAGE)
    except ValueError:
        return False


def _admin_or_sponsor(user: User, agent: User) -> None:
    _refuse_keys_and_agents(user)
    if not _manages_agents(user) and agent.sponsor_user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ADMIN_OR_SPONSOR)


async def _refuse_projects_out_of_reach(db: AsyncSession, user: User, project_ids: Sequence[uuid.UUID]) -> None:
    """403 for a project id in the body that the caller cannot reach (an administrator reaches every project)."""
    accessible = await get_accessible_project_ids(db, user)
    if accessible is None:
        return
    outside = sorted(str(pid) for pid in project_ids if pid not in accessible)
    if outside:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"You are not a member of project(s): {', '.join(outside)}")


def _raise(exc: agents.AgentPrincipalError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


async def _responses(db: AsyncSession, rows: Sequence[User]) -> list[AgentPrincipalResponse]:
    ids = [a.id for a in rows]
    grants = await agents.grants_by_project(db, ids)
    stats = await agents.key_stats(db, ids)
    project_ids = {pid for per in grants.values() for pid in per}
    names: dict[uuid.UUID, str] = {}
    if project_ids:
        found = (await db.execute(select(Project.id, Project.name).where(Project.id.in_(project_ids)))).all()
        names = {row[0]: row[1] for row in found}
    sponsor_ids = {a.sponsor_user_id for a in rows if a.sponsor_user_id}
    sponsors: dict[uuid.UUID, User] = {
        s.id: s for s in (await db.execute(select(User).where(User.id.in_(sponsor_ids)))).scalars().all()
    } if sponsor_ids else {}
    out: list[AgentPrincipalResponse] = []
    for agent in rows:
        if agent.sponsor_user_id is None:  # never: ck_users_principal_type requires an agent's sponsor
            continue
        sponsor = sponsors.get(agent.sponsor_user_id)
        count, last_used = stats.get(agent.id, (0, None))
        out.append(AgentPrincipalResponse(
            id=agent.id,
            name=agent.full_name or agent.username,
            username=agent.username,
            purpose=agent.agent_purpose,
            sponsor_user_id=agent.sponsor_user_id,
            sponsor_username=sponsor.username if sponsor else None,
            sponsor_active=sponsor_is_usable(sponsor),
            is_active=agent.is_active,
            expires_at=agent.agent_expires_at,
            created_at=agent.created_at,
            projects=[
                AgentProjectGrant(project_id=pid, project_name=names.get(pid), permissions=sorted(perms))
                for pid, perms in sorted(grants.get(agent.id, {}).items(), key=lambda kv: names.get(kv[0]) or "")
            ],
            active_key_count=count,
            last_used_at=last_used,
        ))
    return out


@router.get("", response_model=list[AgentPrincipalResponse])
async def list_agent_principals(
    mine: bool = Query(False, description="Only the agents I sponsor"),
    sponsor_user_id: Optional[uuid.UUID] = Query(None, description="Administrators: only this person's agents"),
    limit: int = Query(200, ge=1, le=500, description="At most this many agents, newest first"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> list[AgentPrincipalResponse]:
    """Every agent (administrators), or the agents the caller sponsors (``mine=true``)."""
    await _feature_on(db, current_user)
    _refuse_keys_and_agents(current_user)
    if mine:
        rows = await agents.list_agents(db, sponsor_id=current_user.id, limit=limit)
    elif _manages_agents(current_user):
        rows = await agents.list_agents(db, sponsor_id=sponsor_user_id, limit=limit)
    else:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Pass mine=true to list the agents you sponsor")
    return await _responses(db, rows)


@router.post("", response_model=AgentPrincipalResponse, status_code=201)
async def register_agent_principal(
    payload: AgentPrincipalCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_instance_admin()),
) -> AgentPrincipalResponse:
    """Register an agent for a sponsor: never more than the sponsor holds, never a forbidden permission."""
    await _feature_on(db, current_user)
    _refuse_keys_and_agents(current_user)
    await _refuse_projects_out_of_reach(db, current_user, payload.project_ids)
    try:
        agent = await agents.register_agent(
            db, actor=current_user, name=payload.name, purpose=payload.purpose,
            sponsor_user_id=payload.sponsor_user_id, project_ids=payload.project_ids,
            permissions=payload.permissions, expires_days=payload.expires_days,
        )
    except agents.AgentPrincipalError as exc:
        raise _raise(exc) from None
    await db.commit()
    return (await _responses(db, [agent]))[0]


@router.post("/revoke-all", response_model=AgentPrincipalRevokeAllResponse)
async def revoke_all_agent_principals(
    payload: AgentPrincipalRevoke,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_instance_admin()),
) -> AgentPrincipalRevokeAllResponse:
    """Incident response: deactivate every agent and revoke every agent key."""
    await _feature_on(db, current_user)
    _refuse_keys_and_agents(current_user)
    count, revoked = await agents.revoke_all_agents(db, actor=current_user, reason=payload.reason)
    await db.commit()
    await agents.forget_revoked_keys(revoked)
    return AgentPrincipalRevokeAllResponse(revoked_agents=count, revoked_keys=len(revoked))


async def _load(db: AsyncSession, agent_id: uuid.UUID) -> User:
    try:
        return await agents.get_agent(db, agent_id)
    except agents.AgentPrincipalError as exc:
        raise _raise(exc) from None


@router.get("/{agent_id}", response_model=AgentPrincipalResponse)
async def get_agent_principal(
    agent_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> AgentPrincipalResponse:
    await _feature_on(db, current_user)
    agent = await _load(db, agent_id)
    _admin_or_sponsor(current_user, agent)
    return (await _responses(db, [agent]))[0]


@router.patch("/{agent_id}", response_model=AgentPrincipalResponse)
async def update_agent_principal(
    agent_id: uuid.UUID,
    payload: AgentPrincipalUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_instance_admin()),
) -> AgentPrincipalResponse:
    await _feature_on(db, current_user)
    _refuse_keys_and_agents(current_user)
    agent = await _load(db, agent_id)
    await _refuse_projects_out_of_reach(db, current_user, payload.project_ids or [])
    try:
        await agents.update_agent(
            db, agent, actor=current_user, purpose=payload.purpose, project_ids=payload.project_ids,
            permissions=payload.permissions, expires_days=payload.expires_days,
        )
    except agents.AgentPrincipalError as exc:
        raise _raise(exc) from None
    await db.commit()
    return (await _responses(db, [agent]))[0]


# The minimum is any signed-in person: the sponsor may hold any role. The handler then admits only an
# administrator or the agent's sponsor (``_admin_or_sponsor``), never a project-bound key or an agent.
@router.post("/{agent_id}/revoke", response_model=AgentPrincipalResponse,
             dependencies=[Depends(require_role(UserRole.VIEWER))])
async def revoke_agent_principal(
    agent_id: uuid.UUID,
    payload: AgentPrincipalRevoke,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> AgentPrincipalResponse:
    await _feature_on(db, current_user)
    agent = await _load(db, agent_id)
    _admin_or_sponsor(current_user, agent)
    revoked = await agents.revoke_agent(db, agent, actor=current_user, reason=payload.reason)
    await db.commit()
    await agents.forget_revoked_keys(revoked)
    return (await _responses(db, [agent]))[0]


@router.post("/{agent_id}/keys", response_model=ApiKeyCreatedResponse, status_code=201,
             dependencies=[Depends(require_role(UserRole.VIEWER))])  # admin or sponsor, as revoke
async def create_agent_key(
    agent_id: uuid.UUID,
    payload: AgentKeyCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> ApiKeyCreatedResponse:
    """Mint the agent a key bound to one of its projects, scoped and expiring. Shown once."""
    await _feature_on(db, current_user)
    agent = await _load(db, agent_id)
    _admin_or_sponsor(current_user, agent)
    await _refuse_projects_out_of_reach(db, current_user, [payload.project_id])
    try:
        api_key, raw = await agents.mint_agent_key(
            db, agent, actor=current_user, project_id=payload.project_id, name=payload.name,
            scopes=payload.scopes, expires_days=payload.expires_days,
        )
    except agents.AgentPrincipalError as exc:
        raise _raise(exc) from None
    await db.commit()
    await db.refresh(api_key)
    return ApiKeyCreatedResponse(
        id=api_key.id, name=api_key.name, key_hint=api_key.key_hint, scopes=list(api_key.scopes or []),
        project_id=api_key.project_id, is_active=api_key.is_active, expires_at=api_key.expires_at,
        last_used_at=api_key.last_used_at, created_at=api_key.created_at, raw_key=raw,
    )

