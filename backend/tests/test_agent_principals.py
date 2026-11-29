"""AI agents as governed principals, through the running app (enterprise roles E01-S01..S04).

Real routes, real authentication (JWTs for people, agent API keys for agents),
SQLite in memory with a closed set of tables (as ``test_role_access_runtime.py``).
The flag lookup is stubbed (``feature_flags`` reads a JSONB table SQLite cannot
create); everything else is the app's own code.

Covers: registration refuses forbidden grants and grants beyond the sponsor;
every route refuses a QA lead; the sponsor's own access; agent keys are always
bound, scoped and expiring; every sign-in path and ``POST /keys`` refuse agents;
an agent's effective permissions follow its sponsor on the next request; a
deactivated sponsor takes the agents and their keys; the kill switch.
"""
from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("aiosqlite")

from fastapi import Depends, FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy import types as sqltypes  # noqa: E402
from sqlalchemy.dialects.sqlite import base as _sqlite_types  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.core.deps import require_permission, require_project_role  # noqa: E402
from app.core.permissions import AGENT_FORBIDDEN, Permission  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.db.postgres import Base, get_db  # noqa: E402
from app.models.postgres import (  # noqa: E402
    AccessAuditLog,
    AgentPermissionGrant,
    ApiKey,
    AppSetting,
    FederatedIdentity,
    IdentityEvent,
    Project,
    ProjectActivityEvent,
    ProjectMember,
    RefreshTokenRecord,
    SettingsAuditLog,
    User,
    UserRole,
)

_TABLES = [m.__table__ for m in (User, Project, ProjectMember, ApiKey, AppSetting, IdentityEvent, AgentPermissionGrant,
                                 RefreshTokenRecord, SettingsAuditLog, AccessAuditLog, ProjectActivityEvent,
                                 FederatedIdentity)]
BASE = "/api/v1/agent-principals"


class _AwareDateTime(_sqlite_types.DATETIME):
    def result_processor(self, dialect, coltype):
        inner = super().result_processor(dialect, coltype)

        def process(value):
            parsed = inner(value) if inner is not None else value
            if isinstance(parsed, datetime) and parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed

        return process


@pytest.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False},
    )
    dialect = engine.sync_engine.dialect
    dialect.colspecs = {**dialect.colspecs, sqltypes.DateTime: _AwareDateTime}
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_TABLES)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def _redis(monkeypatch, fake_redis):
    import app.db.redis_client as redis_client

    monkeypatch.setattr(redis_client, "get_redis", lambda: fake_redis)
    return fake_redis


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    """``agent_principals`` ON unless a test turns it off; records each lookup."""
    from app.services import feature_flags

    state = {"agent_principals": True, "calls": []}

    async def _is_enabled(key, **kwargs):
        state["calls"].append((key, kwargs.get("project_id")))
        return bool(state.get(key, False))

    monkeypatch.setattr(feature_flags, "is_enabled", _is_enabled)
    return state


_hosts = itertools.count(1)


def _probe_app():
    """A route that names a permission (none of the app's routes does yet): the real guards, nothing else."""
    from app.core.deps import get_current_active_user

    probe = FastAPI()

    @probe.post("/probe/{project_id}/analyse")
    async def analyse(
        project_id: uuid.UUID,
        _instance=Depends(require_permission(Permission.ANALYSIS_TRIGGER)),
        _project=Depends(require_project_role(UserRole.QA_ENGINEER, permission=Permission.ANALYSIS_TRIGGER)),
    ):
        return {"ok": True}

    @probe.get("/probe/whoami")
    async def whoami(user=Depends(get_current_active_user)):
        return {"id": str(user.id)}

    return probe


@pytest.fixture
async def client(db):
    from app.main import app, limiter

    try:
        limiter.reset()
    except Exception:  # noqa: BLE001 -- best-effort test hygiene
        pass

    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    n = next(_hosts)
    transport = ASGITransport(app=app, client=(f"10.78.{n % 250}.{(n // 250) % 250}", 5000))
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
async def probe(db):
    app = _probe_app()

    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://probe") as ac:
        yield ac


