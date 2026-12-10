"""Every audit category the dashboard lists returns its events, and the export says when it is cut.

``release`` and ``notification`` were listed and accepted as filters, and no query
read them: the filter answered an empty list, and "All" left the events out. The
CSV export stopped at 5,000 rows with nothing in the file or the response to say so.
"""
from __future__ import annotations

import csv
import inspect
import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.postgres import Base
from app.services import audit_dashboard_service as service
from app.services.audit_dashboard_service import AUDIT_CATEGORIES, query_unified_audit
from tests.test_subject_erasure_service import maker as _sqlite_maker

pytestmark = pytest.mark.regression

maker = pytest.fixture(name="maker")(_sqlite_maker.__wrapped__)  # type: ignore[attr-defined]


async def _insert(maker: Any, table: str, **values: Any) -> None:
    columns = Base.metadata.tables[table].columns
    for column in columns:
        if column.name in values or column.nullable or column.default is not None:
            continue
        if column.server_default is not None or column.primary_key:
            continue
        raise AssertionError(f"{table}.{column.name} needs a value in this test")
    async with maker.session() as db:
        await db.execute(Base.metadata.tables[table].insert().values(**values))
        await db.commit()


@pytest.fixture
async def world(maker: Any) -> SimpleNamespace:
    for table in ("test_runs", "release_decisions", "notification_logs"):
        assert table in maker.created, table
    now = datetime.now(timezone.utc)
    w = SimpleNamespace(P=uuid.uuid4(), Q=uuid.uuid4(), lead=uuid.uuid4(), now=now)
    w.run_p, w.run_q, w.run_plain = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for run, project in ((w.run_p, w.P), (w.run_q, w.Q), (w.run_plain, w.P)):
        await _insert(
            maker, "test_runs", id=run, project_id=project, build_number=f"b-{run.hex[:6]}",
            status="FAILED", created_at=now,
        )
    for run, overridden in ((w.run_p, w.lead), (w.run_q, w.lead), (w.run_plain, None)):
        await _insert(
            maker, "release_decisions", id=uuid.uuid4(), test_run_id=run, recommendation="GO",
            original_recommendation="NO_GO", risk_score=40, overridden_by=overridden,
            human_override="known flaky; password=hunter2secret" if overridden else None,
            created_at=now - timedelta(days=40), updated_at=now - timedelta(minutes=2),
        )
    for project, status in ((w.P, "sent"), (w.P, "failed"), (w.Q, "sent")):
        await _insert(
            maker, "notification_logs", id=uuid.uuid4(), project_id=project, channel="slack",
            event_type="run_failed", title="Run failed", body="3 tests failed", status=status,
            delivery_attempts=1, is_read=False, created_at=now - timedelta(minutes=1),
        )
    return w


async def _feed(maker: Any, **kw: Any) -> dict:
    kw.setdefault("days", 14)
    kw.setdefault("page_size", 50)
    async with maker.session() as db:
        return await query_unified_audit(db, **kw)


def test_every_listed_category_has_a_query_branch() -> None:
    source = inspect.getsource(query_unified_audit)
    for name in AUDIT_CATEGORIES:
        assert f'category == "{name}"' in source, f"{name} is listed and never queried"


async def test_an_override_is_a_release_event_dated_by_the_override(maker, world):
    w = world
    answer = await _feed(maker, category="release")
    assert answer["total"] == 2
    item = next(i for i in answer["items"] if i["project_id"] == str(w.P))
    assert item["source"] == "release" and item["action"] == "release_decision_overridden"
    assert item["actor_id"] == str(w.lead)
    assert item["detail"]["test_run_id"] == str(w.run_p)
    assert item["detail"]["original_recommendation"] == "NO_GO"
    assert "hunter2secret" not in str(item["detail"])


async def test_release_events_keep_to_the_callers_projects(maker, world):
    w = world
    mine = await _feed(maker, category="release", allowed_project_ids={w.P})
    assert [i["project_id"] for i in mine["items"]] == [str(w.P)] and mine["total"] == 1
    assert (await _feed(maker, category="release", allowed_project_ids=set()))["total"] == 0
    named = await _feed(maker, category="release", project_id=w.Q)
    assert [i["project_id"] for i in named["items"]] == [str(w.Q)]
    other = await _feed(maker, category="release", actor_id=uuid.uuid4())
    assert other == {"total": 0, "items": []}


async def test_notifications_are_listed_without_their_text(maker, world):
    w = world
    answer = await _feed(maker, category="notification", allowed_project_ids={w.P})
    assert answer["total"] == 2
    assert sorted(i["action"] for i in answer["items"]) == ["notification_failed", "notification_sent"]
    assert {i["success"] for i in answer["items"]} == {True, False}
    assert "3 tests failed" not in str(answer) and "Run failed" not in str(answer)
    assert all(i["detail"]["channel"] == "slack" for i in answer["items"])


async def test_all_includes_both_and_an_actor_filter_leaves_notifications_out(maker, world):
    w = world
    everything = await _feed(maker)
    sources = [i["source"] for i in everything["items"]]
    assert sources.count("release") == 2 and sources.count("notification") == 3
    assert everything["total"] == 5
    by_lead = await _feed(maker, actor_id=w.lead)
    assert {i["source"] for i in by_lead["items"]} == {"release"}


async def test_the_export_carries_detail_and_says_when_it_is_cut(monkeypatch):
    rows = [
        {"source": "access", "action": "role_changed", "actor_name": "Ann", "actor_id": "u-1",
         "project_id": "p-1", "created_at": "2026-12-01T00:00:00+00:00",
         "detail": {"role": "QA_LEAD"}, "success": True},
        {"source": "notification", "action": "notification_failed", "actor_name": None,
         "project_id": "p-1", "created_at": "2026-12-01T00:00:01+00:00", "detail": None, "success": False},
    ]

    async def some(*_a, **_k):
        return {"total": 2, "items": rows}

    async def more(*_a, **kwargs):
        assert kwargs["page_size"] == service.EXPORT_MAX_ROWS
        return {"total": 70_000, "items": rows}

    monkeypatch.setattr(service, "query_unified_audit", some)
    content, written, matched = await service.export_audit(db=object())
    parsed = list(csv.reader(io.StringIO(content, newline="")))
    assert parsed[0] == list(service.EXPORT_COLUMNS) and (written, matched) == (2, 2)
    assert parsed[1][5:] == ["u-1", "true", '{"role": "QA_LEAD"}']
    assert parsed[2][5:] == ["", "false", ""]
    assert len(parsed) == 3

    monkeypatch.setattr(service, "query_unified_audit", more)
    content, written, matched = await service.export_audit(db=object())
    last = list(csv.reader(io.StringIO(content, newline="")))[-1]
    assert (written, matched) == (2, 70_000)
    assert last[0] == "truncated" and "2 of 70000" in last[1] and len(last) == len(service.EXPORT_COLUMNS)


def test_the_export_route_states_truncation_in_a_header() -> None:
    from app.routers import audit_dashboard

    source = inspect.getsource(audit_dashboard.export_audit_events)
    for header in ("X-Audit-Export-Truncated", "X-Audit-Export-Rows", "X-Audit-Export-Total"):
        assert header in source
