"""An open live connection is checked again; it does not run on its handshake alone.

A WebSocket or SSE stream validated its token and project access once. A
revoked token, a deactivated account or a removed member kept receiving the
project's events until the token expired.
"""
from __future__ import annotations

import inspect
import time
import uuid
from unittest.mock import AsyncMock

import pytest

from app.routers import live, stream
from app.routers.live import WsSession, _recheck_open_socket

PROJECT = str(uuid.uuid4())


def _session(checked_seconds_ago: float) -> WsSession:
    return WsSession(
        user_id=uuid.uuid4(), user_name="dana", token_exp=time.time() + 600,
        token="header.payload.signature", checked_at=time.time() - checked_seconds_ago,
    )


@pytest.fixture
def validator(monkeypatch) -> AsyncMock:
    mock = AsyncMock(return_value=(object(), time.time() + 600, None))
    monkeypatch.setattr(live, "_validate_token_and_membership", mock)
    return mock


@pytest.mark.asyncio
async def test_a_recently_checked_socket_is_not_checked_again(validator) -> None:
    assert await _recheck_open_socket(_session(5), PROJECT) is None
    validator.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_socket_is_checked_once_the_interval_has_passed(validator) -> None:
    session = _session(live.WS_REVALIDATE_SECONDS + 1)
    assert await _recheck_open_socket(session, PROJECT) is None
    validator.assert_awaited_once()
    assert validator.await_args.args == ("header.payload.signature", uuid.UUID(PROJECT))
    assert time.time() - session.checked_at < 5


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [
    (4401, "Token revoked - sign in again"),
    (4401, "User not found or inactive"),
    (4403, "Not a member of this project"),
])
async def test_a_revoked_token_a_deactivated_account_and_a_removed_member_close_it(validator, refusal) -> None:
    validator.return_value = (None, None, refusal)
    assert await _recheck_open_socket(_session(live.WS_REVALIDATE_SECONDS + 1), PROJECT) == refusal


@pytest.mark.asyncio
async def test_an_outage_of_the_revocation_store_does_not_disconnect_viewers(validator) -> None:
    validator.return_value = (None, None, (1013, "Cannot verify the token right now - retry shortly"))
    session = _session(live.WS_REVALIDATE_SECONDS + 1)
    assert await _recheck_open_socket(session, PROJECT) is None
    assert time.time() - session.checked_at < 5, "tried again at the next interval, not on every loop"


def test_the_socket_loop_rechecks_and_a_refresh_replaces_the_token() -> None:
    source = inspect.getsource(live)
    assert "no_longer_allowed = await _recheck_open_socket(session, project_id)" in source
    assert 'session.token = msg["token"]' in source
    assert "token=msg[\"token\"]" in source
    assert "token" not in repr(_session(0)).replace("token_exp", ""), "the token must not appear in a repr"


def test_the_sse_stream_rechecks_on_the_same_interval() -> None:
    source = inspect.getsource(stream)
    assert "if not await _stream_still_allowed(token, project_uuid):" in source
    assert '{"type": "access_revoked"}' in source
    assert stream.SSE_REVALIDATE_SECONDS == live.WS_REVALIDATE_SECONDS


@pytest.mark.asyncio
async def test_the_sse_check_keeps_the_stream_through_an_outage_only(monkeypatch) -> None:
    from app.core import session_tokens

    class _Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr("app.db.postgres.AsyncSessionLocal", lambda: _Db())

    def refusing(status_code: int):
        async def _refuse(_token, _db):
            raise session_tokens.SessionTokenRefused(
                session_tokens.REASON_REVOKED_TOKEN, status_code=status_code, detail="x"
            )
        return _refuse

    monkeypatch.setattr(session_tokens, "authenticate_access_token", refusing(401))
    assert await stream._stream_still_allowed("t", uuid.uuid4()) is False
    monkeypatch.setattr(session_tokens, "authenticate_access_token", refusing(503))
    assert await stream._stream_still_allowed("t", uuid.uuid4()) is True
