"""Commit the request's database session before the response is sent.

``get_db`` commits when the request's dependencies are torn down, and FastAPI
tears a ``yield`` dependency down only after the response has been sent
(``fastapi.routing.request_response`` awaits ``response(scope, receive, send)``
inside the request's exit stack). A client therefore held its ``201`` before
the row was committed. With several gunicorn workers the next request is
usually served by another process, on another connection, and could read the
resource as missing: release journey TL-ADMIN-001 created a webhook and got a
404 reading it back about once in six tries.

This middleware closes that window without touching any route. ``get_db``
registers its session for the request (``app.db.postgres``); when the first
``http.response.start`` message passes through, the session is committed, and
only then is the message forwarded.

What stays the same:

* The session stays open until teardown, as before. A streamed body, a
  background task or an SSE generator that uses it keeps working, and
  ``get_db`` still commits at exit whatever those wrote after the response
  began. (FastAPI's ``Depends(get_db, scope="function")`` would also commit
  before the response, but it closes the session there, and it is a different
  dependency from a plain ``Depends(get_db)``: any site left unconverted would
  open a second session for the same request.)
* An exception from a handler leaves through ``get_db`` first, which rolls
  back and unregisters; the error response that follows commits nothing.
* A session that already needs a rollback is skipped and left to teardown.

What changes besides the ordering: a commit that fails now fails before
anything was sent, so the client gets a 500 and not a success for a write
that was lost.

Register it FIRST (``add_middleware`` makes each new middleware the outermost,
so the first is the innermost). Its ``send`` then runs in the endpoint's own
task. ``BaseHTTPMiddleware`` runs the app in a separate task, and a commit
issued from outside one could overlap a streamed body still using the session.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.db.postgres import commit_request_sessions, track_request_sessions


class CommitBeforeResponseMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_after_commit(message: Message) -> None:
            if message["type"] == "http.response.start":
                await commit_request_sessions()
            await send(message)

        with track_request_sessions():
            await self.app(scope, receive, send_after_commit)
