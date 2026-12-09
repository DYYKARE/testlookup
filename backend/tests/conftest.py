"""Shared pytest fixtures."""
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("OTEL_ENABLED", "false")
# The suite runs with no environment variables, so in development mode with the
# placeholder JWT_SECRET_KEY. The API's startup guard refuses that combination
# (``Settings.development_startup_refusal``); tests that run the real lifespan
# opt in the way a throwaway local process would. ``setdefault``: a test of the
# guard itself sets the value it needs.
os.environ.setdefault("ALLOW_INSECURE_DEV_SECRETS", "true")

# ``Settings.DATABASE_URL`` is the one field with no usable default (""), and
# ``app/db/postgres.py`` parses it at *import* time. Unset, the whole suite dies
# at collection with ``ArgumentError: Could not parse SQLAlchemy URL from string
# ''`` — six files, 26 failures, none of them about the code under test. CI
# exports a URL in the workflow, so CI never saw it; only a local run without
# the Docker stack did, which made "the suite is green" mean different things in
# the two places.
#
# ``setdefault``, so a real URL (CI, Docker, ``tests/integration/``) still wins.
# The host is deliberately ``.invalid`` — an RFC 6761 TLD guaranteed never to
# resolve. Unit tests only need this to *parse*; pointing it at localhost would
# risk a stray test opening a real connection to a developer's own database.
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://testlookup:testlookup@db.invalid:5432/testlookup_test",
)


def _give_uuid_columns_text_affinity_on_sqlite() -> None:
    """A PostgreSQL ``UUID`` column must not read a numeric-looking id back as a number on SQLite.

    The models use ``postgresql.UUID(as_uuid=True)``. On the in-memory SQLite databases many tests build,
    that type is emitted as the column type ``UUID``, a name SQLite gives NUMERIC affinity. A random
    ``uuid4`` whose 32 hex characters are all digits (or digits around a single ``e``) is then stored as
    a number, comes back as a float, and SQLAlchemy's ``uuid.UUID(value)`` fails with ``'float' object has
    no attribute 'replace'`` -- about once in a million ids, so a rare red CI run in whichever test drew
    it (seen in ``test_project_data_download.py``). Declared as ``CHAR(32)`` the column has TEXT affinity
    and every id round-trips. Only the DDL SQLite sees changes; PostgreSQL is untouched.
    """
    from sqlalchemy.dialects.postgresql import UUID as _PostgresUUID
    from sqlalchemy.ext.compiler import compiles

    @compiles(_PostgresUUID, "sqlite")
    def _uuid_as_text(_type, _compiler, **_kwargs):  # noqa: ANN001, ANN202
        return "CHAR(32)"


_give_uuid_columns_text_affinity_on_sqlite()


def _make_celery_fail_fast_without_a_broker() -> None:
    """A missing Redis must fail the dispatch, not retry it forever.

    The local suite must run with no live services (no Redis, no database;
    ``architecture/DEVELOPER_GUIDE.md`` §6), and every call site that dispatches a Celery task wraps it in
    ``try/except`` on that basis. Celery's Redis **result backend** breaks
    the assumption: ``apply_async`` calls ``ResultConsumer.on_task_call``,
    which enters ``kombu.utils.functional.retry_over_time`` and reconnects
    with no retry ceiling. Nothing is ever raised, so the ``except`` never
    runs and the test blocks at zero CPU indefinitely.

    That is exactly how ``test_release_link_canonical_uuid`` hung the whole
    suite at ~18% on a machine with no local Redis — a hang, not a failure,
    so it produced no output to diagnose.

    The hang is specifically ``ResultConsumer.consume_from`` subscribing to the
    result pubsub channel. Nothing in the unit suite asserts on that
    subscription, so making it a no-op costs nothing and lets ``apply_async``
    fall through to the broker publish, which *does* raise promptly and is
    caught by the handlers that already wrap every dispatch.

    Tuning ``retry_policy`` instead does not work — verified, not assumed. With
    the flat transport options bounded the run still hung, because celery reads
    a *nested* ``retry_policy`` key and the result consumer holds its own
    connection either way.

    This only changes behaviour when there is no broker to talk to; with Redis
    up, the consumer has nothing to retry and nothing here matters.
    """
    try:
        from celery.backends.redis import ResultConsumer
    except Exception:  # pragma: no cover - celery not installed locally
        return

    ResultConsumer.consume_from = lambda self, task_id: None


