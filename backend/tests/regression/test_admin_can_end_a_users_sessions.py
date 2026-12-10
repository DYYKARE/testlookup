"""An administrator can sign a person out everywhere without deactivating them.

Deactivating the account was the only lever an administrator had over
somebody's sessions. For a suspected session takeover that is the wrong tool:
it also switches off the person's API keys for good and locks them out.
"""
# ruff: noqa: F811 - the fixtures are imported from the rotation tests and named again as arguments
from __future__ import annotations

import pytest

pytest.importorskip("aiosqlite")

from sqlalchemy import select  # noqa: E402

from app.core.security import create_access_token  # noqa: E402
from app.db.postgres import Base  # noqa: E402
from app.models.postgres import AccessAuditLog, ApiKey, RefreshTokenRecord, User, UserRole  # noqa: E402
from tests.test_security_refresh_rotation import (  # noqa: E402,F401 - fixtures
    _assert_refused,
    _login,
    _redis,
    _refresh,
    _session_issuer_clock,
    _user,
    client,
    sessions,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def audited(sessions):
    """The auth harness plus the access-audit table the route writes to."""
    async with sessions.kw["bind"].begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[AccessAuditLog.__table__])
    return sessions


async def _admin_headers(sessions) -> dict:
    admin = await _user(sessions, "ends-admin")
    async with sessions() as db:
        row = await db.get(User, admin.id)
        row.role = UserRole.ADMIN.value
        await db.commit()
    return {"Authorization": f"Bearer {create_access_token(str(admin.id))}"}


async def test_every_session_ends_and_the_account_and_keys_stay(client, audited):
    person = await _user(audited, "ends-ada")
    laptop, phone = await _login(client, person), await _login(client, person)
    async with audited() as db:
        db.add(ApiKey(user_id=person.id, name="ci", key_hash="h" * 64, key_hint="qai_…", is_active=True))
        await db.commit()

    resp = await client.post(
        f"/api/v1/users/{person.id}/revoke-sessions", headers=await _admin_headers(audited)
    )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"sessions_ended": 2, "api_keys_revoked": 0}
    _assert_refused(await _refresh(client, laptop))
    _assert_refused(await _refresh(client, phone))
    async with audited() as db:
        assert (await db.get(User, person.id)).is_active is True
        assert (await db.execute(select(ApiKey.is_active))).scalar_one() is True
        assert list((await db.execute(select(RefreshTokenRecord).where(
            RefreshTokenRecord.user_id == person.id))).scalars()) == []
        entry = (await db.execute(select(AccessAuditLog))).scalar_one()
    assert entry.action == "sessions_revoked" and entry.target_user_id == person.id
    # The person is not locked out: a fresh sign-in works.
    assert await _login(client, person)


async def test_the_keys_go_too_when_asked(client, audited):
    person = await _user(audited, "ends-bo")
    await _login(client, person)
    async with audited() as db:
        db.add(ApiKey(user_id=person.id, name="ci", key_hash="k" * 64, key_hint="qai_…", is_active=True))
        await db.commit()

    resp = await client.post(
        f"/api/v1/users/{person.id}/revoke-sessions",
        json={"include_api_keys": True},
        headers=await _admin_headers(audited),
    )

    assert resp.json() == {"sessions_ended": 1, "api_keys_revoked": 1}
    async with audited() as db:
        assert (await db.execute(select(ApiKey.is_active))).scalar_one() is False


async def test_only_an_administrator_may_do_it(client, audited):
    person = await _user(audited, "ends-cy")
    other = await _user(audited, "ends-di")
    token = await _login(client, person)

    resp = await client.post(
        f"/api/v1/users/{person.id}/revoke-sessions",
        headers={"Authorization": f"Bearer {create_access_token(str(other.id))}"},
    )

    assert resp.status_code == 403, resp.text
    assert (await _refresh(client, token)).status_code == 200


async def test_an_unknown_account_is_a_404(client, audited):
    import uuid

    resp = await client.post(
        f"/api/v1/users/{uuid.uuid4()}/revoke-sessions", headers=await _admin_headers(audited)
    )
    assert resp.status_code == 404
