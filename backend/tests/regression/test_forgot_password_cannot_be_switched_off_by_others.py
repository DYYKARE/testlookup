"""Someone who knows an address cannot keep its owner out of self-service password reset.

A self-service request spent every older link and counted against one counter
per mailbox. Three requests from anywhere cancelled the link the owner had
just been mailed and stopped further mail for an hour.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.models.postgres import Base, PasswordResetToken
from app.services import password_reset_service as service
from app.services.account_links_service import (
    FORGOT_LIVE_LINKS,
    FORGOT_PER_EMAIL_PER_HOUR,
    FORGOT_PER_EMAIL_TOTAL_PER_HOUR,
)
from app.services.one_time_tokens import new_token
from tests.test_subject_erasure_service import maker as _sqlite_maker

pytestmark = pytest.mark.regression

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]


class _Redis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, seconds: int) -> None:
        assert seconds == 3600


@pytest.fixture
def redis(monkeypatch) -> _Redis:
    fake = _Redis()
    monkeypatch.setattr("app.db.redis_client.get_redis", lambda: fake)
    return fake


async def test_requests_from_elsewhere_do_not_use_up_the_owners_own(redis) -> None:
    for _ in range(FORGOT_PER_EMAIL_PER_HOUR + 4):
        await service._within_mailbox_limit("Owner@Example.test", "203.0.113.9")
    assert await service._within_mailbox_limit("owner@example.test", "198.51.100.7") is True


async def test_one_address_is_still_limited(redis) -> None:
    answers = [await service._within_mailbox_limit("owner@example.test", "203.0.113.9") for _ in range(6)]
    assert answers == [True] * FORGOT_PER_EMAIL_PER_HOUR + [False] * (6 - FORGOT_PER_EMAIL_PER_HOUR)


async def test_a_mailbox_has_a_ceiling_across_addresses(redis) -> None:
    sent = 0
    for n in range(40):
        sent += await service._within_mailbox_limit("owner@example.test", f"203.0.113.{n}")
    assert sent == FORGOT_PER_EMAIL_TOTAL_PER_HOUR


async def test_the_limiter_fails_closed_without_redis(monkeypatch) -> None:
    def broken():
        raise ConnectionError("down")

    monkeypatch.setattr("app.db.redis_client.get_redis", broken)
    assert await service._within_mailbox_limit("owner@example.test", "203.0.113.9") is False


async def _live(maker: Any, user_id: uuid.UUID) -> list[str]:
    async with maker.session() as db:
        rows = (
            await db.execute(
                select(PasswordResetToken.token_hash).where(
                    PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None)
                )
            )
        ).scalars().all()
    return list(rows)


async def _seed(maker: Any, user_id: uuid.UUID, age_minutes: int) -> str:
    _, token_hash = new_token()
    now = datetime.now(timezone.utc)
    async with maker.session() as db:
        await db.execute(
            Base.metadata.tables["password_reset_tokens"].insert().values(
                id=uuid.uuid4(), user_id=user_id, token_hash=token_hash,
                expires_at=now + timedelta(minutes=60), created_at=now - timedelta(minutes=age_minutes),
            )
        )
        await db.commit()
    return token_hash


async def test_a_self_service_request_keeps_the_newest_links(maker) -> None:
    assert "password_reset_tokens" in maker.created
    user = SimpleNamespace(id=uuid.uuid4())
    oldest = await _seed(maker, user.id, 30)
    owners = await _seed(maker, user.id, 20)
    newer = await _seed(maker, user.id, 10)

    async with maker.session() as db:
        await service.create_password_reset_token(db, user, keep_live=FORGOT_LIVE_LINKS)
        await db.commit()

    live = await _live(maker, user.id)
    assert len(live) == FORGOT_LIVE_LINKS == 3
    assert owners in live and newer in live and oldest not in live


async def test_an_administrators_link_still_replaces_every_older_one(maker) -> None:
    user = SimpleNamespace(id=uuid.uuid4())
    for age in (30, 20, 10):
        await _seed(maker, user.id, age)

    async with maker.session() as db:
        await service.create_password_reset_token(db, user, issued_by=SimpleNamespace(id=None))
        await db.commit()

    assert len(await _live(maker, user.id)) == 1


def test_the_self_service_path_asks_for_the_kept_links() -> None:
    import inspect

    source = inspect.getsource(service.stage_forgot_token)
    assert "keep_live=FORGOT_LIVE_LINKS" in source
    assert "_within_mailbox_limit(email, request_ip)" in source
