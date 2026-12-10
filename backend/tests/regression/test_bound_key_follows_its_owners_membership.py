"""A project-bound API key never reaches further than its owner.

Was: for a read, ``get_accessible_project_ids`` answered ``{bound project}``
for any bound key without asking whether its owner was still a member, and
removing a member left the keys they had bound to the project active. A person
removed from a project kept reading it through such a key on every route that
resolves its scope with ``resolve_project_scope`` (the path guards refused the
same key).

Now a non-administrator's bound key reads its project only while the owner is
a member, and ``DELETE /projects/{p}/members/{u}`` switches off the keys that
person bound to the project, in the same transaction. An administrator needs
no membership, so an administrator's bound key (the usual CI credential) is
unchanged and still costs no lookup.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.deps import _bind_api_key_project, get_accessible_project_ids, resolve_project_scope
from app.models.postgres import Base, UserRole
from app.services import user_lockout
from tests.test_subject_erasure_service import maker as _sqlite_maker
from tests.test_subject_erasure_service import world as _sqlite_world

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]
world = pytest.fixture(name="world")(_sqlite_world.__wrapped__)  # type: ignore[attr-defined]

KEYS = Base.metadata.tables["api_keys"]


class _Db:
    """Answers the one membership lookup; counts how often it is asked."""

    def __init__(self, member: bool) -> None:
        self.member, self.calls = member, 0

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls += 1
        return SimpleNamespace(first=lambda: (uuid.uuid4(),) if self.member else None)


def _bound(role: UserRole, project_id: uuid.UUID) -> Any:
    return _bind_api_key_project(SimpleNamespace(id=uuid.uuid4(), role=role, is_active=True), project_id)


@pytest.mark.parametrize("role", [UserRole.QA_LEAD, UserRole.QA_ENGINEER, UserRole.TESTER, UserRole.VIEWER])
async def test_a_former_members_bound_key_reads_nothing(role: UserRole) -> None:
    project_id = uuid.uuid4()
    user, db = _bound(role, project_id), _Db(member=False)
    assert await get_accessible_project_ids(db, user) == set()
    assert await resolve_project_scope(db, user, None) == (None, set())
    with pytest.raises(HTTPException) as refused:
        await resolve_project_scope(db, user, str(project_id))
    assert refused.value.status_code == 403


@pytest.mark.parametrize("role", [UserRole.QA_LEAD, UserRole.VIEWER])
async def test_a_current_members_bound_key_still_reads_its_project(role: UserRole) -> None:
    project_id = uuid.uuid4()
    user, db = _bound(role, project_id), _Db(member=True)
    assert await get_accessible_project_ids(db, user) == {project_id}
    assert await resolve_project_scope(db, user, str(project_id)) == (project_id, None)
    assert db.calls == 2                                         # asked each time, never remembered


async def test_an_administrators_bound_key_needs_no_membership_and_no_lookup() -> None:
    project_id = uuid.uuid4()
    user, db = _bound(UserRole.ADMIN, project_id), _Db(member=False)
    assert await get_accessible_project_ids(db, user) == {project_id}
    assert db.calls == 0


async def test_removal_revokes_only_the_keys_bound_to_that_project(maker: Any, world: SimpleNamespace) -> None:
    subject, other = world.subject, world.admin
    project, elsewhere = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)

    def _key(owner: uuid.UUID, name: str, bound: uuid.UUID | None, active: bool = True) -> dict[str, Any]:
        return {"id": uuid.uuid4(), "user_id": owner, "name": name, "key_hash": f"hash-{name}", "key_hint": "tl_zz",
                "scopes": [], "is_active": active, "project_id": bound, "created_at": now}

    forgotten: list[str] = []

    async def _forget(key_hash: str) -> None:
        forgotten.append(key_hash)

    patch = pytest.MonkeyPatch()
    patch.setattr("app.services.live_event_authz.forget_streaming_key_hash", _forget)
    try:
        async with maker.session() as db:
            await db.execute(KEYS.insert(), [
                _key(subject.id, "bound-here", project),
                _key(subject.id, "bound-here-old", project, active=False),
                _key(subject.id, "bound-elsewhere", elsewhere),
                _key(subject.id, "unbound", None),
                _key(other.id, "someone-elses", project),
            ])
            await db.commit()
        async with maker.session() as db:
            revoked = await user_lockout.stage_project_key_revocation(db, subject.id, project)
            assert forgotten == []                               # nothing outside the transaction yet
            await db.commit()
        await user_lockout.finish_key_revocation(revoked)
    finally:
        patch.undo()

    async with maker.session() as db:
        state = dict((await db.execute(select(KEYS.c.name, KEYS.c.is_active))).all())
    assert state == {"bound-here": False, "bound-here-old": False, "bound-elsewhere": True, "unbound": True,
                     "someone-elses": True}
    assert revoked.key_hashes == ("hash-bound-here",) and forgotten == ["hash-bound-here"]
