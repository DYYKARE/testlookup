"""Live connections are limited before sign-in, and live SSE streams per person.

The socket limits counted registered (signed-in) sockets only, so any number
could be opened and held for the sign-in timeout. A member could open any
number of SSE streams, each a 500-message queue fed on every event.
"""
from __future__ import annotations

import inspect
import uuid
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.routers import live, stream
from app.routers.live import ConnectionManager

PROJECT = str(uuid.uuid4())


def _socket() -> AsyncMock:
    return AsyncMock()


@pytest.mark.asyncio
async def test_sockets_that_have_not_signed_in_are_counted(monkeypatch) -> None:
    monkeypatch.setattr(settings, "WS_MAX_PENDING_CONNECTIONS", 3)
    manager = ConnectionManager()
    held = [_socket() for _ in range(3)]
    assert [await manager.accept(PROJECT, ws) for ws in held] == [True, True, True]

    refused = _socket()
    assert await manager.accept(PROJECT, refused) is False
    refused.accept.assert_not_awaited()
    refused.close.assert_awaited_once()
    assert refused.close.await_args.kwargs["code"] == 1013

    manager.settle(held[0])
    assert manager.pending_connections == 2
    assert await manager.accept(PROJECT, _socket()) is True


@pytest.mark.asyncio
async def test_a_path_that_is_not_a_project_id_is_refused_before_the_handshake() -> None:
    manager = ConnectionManager()
    socket = _socket()
    assert await manager.accept("not-a-uuid", socket) is False
    socket.accept.assert_not_awaited()
    assert manager.pending_connections == 0


def test_the_endpoint_settles_the_socket_whatever_sign_in_did() -> None:
    source = inspect.getsource(live)
    at = source.index("session = await _authenticate_ws(websocket, project_id)")
    assert "finally:\n        manager.settle(websocket)" in source[at:at + 200]
    assert live.WS_AUTH_TIMEOUT_SECONDS <= 5


def test_a_person_holds_a_bounded_number_of_sse_streams() -> None:
    slots = stream.SSE_SLOTS
    slots.clear()
    try:
        person = uuid.uuid4()
        granted = [slots.acquire(person) for _ in range(slots.per_user)]
        assert granted == [None] * slots.per_user
        assert slots.acquire(person) == "too_many_streams"
        assert slots.acquire(uuid.uuid4()) is None
        slots.release(person)
        assert slots.acquire(person) is None
    finally:
        slots.clear()


def test_the_sse_endpoint_takes_and_returns_a_slot() -> None:
    source = inspect.getsource(stream)
    assert "refusal = SSE_SLOTS.acquire(stream_user_id)" in source
    assert source.count("SSE_SLOTS.release(stream_user_id)") == 2
    assert "status_code=429 if refusal == \"too_many_streams\" else 503" in source
