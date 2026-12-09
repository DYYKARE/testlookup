"""
Shared fixtures for API integration tests.

These tests differ from the unit tests under ``tests/`` in two ways:

1. They run real HTTP requests through the FastAPI app (router + middleware
   + dependency injection + Pydantic validation) via httpx + ASGITransport,
   rather than calling service functions directly.

2. The DB layer is NOT mocked at the call site — instead, FastAPI's
   ``dependency_overrides`` swap ``get_db`` (and the auth deps) for fakes
   that the test controls. This exercises the dispatch path while keeping
   the test hermetic (no real Postgres, no real Redis).

Why this style instead of a real DB:

- The repo's deployment uses Postgres-specific types (UUID, JSONB, INTERVAL).
  Standing up a sqlite-with-shims session for every test is brittle, and
  testcontainers-postgres is too heavy for fast feedback.
- The unit tests under ``tests/`` already exercise SQL correctness deeply
  (analyzer, services, query helpers). Integration tests focus on the layer
  the unit tests skip: HTTP semantics, auth wiring, validation, and routing.

Skip strategy:

- The whole package is skipped if ``jwt`` (PyJWT)/``asyncpg`` are missing locally
  (same pattern as the existing tests in this repo). All integration tests
  therefore run in Docker CI and skip on bare local checkouts.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

# Tolerate missing heavy deps at import time — individual test files use
# pytest.importorskip("...") at module top so they skip cleanly. The
# conftest itself MUST NOT raise Skipped during collection or pytest will
# error out instead of skipping. We import lazily inside fixtures.
try:
    from httpx import ASGITransport, AsyncClient
    from app.core.deps import (
        get_accessible_project_ids,
        get_api_key_context,
        get_current_active_user,
        get_current_user,
        get_current_user_or_api_key,
        get_db,
    )
    from app.main import app
    from app.models.postgres import UserRole
    HAVE_INTEGRATION_DEPS = True
except Exception:  # noqa: BLE001 — any import failure should disable, not crash
    HAVE_INTEGRATION_DEPS = False
    UserRole = None  # type: ignore[assignment]


# ── Shared clients do not cross modules ─────────────────────────────────────


def _drop_cached_service_clients() -> None:
    """Forget the app's cached Valkey pool and MongoDB client.

    Both are module globals bound to the event loop that first used them. A
    test module that leaves one behind hands the next module a client whose
    loop has closed: its ``close_redis()`` then fails with "Event loop is
    closed" and Motor writes fail (``write_failed=True``). Each file passed on
    its own; run together, 8 errors and failures came from this (the full
    integration directory against real services, 2026-11-26). The worker's
    loop runner closes the same three clients after every loop; this is the
    test suite's equivalent at a module boundary.

    Motor's ``close()`` is synchronous and safe without a loop. The Valkey pool
    cannot be closed once its loop is gone, so it is dropped; its sockets close
    when it is collected.
    """
    try:
        import app.db.mongo as mongo
        import app.db.redis_client as redis_client
    except Exception:  # noqa: BLE001 - an import-broken tree fails elsewhere
        return
    if mongo._client is not None:
        try:
            mongo._client.close()
        finally:
            mongo._client = None
    redis_client._client = None
    redis_client._pool = None


@pytest.fixture(autouse=True, scope="module")
def _service_clients_start_and_end_with_the_module() -> Iterator[None]:
    _drop_cached_service_clients()
    yield
    _drop_cached_service_clients()


# ── Test user factory ───────────────────────────────────────────────────────


def make_user(
    *,
    role=None,
    is_active: bool = True,
    must_change_password: bool = False,
    user_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    """Build a stand-in for app.models.postgres.User with the fields routers read."""
    from datetime import datetime, timezone
    if role is None and HAVE_INTEGRATION_DEPS:
        role = UserRole.QA_ENGINEER
    role_value = role.value if hasattr(role, "value") else str(role) if role else "QA_ENGINEER"
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=user_id or uuid.uuid4(),
        # Use a non-reserved domain (example.com) so pydantic's email-validator
        # accepts it — ``.local`` is special-use per IETF and some newer
        # email-validator versions reject it during serialization/parsing.
        email=f"user-{uuid.uuid4().hex[:6]}@example.com",
        username=f"user_{uuid.uuid4().hex[:6]}",
        full_name="Test User",
        hashed_password="$2b$fake",
        role=role_value,
        is_active=is_active,
        must_change_password=must_change_password,
        # The lockout fields the signed-in password routes read and count on.
        locked_until=None,
        failed_login_attempts=0,
        avatar_color=None,
        created_at=now,
        updated_at=now,
    )


# ── Fake DB session ─────────────────────────────────────────────────────────


class FakeAsyncSession:
    """
    Minimal AsyncSession stand-in for FastAPI dependency overrides.

    Each test installs its own scripted return values via
    ``set_execute_results([...])``. The session records mutations
    (add/delete/commit/rollback/flush) so tests can assert on them.
    """

    def __init__(self):
        self._results: list = []
        self._result_idx = 0
        self.added: list = []
        self.deleted: list = []
        self.committed = 0
        self.rolled_back = 0
        self.flushed = 0

    def set_execute_results(self, results: list) -> None:
        """Each entry is what ``await db.execute(...)`` should return next."""
        self._results = list(results)
        self._result_idx = 0

    async def execute(self, _stmt, _params=None):
        if self._result_idx >= len(self._results):
            # Default: empty result with the most-common method shape.
            r = MagicMock()
            r.scalar_one_or_none = MagicMock(return_value=None)
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
            r.scalar = MagicMock(return_value=None)
            r.all = MagicMock(return_value=[])
            r.first = MagicMock(return_value=None)
            return r
        result = self._results[self._result_idx]
        self._result_idx += 1
        return result

    def add(self, obj):
        # Real PostgreSQL fills server-default columns (``id``, ``created_at``,
        # ``updated_at``, ``is_active``, etc.) on INSERT; the fake session must
        # mimic that so FastAPI's ``response_model`` serialization doesn't see
        # ``None`` values for non-optional fields. We only populate attributes
        # that already exist on the ORM instance and are currently ``None``,
        # so this is a no-op for anything the caller already set explicitly.
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        for attr, default in (
            ("id", uuid.uuid4()),
            ("created_at", now),
            ("updated_at", now),
            ("is_active", True),
        ):
            if hasattr(obj, attr) and getattr(obj, attr, None) is None:
                try:
                    setattr(obj, attr, default)
                except Exception:  # noqa: BLE001 — some mapped attrs reject assignment
                    pass
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rolled_back += 1

    async def flush(self):
        self.flushed += 1

    async def refresh(self, _obj):
        # Noop — ``add`` already applied the fake server defaults so the
        # instance is ready for response_model serialization.
        pass

    def begin_nested(self):
        sp = AsyncMock()
        sp.__aenter__ = AsyncMock(return_value=sp)
        sp.__aexit__ = AsyncMock(return_value=False)
        return sp


def fake_execute_result(
    *,
    scalar=None,
    scalars_all=None,
    all_=None,
    first=None,
    rowcount=0,
):
    """Convenience builder for one ``await db.execute(...)`` call."""
    r = MagicMock()
    r.scalar_one_or_none = MagicMock(return_value=scalar)
    r.scalar = MagicMock(return_value=scalar)
    r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=scalars_all or [])))
    r.all = MagicMock(return_value=all_ or [])
    r.first = MagicMock(return_value=first)
    r.rowcount = rowcount
    return r


# ── HTTP client + dependency override fixtures ──────────────────────────────


@pytest.fixture
def fake_db() -> FakeAsyncSession:
    return FakeAsyncSession()


@pytest.fixture
def override_db(fake_db: FakeAsyncSession) -> Iterator[FakeAsyncSession]:
    """Override ``get_db`` to yield the fake session for the test's lifetime."""
    if not HAVE_INTEGRATION_DEPS:
        pytest.skip("integration deps not installed")

    async def _get_db():
        yield fake_db
    app.dependency_overrides[get_db] = _get_db
    try:
        yield fake_db
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def auth_as(monkeypatch):
    """
    Factory that installs auth dependency overrides for a given user.

    Usage::

        async def test_x(client, auth_as):
            user = auth_as(role=UserRole.ADMIN)
            resp = await client.get("/api/v1/auth/me")

    In addition to swapping the FastAPI dependencies, the factory patches
    ``app.core.deps.get_accessible_project_ids`` directly because
    ``resolve_project_scope`` calls it as a regular Python function — the
    FastAPI ``dependency_overrides`` map only substitutes DI resolutions, not
    direct imports. Without the monkeypatch, the real implementation queries
    the DB and returns empty, so every non-admin test sees 403.
    """
    if not HAVE_INTEGRATION_DEPS:
        pytest.skip("integration deps not installed")

    installed: list = []

    def _install(
        *,
        role=None,
        is_active: bool = True,
        accessible_projects: set[uuid.UUID] | None = None,
        bound_project_id: uuid.UUID | None = None,
    ):
        if role is None:
            role = UserRole.QA_ENGINEER
        user = make_user(role=role, is_active=is_active)
        if bound_project_id is not None:
            # What _validate_api_key does for a project-scoped key: the binding
            # travels on the user object, where every dependency reads it. It
            # used to reach only get_api_key_context, so a test passing
            # bound_project_id got a user no other dependency saw as bound.
            from app.core.deps import (
                CREDENTIAL_KIND_API_KEY,
                _bind_api_key_project,
                _bind_credential_kind,
            )

            _bind_api_key_project(user, bound_project_id)
            _bind_credential_kind(user, CREDENTIAL_KIND_API_KEY)
        else:
            # A signed-in person, as get_current_user marks one: the password
            # routes and logout refuse a credential of any other (or unknown) kind.
            from app.core.deps import CREDENTIAL_KIND_JWT, _bind_credential_kind

            _bind_credential_kind(user, CREDENTIAL_KIND_JWT)

        async def _current():
            return user

        async def _current_active():
            # Mirror ``get_current_active_user``: reject inactive users with
            # a 403 instead of silently returning them. Tests that pass
            # ``is_active=False`` rely on this guard.
            if not user.is_active:
                from fastapi import HTTPException, status as _s
                raise HTTPException(
                    status_code=_s.HTTP_403_FORBIDDEN,
                    detail="Inactive user",
                )
            return user

        async def _accessible(_db, _user):
            # ADMIN sees everything (None); others see the supplied set.
            if role == UserRole.ADMIN:
                return None
            return accessible_projects or set()

        async def _api_key_ctx():
            return user, bound_project_id

        # ``get_current_user_or_api_key`` is injected as a router-level
        # dependency on every PROTECTED router by bootstrap.py. Without an
        # override it runs on every request to a protected path, reads a
        # missing Authorization header, and returns 401 before the handler
        # ever gets to its own auth dep. Override it too.
        app.dependency_overrides[get_current_user] = _current
        app.dependency_overrides[get_current_active_user] = _current_active
        app.dependency_overrides[get_current_user_or_api_key] = _current_active
        app.dependency_overrides[get_accessible_project_ids] = _accessible
        app.dependency_overrides[get_api_key_context] = _api_key_ctx

        # Also patch the direct import so ``resolve_project_scope`` (which
        # calls get_accessible_project_ids as a regular function) sees the
        # same scripted accessible set as the DI path. Monkeypatch's cleanup
        # runs at fixture teardown.
        monkeypatch.setattr(
            "app.core.deps.get_accessible_project_ids", _accessible
        )

        async def _holds_role(_db, _user, project_id, min_role, permission=None):
            # The fixture's meaning of "accessible": the user is a member of those
            # projects with the same role as on the instance. The upload routes ask
            # for the role in the project (``ensure_ingest_role_in_project``), and
            # like the scope lookup above that is a direct call, not a dependency.
            from app.core.deps import _role_at_least

            if role == UserRole.ADMIN:
                return True
            return project_id in (accessible_projects or set()) and _role_at_least(role, min_role)

        monkeypatch.setattr("app.core.deps.holds_role_for_project_write", _holds_role)
        installed.append(user)
        return user

    yield _install

    for dep in (
        get_current_user,
        get_current_active_user,
        get_current_user_or_api_key,
        get_accessible_project_ids,
        get_api_key_context,
    ):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
async def client(override_db):
    """
    HTTPX AsyncClient bound to the FastAPI app via ASGITransport.

    No real network — requests go through the in-process middleware stack.
    base_url is required by httpx but the host portion is meaningless here.
    """
    if not HAVE_INTEGRATION_DEPS:
        pytest.skip("integration deps not installed")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
