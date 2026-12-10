"""A write is committed BEFORE the response is sent.

``get_db`` commits in the teardown of a ``yield`` dependency, and FastAPI runs
request-scoped teardown after ``await response(scope, receive, send)``. So the
client used to hold its 201 before the row was committed, and with several
gunicorn workers the next request -- served by another worker -- could miss it:
release journey TL-ADMIN-001 read a webhook 404 straight after creating it.

These tests drive the real ``get_db`` and the real middleware through a raw
ASGI call, recording the order of what reaches the client against what reaches
the session. The first group uses a real SQLAlchemy session on SQLite and
checks the row from a second connection at the moment the status line goes out.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import postgres
from app.db.postgres import get_db
from app.middleware.commit_before_response import CommitBeforeResponseMiddleware


async def _call(app: Any, send: Any, *, method: str = "POST", path: str = "/things") -> None:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }

    delivered = False

    async def receive() -> dict:
        # The body once, then a client that stays connected: a streaming
        # response listens for a disconnect while it sends, and must not get one.
        nonlocal delivered
        if delivered:
            await asyncio.Event().wait()
        delivered = True
        return {"type": "http.request", "body": b"", "more_body": False}

    await app(scope, receive, send)


def _wrapped(app: FastAPI) -> Any:
    """The app as production serves it: the commit middleware around the router."""
    app.add_middleware(CommitBeforeResponseMiddleware)
    return app


# ── A real session: is the row visible to ANOTHER connection when the status goes out? ──


@pytest.fixture
async def sqlite_factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'race.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE things (name TEXT PRIMARY KEY)"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(postgres, "get_session_factory", lambda: factory)
    yield factory
    await engine.dispose()


async def _visible_elsewhere(factory: Any) -> list[str]:
    async with factory() as other:
        return list((await other.execute(text("SELECT name FROM things ORDER BY name"))).scalars())


async def test_row_is_committed_when_the_status_line_is_sent(sqlite_factory):
    app = FastAPI()

    @app.post("/things", status_code=201)
    async def create(db: AsyncSession = Depends(get_db)) -> dict:
        await db.execute(text("INSERT INTO things (name) VALUES ('hook')"))
        return {"name": "hook"}

    seen_at_start: list[list[str]] = []
    statuses: list[int] = []

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
            # What a second worker's connection would read at this instant.
            seen_at_start.append(await _visible_elsewhere(sqlite_factory))

    await _call(_wrapped(app), send)

    assert statuses == [201]
    assert seen_at_start == [["hook"]], "the 201 left before the row was committed"


async def test_a_streamed_body_still_has_its_session_and_its_writes_commit(sqlite_factory):
    """The session outlives the early commit: a generator that reads or writes
    through it keeps working, and the teardown commit keeps what it wrote."""
    app = FastAPI()

    @app.get("/things")
    async def stream(db: AsyncSession = Depends(get_db)) -> StreamingResponse:
        await db.execute(text("INSERT INTO things (name) VALUES ('before')"))

        async def body():
            yield b"a"
            await db.execute(text("INSERT INTO things (name) VALUES ('during')"))
            names = (await db.execute(text("SELECT count(*) FROM things"))).scalar_one()
            yield str(names).encode()

        return StreamingResponse(body())

    seen_at_start: list[list[str]] = []
    chunks: list[bytes] = []

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            seen_at_start.append(await _visible_elsewhere(sqlite_factory))
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await _call(_wrapped(app), send, method="GET")

    assert seen_at_start == [["before"]]
    assert b"".join(chunks) == b"a2"
    assert await _visible_elsewhere(sqlite_factory) == ["before", "during"]


# ── A recording session: exact ordering, and what a failed commit does ──


class _RecordingSession:
    def __init__(self, events: list[str], *, commit_error: Exception | None = None, active: bool = True):
        self.events = events
        self.commit_error = commit_error
        self.is_active = active
        self.info: dict = {}

    async def __aenter__(self) -> "_RecordingSession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def commit(self) -> None:
        self.events.append("commit")
        if self.commit_error is not None:
            raise self.commit_error

    async def rollback(self) -> None:
        self.events.append("rollback")

    async def close(self) -> None:
        self.events.append("close")


def _recording_app(monkeypatch, session: _RecordingSession, handler: Any = None) -> FastAPI:
    monkeypatch.setattr(postgres, "get_session_factory", lambda: lambda: session)
    app = FastAPI()

    async def default(db: Any = Depends(get_db)) -> dict:
        session.events.append("handler")
        return {"ok": True}

    app.post("/things", status_code=201)(handler or default)
    return app


def _recorder(events: list[str], out: dict | None = None) -> Any:
    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            events.append(f"start:{message['status']}")
        elif message["type"] == "http.response.body":
            events.append("body")
            if out is not None:
                out["body"] = out.get("body", b"") + message.get("body", b"")

    return send


async def test_commit_precedes_the_response_start(monkeypatch):
    events: list[str] = []
    app = _wrapped(_recording_app(monkeypatch, _RecordingSession(events)))

    await _call(app, _recorder(events))

    assert events.index("commit") < events.index("start:201")
    # Teardown still commits (a no-op unless the response wrote more) and closes.
    assert events == ["handler", "commit", "start:201", "body", "commit", "close"]


async def test_without_the_middleware_the_commit_comes_after_the_response(monkeypatch):
    """The framework behaviour this fix exists for. If FastAPI ever moves
    request-scoped teardown ahead of the response, this fails and the
    middleware can go."""
    events: list[str] = []
    app = _recording_app(monkeypatch, _RecordingSession(events))

    await _call(app, _recorder(events))

    assert events == ["handler", "start:201", "body", "commit", "close"]


async def test_a_failed_commit_is_a_500_not_a_201(monkeypatch):
    """Before: the client got its 201 and the commit failed afterwards, so the
    API confirmed a write it then lost. Now nothing has been sent yet, so the
    failure is the answer."""
    events: list[str] = []
    session = _RecordingSession(events, commit_error=RuntimeError("commit refused"))
    app = _wrapped(_recording_app(monkeypatch, session))

    with pytest.raises(RuntimeError, match="commit refused"):
        # Starlette's ServerErrorMiddleware sends the 500, then re-raises for the server log.
        await _call(app, _recorder(events))

    assert "start:201" not in events
    assert events == ["handler", "commit", "rollback", "close", "start:500", "body"]


async def test_an_error_response_from_the_handler_is_not_committed(monkeypatch):
    """An exception leaves through ``get_db`` first (rollback), so by the time
    the error response starts there is no session left to commit."""
    from fastapi import HTTPException

    events: list[str] = []
    session = _RecordingSession(events)

    async def refuse(db: Any = Depends(get_db)) -> dict:
        raise HTTPException(status_code=409, detail="no")

    app = _wrapped(_recording_app(monkeypatch, session, refuse))
    await _call(app, _recorder(events))

    assert events == ["rollback", "close", "start:409", "body"]


async def test_a_session_awaiting_rollback_is_left_to_teardown(monkeypatch):
    """A handler that swallowed a database error and returned its own response
    keeps that response: committing such a session can only raise, and the
    teardown has always been where that surfaced."""
    events: list[str] = []
    session = _RecordingSession(events, active=False)

    async def answer(db: Any = Depends(get_db)) -> JSONResponse:
        return JSONResponse({"detail": "duplicate"}, status_code=409)

    app = _wrapped(_recording_app(monkeypatch, session, answer))
    out: dict = {}
    await _call(app, _recorder(events, out))

    assert events[:2] == ["start:409", "body"]
    assert json.loads(out["body"]) == {"detail": "duplicate"}


async def test_staged_metrics_are_emitted_with_the_early_commit(monkeypatch):
    from app.services import test_management_metrics_service as metrics

    emitted: list[str] = []
    monkeypatch.setattr(metrics, "_emit_counter", lambda name, values: emitted.append(name))
    events: list[str] = []
    session = _RecordingSession(events)
    session.info[metrics._QUEUE_KEY] = [("tm_case_created", {})]
    order: list[str] = []

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            order.append(f"emitted={emitted}")

    await _call(_wrapped(_recording_app(monkeypatch, session)), send)

    assert order == ["emitted=['tm_case_created']"]
    assert emitted == ["tm_case_created"], "emitted once, not again at teardown"


async def test_get_db_outside_a_request_is_unchanged(monkeypatch):
    """No middleware, no registry: a direct caller gets the plain commit-at-exit."""
    events: list[str] = []
    monkeypatch.setattr(postgres, "get_session_factory", lambda: lambda: _RecordingSession(events))

    async for _ in get_db():
        events.append("use")

    assert events == ["use", "commit", "close"]


# ── Wiring: the real app, and where the middleware sits ──


def test_the_app_registers_it_innermost():
    """Innermost matters: its ``send`` then runs in the endpoint's own task,
    never beside it. Two middlewares outside it are ``BaseHTTPMiddleware``s,
    which run the app in a separate task; a commit from there could overlap a
    streamed body still using the session."""
    from app.main import app

    assert app.user_middleware[-1].cls is CommitBeforeResponseMiddleware
