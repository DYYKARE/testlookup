"""Deactivating an account revokes its credentials; it does not pause them.

Was: ``is_active = False`` was the whole of a deactivation. Every refresh
token, every access token already issued and every API key was left in place,
so flipping the flag back — by an administrator, or by a directory that
re-provisions the person — brought all of them back to life, including any that
had been stolen before the account was switched off.

Now the three deactivation paths (``PATCH /users/{id}/status``,
``PATCH /users/{id}`` and SCIM) write the access-token cutoff, delete the
sessions and switch the keys off in the transaction that flips the flag, and
clear cached streaming credentials and open live sessions after it commits.
The SCIM path is covered end to end in ``tests/test_scim_delete_erasure.py``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.postgres import Base, UserRole
from app.models.schemas import UpdateUserProfileRequest, UpdateUserStatusRequest
from app.routers import users as users_router
from app.services import user_lockout
from tests.test_subject_erasure_service import _user
from tests.test_subject_erasure_service import maker as _sqlite_maker
from tests.test_subject_erasure_service import world as _sqlite_world

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]
world = pytest.fixture(name="world")(_sqlite_world.__wrapped__)  # type: ignore[attr-defined]

KEYS = Base.metadata.tables["api_keys"]
SESSIONS = Base.metadata.tables["refresh_token_records"]


@pytest.fixture
def side_effects(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What reaches the stores outside the transaction, in order."""
    seen: list[Any] = []

    async def _cutoff(user_id: uuid.UUID, db: Any = None) -> None:
        seen.append(("cutoff", user_id, db is not None))

    async def _forget(key_hash: str) -> None:
        seen.append(("forget", key_hash))

    async def _end_sessions(user_id: uuid.UUID) -> int:
        seen.append(("live", user_id))
        return 0

    monkeypatch.setattr("app.core.token_revocation.revoke_all_user_tokens", _cutoff)
    monkeypatch.setattr("app.services.live_event_authz.forget_streaming_key_hash", _forget)
    monkeypatch.setattr("app.services.stream_service.revoke_session_tokens_for_user", _end_sessions)
    return seen


async def _seed(maker: Any, user_id: uuid.UUID, tag: str) -> None:
    now = datetime.now(timezone.utc)
    async with maker.session() as db:
        await db.execute(SESSIONS.insert().values(
            id=uuid.uuid4(), user_id=user_id, jti_hash=(tag * 64)[:64], issued_at=now, expires_at=now))
        await db.execute(KEYS.insert().values(
            id=uuid.uuid4(), user_id=user_id, name="ci", key_hash=f"hash-{tag}", key_hint="tl_zz", scopes=[],
            is_active=True))
        await db.execute(KEYS.insert().values(
            id=uuid.uuid4(), user_id=user_id, name="old", key_hash=f"hash-{tag}-old", key_hint="tl_yy", scopes=[],
            is_active=False))
        await db.commit()


async def _state(maker: Any, user_id: uuid.UUID) -> tuple[int, list[bool]]:
    async with maker.session() as db:
        sessions = (await db.execute(
            select(func.count()).select_from(SESSIONS).where(SESSIONS.c.user_id == user_id))).scalar()
        keys = (await db.execute(
            select(KEYS.c.is_active).where(KEYS.c.user_id == user_id).order_by(KEYS.c.name))).scalars().all()
        return int(sessions or 0), list(keys)


async def _second_admin(maker: Any) -> Any:
    """The acting administrator; ``world.admin`` stays, so the last-admin guard is satisfied."""
    admin = _user(UserRole.ADMIN, "zqxwroot")
    async with maker.session() as db:
        db.add(admin)
        await db.commit()
    return admin


async def test_the_helper_revokes_only_the_named_person(maker: Any, world: SimpleNamespace,
                                                        side_effects: list[Any]) -> None:
    subject, bystander = world.subject, world.admin
    await _seed(maker, subject.id, "a")
    await _seed(maker, bystander.id, "b")

    async with maker.session() as db:
        revoked = await user_lockout.stage_credential_revocation(db, subject.id)
        # Nothing outside the transaction has been touched yet: a rollback must leave no trace.
        assert side_effects == [("cutoff", subject.id, True)]
        await db.commit()
    await user_lockout.finish_credential_revocation(revoked)

    assert revoked.sessions == 1 and revoked.key_hashes == ("hash-a",)   # the already-inactive key is not re-listed
    assert await _state(maker, subject.id) == (0, [False, False])
    assert await _state(maker, bystander.id) == (1, [True, False])
    assert side_effects == [("cutoff", subject.id, True), ("forget", "hash-a"), ("live", subject.id)]


async def test_the_after_commit_half_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("cache unreachable")

    monkeypatch.setattr("app.services.live_event_authz.forget_streaming_key_hash", _down)
    monkeypatch.setattr("app.services.stream_service.revoke_session_tokens_for_user", _down)
    await user_lockout.finish_credential_revocation(
        user_lockout.RevokedCredentials(user_id=uuid.uuid4(), sessions=1, key_hashes=("h",)))
    await user_lockout.finish_credential_revocation(None)


@pytest.mark.parametrize("route", ["status", "profile"])
async def test_an_admin_deactivation_revokes_and_reactivation_restores_nothing(
    maker: Any, world: SimpleNamespace, side_effects: list[Any], route: str,
) -> None:
    subject, admin = world.subject, await _second_admin(maker)
    await _seed(maker, subject.id, "a")

    async def _set_active(value: bool) -> None:
        async with maker.session() as db:
            if route == "status":
                await users_router.update_user_status(
                    user_id=subject.id, payload=UpdateUserStatusRequest(is_active=value), db=db, current_user=admin)
            else:
                await users_router.update_user_profile(
                    user_id=subject.id, payload=UpdateUserProfileRequest(is_active=value), db=db, current_user=admin)

    await _set_active(False)
    assert await _state(maker, subject.id) == (0, [False, False])
    assert side_effects == [("cutoff", subject.id, True), ("forget", "hash-a"), ("live", subject.id)]

    await _set_active(True)                                   # the account comes back; its old credentials do not
    assert await _state(maker, subject.id) == (0, [False, False])
    assert len(side_effects) == 3                             # re-activation revokes nothing further


async def test_an_edit_that_leaves_the_account_active_revokes_nothing(
    maker: Any, world: SimpleNamespace, side_effects: list[Any],
) -> None:
    subject, admin = world.subject, await _second_admin(maker)
    await _seed(maker, subject.id, "a")
    async with maker.session() as db:
        await users_router.update_user_profile(
            user_id=subject.id, payload=UpdateUserProfileRequest(full_name="Renamed Person"), db=db,
            current_user=admin)
    assert await _state(maker, subject.id) == (1, [True, False])
    assert side_effects == []
