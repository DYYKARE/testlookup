"""A person's recent searches are part of their data: exported, erased, registered.

Was: ``search:recent:{user_id}`` — the one place the raw text of a search is
kept server-side — was in neither the personal-data export nor the erasure, and
the data registry did not list it. A person searched for a colleague's name,
was erased the next day, and the query text stayed readable in Redis for up to
30 days under their retained id. The live-view session marker
(``testlookup:ws_audit:{user_id}:{project_id}``) was the second user-keyed key
the registry had missed.

Now the export carries ``recent_searches.json``, the erasure's Redis phase
deletes both keys, and both are in the registry.
"""
from __future__ import annotations

import fnmatch
import json
import uuid
from typing import Any

import pytest

from app.services import search_recents
from app.services import subject_erasure_service as erasure
from app.services import subject_export_service as export
from app.services.subject_data_inventory import INVENTORY

USER = uuid.UUID("0a0a0000-0000-4000-8000-00000000beef")
OTHER = uuid.UUID("0b0b0000-0000-4000-8000-00000000cafe")
PROJECT = "7c7c0000-0000-4000-8000-000000000001"
ENTRY = {"q": "zqxw colleague name", "scope": "all", "mode": "keyword", "project_id": None, "result_count": 3,
         "counts_exact": True, "ts": "2026-12-01T09:00:00+00:00"}


class FakeRedis:
    """The few commands the export and the erasure use, over a dict."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = dict(data)

    async def lrange(self, key: str, start: int, stop: int) -> list[Any]:
        values = list(self.data.get(key, []))
        return values[start:] if stop == -1 else values[start:stop + 1]

    async def aclose(self) -> None:
        self.closed = True

    async def smembers(self, key: str) -> set[Any]:
        return set(self.data.get(key, ()))

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    async def scan_iter(self, match: str, count: int = 10):  # noqa: ANN201
        for key in [k for k in self.data if fnmatch.fnmatchcase(k, match)]:
            yield key


def _world() -> FakeRedis:
    stored = json.dumps(ENTRY)
    return FakeRedis({
        f"search:recent:{USER}": [stored, "not json"],
        f"testlookup:ws_audit:{USER}:{PROJECT}": "{}",
        f"membership:{USER}": "[]",
        f"cache:user:{USER}:projects": "[]",
        f"auth:tokens_valid_from:{USER}": "1",                    # registered keep_record: stays
        f"search:recent:{OTHER}": [stored],                       # someone else's: stays
        f"testlookup:ws_audit:{OTHER}:{PROJECT}": "{}",
    })


def test_both_keys_are_in_the_registry() -> None:
    by_key = {location.key: location for location in INVENTORY}
    for key in ("redis:search:recent:{id}", "redis:testlookup:ws_audit:{id}:*"):
        assert by_key[key].store == "redis" and by_key[key].erase == "delete"
    assert search_recents.recent_key("{id}") == "search:recent:{id}"


async def test_the_redis_phase_deletes_them_and_nobody_elses() -> None:
    redis = _world()
    counts = await erasure.run_redis_phase(user_id=USER, redis=redis)
    assert counts["redis:search:recent:{id}"] == 1
    assert counts["redis:testlookup:ws_audit:{id}:*"] == 1
    # The acceptance criterion: no key names the person except the registered keep_record ones.
    assert [key for key in redis.data if str(USER) in key] == [f"auth:tokens_valid_from:{USER}"]
    assert f"search:recent:{OTHER}" in redis.data and f"testlookup:ws_audit:{OTHER}:{PROJECT}" in redis.data
    again = await erasure.run_redis_phase(user_id=USER, redis=redis)      # idempotent
    assert again["redis:search:recent:{id}"] == 0


async def test_the_export_member_carries_the_stored_searches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search_recents, "one_off_redis", _world)
    body = json.loads(await export.recent_searches_member(USER))
    assert body == {"available": True, "searches": [ENTRY]}               # the malformed entry is skipped
    nobody = json.loads(await export.recent_searches_member(uuid.uuid4()))
    assert nobody == {"available": True, "searches": []}


async def test_the_export_read_uses_its_own_connection_and_closes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """It must not bind the process-wide client: the export runs on a worker's short-lived event loop."""
    from app.db import redis_client

    made: list[FakeRedis] = []

    def _one_off() -> FakeRedis:
        made.append(_world())
        return made[-1]

    def _shared() -> Any:
        raise AssertionError("the export read must not use the shared client")

    monkeypatch.setattr(search_recents, "one_off_redis", _one_off)
    monkeypatch.setattr(search_recents, "get_redis", _shared)
    before = redis_client._client
    await export.recent_searches_member(USER)
    assert len(made) == 1 and made[0].closed is True
    assert redis_client._client is before


async def test_the_export_says_so_when_the_store_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down() -> Any:
        raise ConnectionError("redis unreachable")

    monkeypatch.setattr(search_recents, "one_off_redis", _down)
    body = json.loads(await export.recent_searches_member(USER))
    assert body == {"available": False, "searches": []}


def test_the_archive_readme_names_the_member() -> None:
    assert export.RECENT_SEARCHES_MEMBER in export.README_TEXT
