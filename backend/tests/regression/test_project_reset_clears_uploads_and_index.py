"""A project reset also removes the runs' uploaded originals and search-index entries.

The reset deleted the run rows and their MongoDB documents. The objects the
runs had uploaded, and the runs' entries in the search index, were never
visited, and with the run rows gone nothing could find them again: "wipe
project data" kept the unredacted uploads for good.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import project_reset_stores as stores


def _db_with_runs(rows):
    result = SimpleNamespace(all=lambda: list(rows))
    return SimpleNamespace(execute=AsyncMock(return_value=result))


@pytest.mark.asyncio
async def test_every_run_contributes_its_own_prefix_and_a_stored_one_inside_the_project():
    project = uuid.uuid4()
    plain, legacy = uuid.uuid4(), uuid.uuid4()
    found = await stores.collect(
        _db_with_runs([(plain, None), (legacy, f"{project}/old-layout/")]), project
    )

    assert found["run_ids"] == [str(plain), str(legacy)]
    assert found["prefixes"] == [
        f"uploads/{project}/{plain}/",
        f"uploads/{project}/{legacy}/",
        f"{project}/old-layout/",
    ]
    assert found["refused"] == []


@pytest.mark.asyncio
async def test_a_stored_prefix_outside_the_project_is_reported_and_never_queued():
    project, other, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = [(run, "uploads/shared/"), (uuid.uuid4(), f"uploads/{other}/x/")]

    found = await stores.collect(_db_with_runs(rows), project)

    assert found["refused"] == ["uploads/shared/", f"uploads/{other}/x/"]
    assert all(p.startswith(f"uploads/{project}/") for p in found["prefixes"])


def test_the_work_is_cut_into_pieces_that_together_hold_everything_once():
    run_ids = [str(n) for n in range(stores.RUNS_PER_TASK * 2 + 5)]
    prefixes = [f"p{n}/" for n in range(len(run_ids) + 7)]

    pieces = stores.batches({"run_ids": run_ids, "prefixes": prefixes, "refused": []})

    assert len(pieces) == 3
    assert [r for piece in pieces for r in piece["run_ids"]] == run_ids
    assert [p for piece in pieces for p in piece["prefixes"]] == prefixes
    assert all(len(piece["run_ids"]) <= stores.RUNS_PER_TASK for piece in pieces)


def test_nothing_to_remove_queues_nothing():
    assert stores.batches({}) == []
    assert stores.batches({"run_ids": [], "prefixes": [], "refused": ["uploads/shared/"]}) == []


@pytest.fixture()
def storage(monkeypatch):
    provider = SimpleNamespace(delete_prefix=AsyncMock(return_value=3))
    monkeypatch.setattr("app.db.storage.get_storage_provider", lambda: provider)
    return provider


@pytest.fixture()
def index(monkeypatch):
    purge = AsyncMock(return_value=11)
    monkeypatch.setattr("app.services.semantic_search.purge_runs_documents", purge)
    return purge


@pytest.mark.asyncio
async def test_the_task_deletes_the_objects_and_the_index_entries(storage, index):
    project, run = uuid.uuid4(), uuid.uuid4()
    prefix = f"uploads/{project}/{run}/"

    counts = await stores.purge(project, [str(run)], [prefix])

    storage.delete_prefix.assert_awaited_once_with(prefix)
    index.assert_awaited_once_with(str(project), [str(run)], execute=True)
    assert counts == {
        "prefixes": 1,
        "prefixes_skipped": 0,
        "objects_deleted": 3,
        "object_errors": 0,
        "search_index_documents": 11,
    }


@pytest.mark.asyncio
async def test_the_task_checks_again_that_a_prefix_lies_inside_the_project(storage, index):
    project, other = uuid.uuid4(), uuid.uuid4()
    outside = [
        "uploads/shared/",
        f"uploads/{other}/run/",
        f"uploads/{project}x/run/",
        f"uploads/{project}/../{other}/",
        "",
        None,
    ]

    counts = await stores.purge(project, [], outside)

    storage.delete_prefix.assert_not_awaited()
    assert counts["prefixes_skipped"] == len(outside)
    assert counts["objects_deleted"] == 0


@pytest.mark.asyncio
async def test_one_failing_prefix_does_not_stop_the_rest_and_an_unreachable_index_is_not_zero(
    storage, index
):
    project = uuid.uuid4()
    storage.delete_prefix.side_effect = [RuntimeError("down"), 4]
    index.side_effect = RuntimeError("index down")

    counts = await stores.purge(
        project, ["r"], [f"uploads/{project}/a/", f"uploads/{project}/b/"]
    )

    assert counts["object_errors"] == 1
    assert counts["objects_deleted"] == 4
    assert counts["search_index_documents"] is None


async def _reset_through_the_route(monkeypatch, result, delay):
    from app.routers import projects as route
    from app.worker import tasks

    monkeypatch.setattr(route, "get_mongo_db", lambda: object())
    monkeypatch.setattr(route, "reset_project", AsyncMock(return_value=result))
    monkeypatch.setattr(tasks.purge_reset_run_stores, "delay", delay)
    project_id = uuid.uuid4()
    response = await route.reset_project_data(
        project_id=project_id,
        payload=SimpleNamespace(confirmation_name="Payments", mode="runs"),
        db=SimpleNamespace(get=AsyncMock(return_value=None)),
        current_user=SimpleNamespace(id=uuid.uuid4(), full_name="Ada", email=None),
    )
    return project_id, response


@pytest.mark.asyncio
async def test_the_route_queues_the_removal_after_the_reset_and_keeps_the_list_out_of_the_reply(
    monkeypatch,
):
    delay = MagicMock()
    pending = {"run_ids": ["r1"], "prefixes": ["uploads/p/r1/"], "refused": []}
    result = {"mode": "runs", "deleted": {"test_runs": 1}, "documents": None, "stores_pending": pending}

    project_id, response = await _reset_through_the_route(monkeypatch, result, delay)

    delay.assert_called_once_with(str(project_id), ["r1"], ["uploads/p/r1/"])
    assert "stores_pending" not in response


@pytest.mark.asyncio
async def test_a_broker_that_is_down_does_not_fail_a_reset_that_already_committed(monkeypatch):
    delay = MagicMock(side_effect=ConnectionError("broker down"))
    pending = {"run_ids": ["r1"], "prefixes": ["uploads/p/r1/"], "refused": []}
    result = {"mode": "runs", "deleted": {"test_runs": 1}, "documents": None, "stores_pending": pending}

    _, response = await _reset_through_the_route(monkeypatch, result, delay)

    assert response["deleted"] == {"test_runs": 1}


def test_the_task_has_a_queue():
    from app.worker.celery_app import DEFAULT_QUEUE, celery_app

    routes = celery_app.conf.task_routes
    assert routes["app.worker.tasks.purge_reset_run_stores"] == {"queue": DEFAULT_QUEUE}