_make_celery_fail_fast_without_a_broker()


def pytest_collection_modifyitems(config, items):
    """Apply coarse-grained markers from test location/name."""
    integration_marker = pytest.mark.integration
    live_marker = pytest.mark.live
    for item in items:
        path = str(item.path).replace("\\", "/")
        if "/tests/integration/" in path:
            item.add_marker(integration_marker)
        if path.endswith("/tests/test_performance_budgets_live.py"):
            item.add_marker(integration_marker)
            item.add_marker(live_marker)


@pytest.fixture
def upload_receipt_store(monkeypatch):
    """In-memory receipt seam for HTTP tests that replace the PostgreSQL database."""
    from app.services import upload_receipts
    from app.worker import upload_receipts as boundary

    rows = {}

    async def reserve(*, task_id, run_id, project_id, kind, storage_key, task_kwargs, **_fields):
        row = SimpleNamespace(
            task_id=UUID(task_id), run_id=UUID(run_id), project_id=UUID(project_id),
            kind=kind, storage_key=storage_key, task_kwargs=dict(task_kwargs),
            state="pending", status_payload={}, created_at=datetime.now(timezone.utc),
            payload_ready_at=None, completed_at=None, payload_deleted_at=None,
        )
        rows[task_id] = row
        return row

    async def mark_ready(task_id):
        rows[task_id].payload_ready_at = datetime.now(timezone.utc)

    async def read(task_id):
        return rows.get(task_id)

    async def read_from_session(_db, task_id):
        return rows.get(task_id)

    monkeypatch.setattr(boundary, "reserve_upload", reserve)
    monkeypatch.setattr(boundary, "acquire_upload_lock", AsyncMock(return_value=object()))
    monkeypatch.setattr(boundary, "release_upload_lock", AsyncMock())
    monkeypatch.setattr(boundary, "mark_payload_ready", mark_ready)
    monkeypatch.setattr(boundary, "read_upload", read)
    monkeypatch.setattr(upload_receipts, "get_receipt", read_from_session)
    return rows


@dataclass
class FakeExecuteResult:
    """Small helper that mimics SQLAlchemy execute results."""

    scalar_value: object = None
    one_value: object = None
    all_value: object = None
    fetchall_value: object = None

    def scalar(self):
        return self.scalar_value

    def scalar_one_or_none(self):
        return self.scalar_value

    def one(self):
        return self.one_value

    def all(self):
        return self.all_value or []

    def fetchall(self):
        return self.fetchall_value or []


class FakeRedis:
    """In-memory async Redis-like store for unit tests.

    P5-1: Now tracks TTL via ``_expiry`` dict so that ``set(..., ex=N)``
    and ``setex()`` behave correctly — expired keys return None from
    ``get()`` instead of silently succeeding.
    """

    def __init__(self):
        self._data: dict[str, object] = {}
        self._expiry: dict[str, float] = {}

    def _is_expired(self, key: str) -> bool:
        # ``>=``, not ``>``. A key set with ``ex=0`` gets an expiry of exactly
        # ``time.monotonic()``, so a strict ``>`` leaves it alive until the
        # clock ticks past that instant. On Windows the monotonic clock has
        # ~15.6ms granularity while the tests waited 10ms, so "expired"
        # depended on whether the clock happened to tick -- roughly 2 failures
        # in 12 runs of test_phase5_hardening.py on unchanged code, always on
        # the slower runs. At the boundary the key IS expired.
        if key in self._expiry and time.monotonic() >= self._expiry[key]:
            self._data.pop(key, None)
            self._expiry.pop(key, None)
            return True
        return False

    async def get(self, key: str):
        if self._is_expired(key):
            return None
        return self._data.get(key)

    async def set(self, key: str, value, ex=None):
        if isinstance(value, str):
            value = value.encode()
        self._data[key] = value
        if ex is not None:
            self._expiry[key] = time.monotonic() + ex
        elif key in self._expiry:
            del self._expiry[key]
        return True

    async def setex(self, key: str, ttl: int, value):
        """SET with mandatory TTL (Redis SETEX command)."""
        return await self.set(key, value, ex=ttl)

    async def expire(self, key: str, seconds: int) -> bool:
        """Set or refresh TTL on an existing key."""
        if key in self._data:
            self._expiry[key] = time.monotonic() + seconds
            return True
        return False

    async def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            if self._data.pop(key, None) is not None:
                count += 1
            self._expiry.pop(key, None)
        return count

    async def exists(self, key: str) -> int:
        if self._is_expired(key):
            return 0
        return 1 if key in self._data else 0

    async def xlen(self, stream: str) -> int:
        """Return length of a stream (stub: always 0)."""
        return 0

    async def scan(self, cursor: int = 0, match: str = "*", count: int = 100):
        """SCAN stub — returns all matching keys in a single pass."""
        import fnmatch
        matched = [k for k in self._data if fnmatch.fnmatch(k, match)]
        return (0, matched)

    def pipeline(self):
        """Return a pipeline stub that collects commands."""
        return _FakePipeline(self)


