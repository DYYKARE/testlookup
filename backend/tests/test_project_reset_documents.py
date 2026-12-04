"""W32 F-7: ``retention_service.delete_project_run_documents`` — the project
reset's Mongo phase, driven from ``_MONGO_PLANS``.

A fake Mongo records every ``delete_many`` filter; a fake session answers the
three Postgres reads (run ids, pipeline ids, live-session ids) and streams the
project's case ids in pages.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from types import SimpleNamespace

import pytest

from app.services import retention_service
from app.services.retention_service import _MONGO_PLANS, delete_project_run_documents


class _Collection:
    def __init__(self, name: str, mongo: "_Mongo"):
        self._name = name
        self._mongo = mongo

    async def delete_many(self, flt):
        values = list(next(
            cond["$in"]
            for cond in flt.values()
            if isinstance(cond, dict) and "$in" in cond
        ))
        self._mongo.calls[self._name].append(values)
        self._mongo.filters[self._name].append(flt)
        return SimpleNamespace(deleted_count=len(values))


class _Mongo:
    def __init__(self):
        self.calls: dict[str, list[list[str]]] = defaultdict(list)
        self.filters: dict[str, list[dict]] = defaultdict(list)

    def __getitem__(self, name: str) -> _Collection:
        return _Collection(name, self)


class _Stream:
    def __init__(self, pages):
        self._pages = pages
        self.sizes: list[int] = []

    async def partitions(self, size):
        self.sizes.append(size)
        for page in self._pages:
            yield list(page)


class _Db:
    def __init__(self, *, runs, pipelines=(), sessions=(), case_pages=()):
        self._runs = list(runs)
        self._pipelines = list(pipelines)
        self._sessions = [
            value if isinstance(value, tuple) else (value, str(value))
            for value in sessions
        ]
        self.stream = _Stream(case_pages)
        self.streamed: list[object] = []
        self.sql: list[str] = []

    async def execute(self, stmt):
        sql = str(stmt)
        self.sql.append(sql)
        if "agent_pipeline_runs" in sql:
            rows = self._pipelines
        elif "live_sessions" in sql:
            rows = self._sessions
        else:
            rows = self._runs
        return SimpleNamespace(
            all=lambda: list(rows),
            scalars=lambda: SimpleNamespace(all=lambda: list(rows)),
        )

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def stream_scalars(self, stmt):
        self.streamed.append(stmt)
        return self.stream


def _keys_by_attr(runs, pipelines, sessions=()):
    run_strs = [str(r) for r in runs]
    return {
        "raw_run_strs": run_strs,
        "purge_run_strs": run_strs,
        "audit_run_strs": run_strs,
        "raw_live_session_ids": [str(session_id) for session_id in sessions],
        "audit_pipeline_strs": [str(p) for p in pipelines],
    }


@pytest.mark.asyncio
async def test_every_run_keyed_collection_is_deleted_in_500_id_chunks():
    runs = [uuid.uuid4() for _ in range(1200)]
    pipelines = [uuid.uuid4() for _ in range(1200)]
    db, mongo = _Db(runs=runs, pipelines=pipelines, sessions=runs), _Mongo()

    counts = await delete_project_run_documents(db, mongo, project_id=uuid.uuid4())

    expected = _keys_by_attr(runs, pipelines, runs)
    run_keyed = [(c, a) for c, _f, a in _MONGO_PLANS if a != "purge_tc_strs"]
    assert run_keyed, "the table has run-keyed collections"
    for collection, attr in run_keyed:
        calls = mongo.calls[collection]
        wanted_ids = expected[attr]
        if collection == retention_service._PIPELINE_EVENT_LOG:
            wanted_ids = [*wanted_ids, *expected["audit_run_strs"]]
        assert [len(c) for c in calls] == [500, 500, 200] * (len(wanted_ids) // 1200), collection
        assert sorted(v for c in calls for v in c) == sorted(wanted_ids), collection
        assert counts[collection] == len(wanted_ids), collection


@pytest.mark.asyncio
async def test_the_case_keyed_collection_takes_streamed_case_ids_page_by_page():
    runs = [uuid.uuid4() for _ in range(3)]
    pages = [[uuid.uuid4() for _ in range(n)] for n in (4, 4, 2)]
    db, mongo = _Db(runs=runs, case_pages=pages), _Mongo()

    counts = await delete_project_run_documents(
        db, mongo, project_id=uuid.uuid4(), case_chunk=4
    )

    case_keyed = [c for c, _f, a in _MONGO_PLANS if a == "purge_tc_strs"]
    assert case_keyed, "the table has a case-keyed collection"
    run_strs = {str(r) for r in runs}
    for collection in case_keyed:
        calls = mongo.calls[collection]
        assert calls == [[str(tc) for tc in page] for page in pages]
        assert not run_strs & {v for c in calls for v in c}, "never run ids"
        assert counts[collection] == 10
    assert db.stream.sizes == [4]
    assert len(db.streamed) == 1
    assert db.streamed[0].get_execution_options()["yield_per"] == 4


@pytest.mark.asyncio
async def test_only_server_session_ids_are_used_for_live_events():
    project_id = uuid.uuid4()
    runs = [uuid.uuid4(), uuid.uuid4()]
    db, mongo = _Db(runs=runs, sessions=runs), _Mongo()

    await delete_project_run_documents(db, mongo, project_id=project_id)

    live = [c for c, _f, a in _MONGO_PLANS if a == "raw_live_session_ids"]
    assert live, "the table has the live-events collection"
    for collection in live:
        sent = [v for c in mongo.calls[collection] for v in c]
        assert sorted(sent) == sorted(str(r) for r in runs)
        assert mongo.filters[collection] == [{
            "project_id": str(project_id),
            "retention_scope": "project_session",
            "session_id": {"$in": sorted(str(r) for r in runs)},
        }]


@pytest.mark.asyncio
async def test_the_result_has_a_key_for_every_mongo_plans_collection():
    runs = [uuid.uuid4() for _ in range(2)]
    pipelines = [uuid.uuid4()]
    pages = [[uuid.uuid4()]]
    db, mongo = _Db(
        runs=runs,
        pipelines=pipelines,
        sessions=runs,
        case_pages=pages,
    ), _Mongo()

    counts = await delete_project_run_documents(db, mongo, project_id=uuid.uuid4())

    # Iterate the table (declaration is not emission): every entry is reached.
    expected = _keys_by_attr(runs, pipelines, runs)
    assert set(counts) == {c for c, _f, _a in retention_service._MONGO_PLANS}
    for collection, _f, attr in retention_service._MONGO_PLANS:
        want = 1 if attr == "purge_tc_strs" else len(expected[attr])
        if collection == retention_service._PIPELINE_EVENT_LOG:
            want += len(expected["audit_run_strs"])
        assert counts[collection] == want, collection
        assert mongo.calls[collection], f"{collection} was never visited"


@pytest.mark.asyncio
async def test_zero_runs_make_no_mongo_call():
    db, mongo = _Db(runs=[], pipelines=[uuid.uuid4()], case_pages=[[uuid.uuid4()]]), _Mongo()

    counts = await delete_project_run_documents(db, mongo, project_id=uuid.uuid4())

    assert counts == {c: 0 for c, _f, _a in _MONGO_PLANS}
    assert dict(mongo.calls) == {}
    assert db.streamed == []
    assert len(db.sql) == 1, "only the run-id read"