async def _project(db, name="P"):
    project = Project(id=uuid.uuid4(), name=f"{name} {uuid.uuid4().hex[:6]}", slug=f"p-{uuid.uuid4().hex[:8]}",
                      is_active=True)
    db.add(project)
    await db.commit()
    return project


async def _person(db, role, *, project=None, project_role=None):
    user = User(email=f"{uuid.uuid4().hex[:10]}@example.com", username=f"u{uuid.uuid4().hex[:10]}",
                hashed_password="x", role=role.value, is_active=True)
    db.add(user)
    await db.flush()
    if project is not None:
        db.add(ProjectMember(user_id=user.id, project_id=project.id, role=(project_role or role).value))
    await db.commit()
    return user


def _jwt(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id))}"}


def _key(raw):
    return {"X-API-Key": raw}


async def _register(client, admin, sponsor, projects, permissions=(), **extra):
    body = {"name": "Triage bot", "purpose": "Triage nightly failures", "sponsor_user_id": str(sponsor.id),
            "project_ids": [str(p.id) for p in projects], "permissions": list(permissions), **extra}
    return await client.post(BASE, json=body, headers=_jwt(admin))


async def _mint(client, caller, agent_id, project, scopes=("project:write",), **extra):
    body = {"project_id": str(project.id), "scopes": list(scopes), **extra}
    return await client.post(f"{BASE}/{agent_id}/keys", json=body, headers=_jwt(caller))


@pytest.fixture
async def world(db):
    project = await _project(db)
    other = await _project(db, "Other")
    admin = await _person(db, UserRole.ADMIN)
    lead = await _person(db, UserRole.QA_LEAD, project=project)
    sponsor = await _person(db, UserRole.QA_ENGINEER, project=project)
    return {"project": project, "other": other, "admin": admin, "lead": lead, "sponsor": sponsor}


# ── S02: registration ────────────────────────────────────────────────────────