class _FakePipeline:
    """Minimal pipeline mock for FakeRedis."""

    def __init__(self, redis: FakeRedis):
        self._redis = redis
        self._ops: list = []

    def xadd(self, stream, fields, maxlen=None, approximate=True):
        self._ops.append(("xadd", stream, fields))
        return self

    async def execute(self):
        return [f"msg-{i}" for i in range(len(self._ops))]


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def ns():
    """Convenience namespace factory."""
    return SimpleNamespace


@pytest.fixture(autouse=True, scope="session")
def _activity_live_publish_off():
    """The activity live tail is OFF for the whole session unless a test turns it on.

    ``service.record`` stages each outcome row for a publish after its
    session's commit, and an attempt row publishes after its own commit
    (W21d ACT-02). Off here, no existing test gains a session listener, a
    scheduled task or a Redis call; the live tests set
    ``app.services.activity.live.PUBLISH_ENABLED`` back to True inside the
    test with ``monkeypatch`` (restored to False after it) and assert the
    positive: the recorder saw the row.

    SESSION scope, not function scope: a function fixture is undone between
    tests, so module-scoped fixtures (set up before the first test, torn down
    after the last) ran with publishing ON. In CI, with Redis configured, their
    commits published from the module's loop, which bound the cached Redis pool
    to a loop that then closed; the next fixture's ``close_redis()`` raised
    before it disposed the app engine, and later modules got "Event loop is
    closed" (PR #296's integration job).
    """
    try:
        import app.services.activity.live as live
    except Exception:  # pragma: no cover - an import-broken tree fails elsewhere
        yield
        return
    previous = getattr(live, "PUBLISH_ENABLED", True)
    live.PUBLISH_ENABLED = False
    yield
    live.PUBLISH_ENABLED = previous


@pytest.fixture(autouse=True, scope="session")
def _review_gate_date_unset():
    """The review-gate enforcement date is UNSET (loaded, never expiring) for the session.

    ``report_distribution_policy.gate_enforced()`` reads the env flag OR a
    process snapshot of the instance date (W23c AGT-10), refreshed from Redis /
    Postgres at the top of every policy entry point. Pinned here, no refresh
    runs: the gate modules that flip ``REVIEW_GATE_ENFORCED`` see exactly the
    env flag, and no test gains a Redis call or a second session. SESSION scope
    for the reason ``_activity_live_publish_off`` gives. The review-gate tests
    call ``reset_snapshot_for_tests()`` / ``pin_snapshot_for_tests(<instant>)``
    themselves and pin ``None`` again in their teardown.
    """
    try:
        from app.services import review_gate_setting
    except Exception:  # pragma: no cover - an import-broken tree fails elsewhere
        yield
        return
    review_gate_setting.pin_snapshot_for_tests(None)
    yield
    review_gate_setting.reset_snapshot_for_tests()


@pytest.fixture(autouse=True)
def _close_the_worker_loop_after_each_test():
    """Close the Celery worker loop, and drain what it holds, after each test.

    A worker child keeps one event loop, and every client cached on it, for its
    whole life (``app/worker/loop_runner.py``, re-audit M1). A test process is
    not a worker child: a test that runs a task through the real ``_run_async``
    would otherwise hand its engine and Redis pool, bound to that loop, to the
    next test. Closing it here is what worker shutdown does.
    """
    yield
    import sys

    runner = sys.modules.get("app.worker.loop_runner")
    if runner is not None:
        runner.shutdown_worker_loop()
