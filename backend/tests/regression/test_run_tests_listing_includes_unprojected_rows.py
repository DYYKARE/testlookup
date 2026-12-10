"""``GET /runs/{id}/tests`` lists a live run's tests that are not stored yet.

A live run's tests reach ``test_cases`` one batch per drainer commit, and a
closed session's last batches wait for the persist task. The run's counters
already include every test. The listing used to read the live buffer only
when Postgres had no row at all for the run, so with one of two batches
stored it answered ``total: 1`` for a run that reports 2 tests (release
journey TL-SDK-002, playwright, hosted run 47965631983).

Now the buffered tests that have no stored row follow the stored rows, and the
total covers both. These tests drive ``list_run_test_cases`` with a stored
page and a buffer, and check the pages and totals a client would read.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.runs_service as rs

RUN_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
CLASS = "release.Spec"


def _fingerprint(name: str, class_name: str = CLASS) -> str:
    return hashlib.md5(f"{name}:{class_name}".encode()).hexdigest()


def _event(name: str, status: str = "PASSED") -> str:
    return json.dumps(
        {"test_name": name, "status": status, "class_name": CLASS, "suite_name": "Release"}
    )


def _redis(entries: list[str]) -> AsyncMock:
    redis = AsyncMock()
    redis.xrange = AsyncMock(return_value=[])
    redis.lrange = AsyncMock(return_value=entries)
    return redis


def _db(stored_fingerprints: list[str]) -> AsyncMock:
    """A session whose fingerprint lookup answers ``stored_fingerprints``."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = stored_fingerprints
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


async def _list(stored_page, stored_total, entries, stored_fingerprints, *, page=1, size=50, **filters):
    pages = -(-stored_total // size)
    db = _db(stored_fingerprints)
    with patch.object(rs, "paginate_query", new=AsyncMock(return_value=(stored_page, stored_total, pages))), \
         patch("app.db.redis_client.get_redis", return_value=_redis(entries)):
        return await rs.list_run_test_cases(db, RUN_ID, page, size, **filters), db


@pytest.mark.asyncio
async def test_a_half_projected_run_lists_both_tests():
    """One batch stored, one still buffered: the run reports 2, the list has 2."""
    stored = MagicMock(name="stored releasefail")
    (items, total, pages), _ = await _list(
        [stored], 1,
        [_event("releasefail", "FAILED"), _event("releasepass")],
        [_fingerprint("releasefail")],
    )

    assert total == 2 and pages == 1
    assert items[0] is stored
    assert [row["test_name"] for row in items[1:]] == ["releasepass"]
    assert items[1]["test_run_id"] == RUN_ID and items[1]["status"] == "PASSED"


@pytest.mark.asyncio
async def test_a_buffered_event_of_a_stored_test_is_not_listed_twice():
    """Between the drainer's commit and its trim the same event is in both."""
    stored = MagicMock()
    (items, total, _), _ = await _list([stored], 1, [_event("releasefail", "FAILED")], [_fingerprint("releasefail")])

    assert (items, total) == ([stored], 1)


@pytest.mark.asyncio
async def test_unprojected_tests_follow_the_stored_pages():
    """3 stored and 2 buffered at 2 a page: the stored pages keep their rows,
    the buffered tests fill the rest, and no test is repeated or dropped."""
    buffer = [_event("x-one"), _event("x-two")]
    stored = [MagicMock(name=f"stored-{n}") for n in range(3)]

    (first, total, pages), _ = await _list(stored[:2], 3, buffer, [], page=1, size=2)
    (second, _, _), _ = await _list(stored[2:], 3, buffer, [], page=2, size=2)
    (third, _, _), _ = await _list([], 3, buffer, [], page=3, size=2)

    assert (total, pages) == (5, 3)
    assert first == stored[:2]
    assert second[0] is stored[2] and [row["test_name"] for row in second[1:]] == ["x-one"]
    assert [row["test_name"] for row in third] == ["x-two"]


@pytest.mark.asyncio
async def test_the_stored_lookup_ignores_the_status_filter():
    """A stored FAILED row whose newer PASSED execution is buffered must not
    appear under ``status=PASSED`` as an extra test: whether a test is stored
    is asked by fingerprint alone."""
    stored = MagicMock()
    (items, total, _), db = await _list(
        [stored], 1, [_event("retried", "PASSED")], [_fingerprint("retried")], status="PASSED",
    )

    assert (items, total) == ([stored], 1)
    statement = str(db.execute.await_args.args[0])
    assert "test_fingerprint" in statement and "status" not in statement.split("WHERE", 1)[1]


@pytest.mark.asyncio
async def test_a_fully_stored_run_is_the_stored_result_unchanged():
    stored_result = ([MagicMock()], 1, 1)
    with patch.object(rs, "paginate_query", new=AsyncMock(return_value=stored_result)), \
         patch("app.db.redis_client.get_redis", return_value=_redis([])):
        db = _db([])
        out = await rs.list_run_test_cases(db, RUN_ID, 1, 50)

    assert out == stored_result
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_redis_down_is_the_stored_result_not_an_error():
    stored_result = ([MagicMock()], 1, 1)

    def refuse():
        raise RuntimeError("redis down")

    with patch.object(rs, "paginate_query", new=AsyncMock(return_value=stored_result)), \
         patch("app.db.redis_client.get_redis", side_effect=refuse):
        out = await rs.list_run_test_cases(_db([]), RUN_ID, 1, 50)

    assert out == stored_result