async def test_register_creates_agent_membership_grants_and_audit(client, db, world):
    r = await _register(client, world["admin"], world["sponsor"], [world["project"]], ["analysis.trigger"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sponsor_user_id"] == str(world["sponsor"].id) and body["is_active"] is True
    assert body["projects"] == [{"project_id": str(world["project"].id), "project_name": world["project"].name,
                                 "permissions": ["analysis.trigger"]}]
    expires = datetime.fromisoformat(body["expires_at"])
    assert timedelta(days=89) < expires - datetime.now(timezone.utc) <= timedelta(days=90)
    agent = await db.get(User, uuid.UUID(body["id"]))
    assert agent.principal_type == "agent" and agent.role == "AGENT" and agent.sponsor_user_id == world["sponsor"].id
    member = (await db.execute(select(ProjectMember).where(ProjectMember.user_id == agent.id))).scalar_one()
    assert member.role == "AGENT" and member.project_id == world["project"].id
    event = (await db.execute(select(IdentityEvent).where(IdentityEvent.user_id == agent.id))).scalar_one()
    assert event.event_type == "AGENT_REGISTERED" and event.actor_id == world["admin"].id
    assert event.detail["after"] == {str(world["project"].id): ["analysis.trigger"]} and event.detail["before"] == {}
    feed = (await db.execute(select(ProjectActivityEvent).where(
        ProjectActivityEvent.project_id == world["project"].id))).scalars().all()
    assert [(f.event_type, f.entity_label) for f in feed] == [("agent.registered", "Triage bot")]


@pytest.mark.parametrize("permission", sorted(p.value for p in AGENT_FORBIDDEN))
async def test_every_forbidden_permission_is_refused_at_registration(client, world, permission):
    # An ADMIN sponsor holds every permission, so only the SoD-1 rule can refuse here.
    r = await _register(client, world["admin"], world["admin"], [world["project"]], [permission])
    assert r.status_code == 422, r.text
    assert permission in r.json()["detail"] and "can never hold" in r.json()["detail"]


async def test_a_grant_beyond_the_sponsor_is_refused(client, world):
    # A QA_ENGINEER sponsor cannot hand an agent quarantine.propose (QA_LEAD) ...
    r = await _register(client, world["admin"], world["sponsor"], [world["project"]], ["quarantine.propose"])
    assert r.status_code == 422 and "quarantine.propose" in r.json()["detail"]
    # ... nor a project the sponsor is not a member of.
    r = await _register(client, world["admin"], world["sponsor"], [world["other"]], [])
    assert r.status_code == 422 and "not a member" in r.json()["detail"]


async def test_an_agent_cannot_sponsor_and_unknown_permissions_are_refused(client, world):
    r = await _register(client, world["admin"], world["sponsor"], [world["project"]], ["analysis.trigger"])
    agent_id = r.json()["id"]
    body = {"name": "x", "purpose": "y", "sponsor_user_id": agent_id, "project_ids": [str(world["project"].id)]}
    assert (await client.post(BASE, json=body, headers=_jwt(world["admin"]))).status_code == 422
    r = await _register(client, world["admin"], world["sponsor"], [world["project"]], ["no.such.permission"])
    assert r.status_code == 422


async def test_a_qa_lead_gets_403_on_every_route(client, world):
    created = await _register(client, world["admin"], world["sponsor"], [world["project"]])
    agent_id = created.json()["id"]
    lead = world["lead"]
    calls = [
        ("GET", BASE, None),
        ("POST", BASE, {"name": "a", "purpose": "b", "sponsor_user_id": str(lead.id),
                        "project_ids": [str(world["project"].id)]}),
        ("GET", f"{BASE}/{agent_id}", None),
        ("PATCH", f"{BASE}/{agent_id}", {"purpose": "c"}),
        ("POST", f"{BASE}/{agent_id}/revoke", {"reason": "r"}),
        ("POST", f"{BASE}/{agent_id}/keys", {"project_id": str(world["project"].id), "scopes": ["project:read"]}),
        ("POST", f"{BASE}/revoke-all", {"reason": "r"}),
    ]
    for method, path, body in calls:
        r = await client.request(method, path, json=body, headers=_jwt(lead))
        assert r.status_code == 403, (method, path, r.status_code, r.text)
    # mine=true is open to anyone, and shows nothing the lead does not sponsor.
    r = await client.get(f"{BASE}?mine=true", headers=_jwt(lead))
    assert r.status_code == 200 and r.json() == []


async def test_the_sponsor_sees_revokes_and_keys_their_own_agent(client, world):
    created = await _register(client, world["admin"], world["sponsor"], [world["project"]])
    agent_id = created.json()["id"]
    sponsor = world["sponsor"]
    mine = await client.get(f"{BASE}?mine=true", headers=_jwt(sponsor))
    assert [a["id"] for a in mine.json()] == [agent_id]
    assert (await client.get(f"{BASE}/{agent_id}", headers=_jwt(sponsor))).status_code == 200
    assert (await _mint(client, sponsor, agent_id, world["project"], ("project:read",))).status_code == 201
    # but not PATCH (administrators only)
    assert (await client.patch(f"{BASE}/{agent_id}", json={"purpose": "z"}, headers=_jwt(sponsor))).status_code == 403
    r = await client.post(f"{BASE}/{agent_id}/revoke", json={"reason": "done"}, headers=_jwt(sponsor))
    assert r.status_code == 200 and r.json()["is_active"] is False and r.json()["active_key_count"] == 0


async def test_patch_rechecks_the_sponsor_and_audits_before_and_after(client, db, world):
    created = await _register(client, world["admin"], world["sponsor"], [world["project"]], ["analysis.trigger"])
    agent_id = created.json()["id"]
    r = await client.patch(f"{BASE}/{agent_id}", json={"permissions": ["release.signoff"]}, headers=_jwt(world["admin"]))
    assert r.status_code == 422
    r = await client.patch(f"{BASE}/{agent_id}", json={"permissions": ["risk.write"]}, headers=_jwt(world["admin"]))
    assert r.status_code == 200 and r.json()["projects"][0]["permissions"] == ["risk.write"]
    events = (await db.execute(select(IdentityEvent).where(
        IdentityEvent.user_id == uuid.UUID(agent_id), IdentityEvent.event_type == "AGENT_UPDATED"))).scalars().all()
    assert len(events) == 1
    pid = str(world["project"].id)
    assert events[0].detail["before"] == {pid: ["analysis.trigger"]} and events[0].detail["after"] == {pid: ["risk.write"]}


# ── S03: keys and sign-in ────────────────────────────────────────────────────


@pytest.mark.parametrize("scopes,expected", [
    ((), 422),                                  # always scoped
    (("project:admin",), 422),                  # never administers
    (("project:read", "project:write"), 201),
])
async def test_agent_key_scopes(client, world, scopes, expected):
    agent_id = (await _register(client, world["admin"], world["sponsor"], [world["project"]])).json()["id"]
    r = await _mint(client, world["admin"], agent_id, world["project"], scopes)
    assert r.status_code == expected, r.text
    if expected == 201:
        body = r.json()
        assert body["project_id"] == str(world["project"].id) and body["raw_key"].startswith("qai_")
        expires = datetime.fromisoformat(body["expires_at"])
        assert timedelta(days=6) < expires - datetime.now(timezone.utc) <= timedelta(days=7)


async def test_agent_key_must_name_a_registered_project_and_expire_within_30_days(client, world):
    agent_id = (await _register(client, world["admin"], world["sponsor"], [world["project"]])).json()["id"]
    assert (await _mint(client, world["admin"], agent_id, world["other"])).status_code == 422
    assert (await _mint(client, world["admin"], agent_id, world["project"], expires_days=31)).status_code == 422
    r = await client.post(f"{BASE}/{agent_id}/keys", json={"scopes": ["project:read"]}, headers=_jwt(world["admin"]))
    assert r.status_code == 422  # no project: an agent key is always bound


async def _agent_with_key(client, world, permissions=("analysis.trigger",), scopes=("project:write",)):
    agent_id = (await _register(client, world["admin"], world["sponsor"], [world["project"]], permissions)).json()["id"]
    raw = (await _mint(client, world["admin"], agent_id, world["project"], scopes)).json()["raw_key"]
    return uuid.UUID(agent_id), raw


async def test_sign_in_paths_and_session_tokens_refuse_an_agent(client, db, world):
    agent_id, raw = await _agent_with_key(client, world)
    agent = await db.get(User, agent_id)
    # Even with a password that matches (an agent's is random; this one is set on purpose), sign-in refuses.
    from app.core.security import get_password_hash

    agent.hashed_password = get_password_hash("Known-Agent-Pass-1")
    await db.commit()
    r = await client.post("/api/v1/auth/login", data={"username": agent.username, "password": "Known-Agent-Pass-1"})
    assert r.status_code == 401 and r.json()["detail"] == "Incorrect username or password"
    # A session token naming an agent (minted any other way) is refused everywhere.
    assert (await client.get("/api/v1/auth/me", headers=_jwt(agent))).status_code == 401
    # Its key works.
    assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 200


async def test_post_keys_refuses_an_agent_and_keys_for_an_agent(client, world):
    agent_id, raw = await _agent_with_key(client, world)
    r = await client.post("/api/v1/keys", json={"name": "mine", "scopes": ["project:read"]}, headers=_key(raw))
    assert r.status_code == 403
    r = await client.post("/api/v1/keys", json={"name": "for it", "target_user_id": str(agent_id)},
                          headers=_jwt(world["admin"]))
    assert r.status_code == 422 and "agent-principals" in r.json()["detail"]


async def test_an_expired_agent_or_key_gets_401(client, db, world):
    agent_id, raw = await _agent_with_key(client, world)
    agent = await db.get(User, agent_id)
    agent.agent_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db.commit()
    assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 401
    agent.agent_expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    key = (await db.execute(select(ApiKey).where(ApiKey.user_id == agent_id))).scalar_one()
    key.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db.commit()
    assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 401


async def test_an_agent_key_without_scopes_or_project_is_refused_even_if_written_directly(client, db, world):
    agent_id, raw = await _agent_with_key(client, world)
    key = (await db.execute(select(ApiKey).where(ApiKey.user_id == agent_id))).scalar_one()
    key.scopes = []
    await db.commit()
    r = await client.get("/api/v1/auth/me", headers=_key(raw))
    assert r.status_code == 401 and r.json()["detail"] == "Agent credential is not valid"


# ── S04: effective permissions ───────────────────────────────────────────────


async def test_an_agent_holds_its_grant_only_while_its_sponsor_does(client, probe, db, world):
    _, raw = await _agent_with_key(client, world)
    pid = world["project"].id
    perms = await client.get(f"/api/v1/me/permissions?project_id={pid}", headers=_key(raw))
    assert perms.status_code == 200, perms.text
    assert "analysis.trigger" in perms.json()["write_permissions"]
    assert (await probe.post(f"/probe/{pid}/analyse", headers=_key(raw))).status_code == 200
    # The sponsor drops to VIEWER in the project: the agent loses the permission on its next request.
    member = (await db.execute(select(ProjectMember).where(
        ProjectMember.user_id == world["sponsor"].id, ProjectMember.project_id == pid))).scalar_one()
    member.role = UserRole.VIEWER.value
    await db.commit()
    perms = await client.get(f"/api/v1/me/permissions?project_id={pid}", headers=_key(raw))
    assert "analysis.trigger" not in perms.json()["write_permissions"]
    assert (await probe.post(f"/probe/{pid}/analyse", headers=_key(raw))).status_code == 403


async def test_an_agent_has_nothing_without_a_grant_and_nothing_in_another_project(client, probe, db, world):
    _, raw = await _agent_with_key(client, world, permissions=())
    pid = world["project"].id
    assert (await probe.post(f"/probe/{pid}/analyse", headers=_key(raw))).status_code == 403
    body = (await client.get(f"/api/v1/me/permissions?project_id={pid}", headers=_key(raw))).json()
    assert body["write_permissions"] == [] or set(body["write_permissions"]) <= {"project.read", "requirement.read"}
    assert set(body["read_permissions"]) == {"project.read", "requirement.read"}
    other = world["other"].id
    assert (await client.get(f"/api/v1/me/permissions?project_id={other}", headers=_key(raw))).status_code == 403


async def test_a_forbidden_grant_written_directly_is_never_effective(client, db, world):
    agent_id, raw = await _agent_with_key(client, world)
    db.add(AgentPermissionGrant(agent_user_id=agent_id, project_id=world["project"].id,
                                permission=Permission.RELEASE_SIGNOFF.value))
    await db.commit()
    body = (await client.get(f"/api/v1/me/permissions?project_id={world['project'].id}", headers=_key(raw))).json()
    assert not set(body["read_permissions"]) & {p.value for p in AGENT_FORBIDDEN}
    assert not set(body["write_permissions"]) & {p.value for p in AGENT_FORBIDDEN}


async def test_a_read_only_key_cannot_write_even_with_the_permission(client, probe, world):
    _, raw = await _agent_with_key(client, world, scopes=("project:read",))
    assert (await probe.post(f"/probe/{world['project'].id}/analyse", headers=_key(raw))).status_code == 403


# ── S02 AC4 and the kill switch ──────────────────────────────────────────────


async def test_deactivating_the_sponsor_revokes_their_agents_and_keys(client, db, world):
    agent_id, raw = await _agent_with_key(client, world)
    admin_id = world["admin"].id
    r = await client.patch(f"/api/v1/users/{world['sponsor'].id}/status", json={"is_active": False},
                           headers=_jwt(world["admin"]))
    assert r.status_code == 200, r.text
    db.expire_all()
    agent = await db.get(User, agent_id)
    assert agent.is_active is False
    keys = (await db.execute(select(ApiKey).where(ApiKey.user_id == agent_id))).scalars().all()
    assert keys and not any(k.is_active for k in keys)
    event = (await db.execute(select(IdentityEvent).where(
        IdentityEvent.user_id == agent_id, IdentityEvent.event_type == "AGENT_SPONSOR_DEACTIVATED"))).scalar_one()
    assert event.actor_id == admin_id and event.detail["revoked_keys"] == 1
    assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 401


async def test_an_inactive_sponsor_stops_the_agent_even_without_the_cascade(client, db, world):
    _, raw = await _agent_with_key(client, world)
    sponsor = await db.get(User, world["sponsor"].id)
    sponsor.is_active = False  # e.g. a path that did not cascade: the key still stops at once
    await db.commit()
    assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 401


async def test_the_kill_switch_refuses_agent_keys_and_hides_the_routes(client, flags, world):
    _, raw = await _agent_with_key(client, world)
    flags["agent_principals"] = False
    assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 401
    assert (await client.get(BASE, headers=_jwt(world["admin"]))).status_code == 404
    assert ("agent_principals", world["project"].id) in flags["calls"]


async def test_revoke_all_deactivates_every_agent_and_key(client, db, world):
    a1, raw1 = await _agent_with_key(client, world)
    a2, raw2 = await _agent_with_key(client, world)
    r = await client.post(f"{BASE}/revoke-all", json={"reason": "incident"}, headers=_jwt(world["admin"]))
    assert r.status_code == 200 and r.json() == {"revoked_agents": 2, "revoked_keys": 2}
    for raw in (raw1, raw2):
        assert (await client.get("/api/v1/auth/me", headers=_key(raw))).status_code == 401


# ── The user directory and the members API leave agents alone ────────────────


async def test_users_and_members_routes_leave_agents_to_their_own_routes(client, db, world):
    agent_id, _ = await _agent_with_key(client, world)
    admin = _jwt(world["admin"])
    listed = await client.get("/api/v1/users", headers=admin)
    assert listed.status_code == 200 and str(agent_id) not in {u["id"] for u in listed.json()}
    assert (await client.patch(f"/api/v1/users/{agent_id}/role", json={"role": "VIEWER"}, headers=admin)).status_code == 409
    assert (await client.patch(f"/api/v1/users/{agent_id}/status", json={"is_active": False},
                               headers=admin)).status_code == 409
    pid = world["other"].id
    r = await client.post(f"/api/v1/projects/{pid}/members", json={"user_id": str(agent_id), "role": "VIEWER"},
                          headers=admin)
    assert r.status_code == 409, r.text
    r = await client.delete(f"/api/v1/projects/{world['project'].id}/members/{agent_id}", headers=admin)
    assert r.status_code == 409, r.text


async def test_an_agent_cannot_use_the_agent_routes_even_on_itself(client, world):
    """The guard admits any signed-in caller (a sponsor may hold any role); the handler refuses keys and agents."""
    agent_id, raw = await _agent_with_key(client, world)
    for method, path, body in (
        ("GET", f"{BASE}?mine=true", None),
        ("GET", f"{BASE}/{agent_id}", None),
        ("POST", f"{BASE}/{agent_id}/keys", {"project_id": str(world["project"].id), "scopes": ["project:read"]}),
        ("POST", f"{BASE}/{agent_id}/revoke", {"reason": "self"}),
    ):
        r = await client.request(method, path, json=body, headers=_key(raw))
        assert r.status_code == 403, (method, path, r.status_code, r.text)


async def test_a_sponsor_cannot_key_a_project_they_have_left(client, db, world):
    agent_id = (await _register(client, world["admin"], world["sponsor"], [world["project"]])).json()["id"]
    member = (await db.execute(select(ProjectMember).where(
        ProjectMember.user_id == world["sponsor"].id, ProjectMember.project_id == world["project"].id))).scalar_one()
    await db.delete(member)
    await db.commit()
    r = await _mint(client, world["sponsor"], agent_id, world["project"], ("project:read",))
    assert r.status_code == 403 and "not a member" in r.json()["detail"]


async def test_a_scim_deactivation_of_the_sponsor_revokes_their_agents(client, db, world):
    """E01-S02 AC4 through the directory: SCIM active=false on the sponsor revokes the agent and its keys."""
    from app.services.scim_service import scim_update_user

    agent_id, raw = await _agent_with_key(client, world)
    sponsor_id = world["sponsor"].id
    db.add(IdentityEvent(event_type="SCIM_USER_CREATED", user_id=sponsor_id))  # a SCIM-managed sponsor
    await db.commit()
    await scim_update_user(db, sponsor_id, active=False)
    await db.commit()
    db.expire_all()
    assert (await db.get(User, agent_id)).is_active is False
    keys = (await db.execute(select(ApiKey).where(ApiKey.user_id == agent_id))).scalars().all()
    assert keys and not any(k.is_active for k in keys)
    event = (await db.execute(select(IdentityEvent).where(
        IdentityEvent.user_id == agent_id, IdentityEvent.event_type == "AGENT_SPONSOR_DEACTIVATED"))).scalar_one()
    assert event.actor_id is None and event.detail["reason"] == "sponsor deactivated by SCIM"
