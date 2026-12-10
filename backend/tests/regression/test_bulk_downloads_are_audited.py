"""Taking a copy of a project export or a compliance pack leaves an audit row.

Creating either archive was recorded; downloading it was not. After an account
or key had been misused, nothing durable said which archives had left.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import download_audit


def test_an_export_download_row_names_the_archive_the_project_and_the_account():
    job = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), bytes=2504)
    actor = SimpleNamespace(id=uuid.uuid4(), username="ada", email="ada@example.test")

    row = download_audit.export_download_row(job, actor=actor, via=download_audit.VIA_TICKET)

    assert row.setting_key == f"project_export:{job.id}"
    assert row.action == "export_downloaded"
    assert row.actor_id == actor.id and row.actor_name == "ada"
    assert row.changed_fields == [f"project_id={job.project_id}", "bytes=2504", "via=ticket"]


def test_an_export_row_without_an_account_is_still_a_row():
    job = SimpleNamespace(id=uuid.uuid4(), project_id=None, bytes=None)

    row = download_audit.export_download_row(job, via=download_audit.VIA_SESSION)

    assert row.actor_id is None and row.actor_name is None
    assert row.changed_fields == ["project_id=", "bytes=", "via=session"]


@pytest.mark.asyncio
async def test_a_compliance_pack_download_is_recorded_before_the_bytes_are_sent(monkeypatch):
    from app.routers import compliance_packs as route

    pack = SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), release_id=uuid.uuid4(),
        manifest_sha256="ab" * 32, signing_key_id="key-1",
        generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    order: list[str] = []
    monkeypatch.setattr(route.svc, "get_pack", AsyncMock(return_value=pack))
    monkeypatch.setattr(route, "resolve_project_scope", AsyncMock())

    async def _load(_pack):
        order.append("loaded")
        return b"PK-pack"

    monkeypatch.setattr(route.svc, "load_pack_bytes", _load)
    db = SimpleNamespace(
        add=MagicMock(side_effect=lambda row: order.append("row")),
        commit=AsyncMock(side_effect=lambda: order.append("commit")),
    )
    user = SimpleNamespace(id=uuid.uuid4(), username="lee", email=None)

    response = await route.download_compliance_pack(pack_id=pack.id, current_user=user, db=db)

    assert order == ["loaded", "row", "commit"]
    row = db.add.call_args.args[0]
    assert row.setting_key == f"compliance_pack:{pack.id}" and row.action == "pack_downloaded"
    assert row.actor_id == user.id and row.actor_name == "lee"
    assert f"manifest_sha256={pack.manifest_sha256}" in row.changed_fields
    assert response.headers["X-Pack-Id"] == str(pack.id)


@pytest.mark.asyncio
async def test_a_pack_that_cannot_be_read_records_no_download(monkeypatch):
    from fastapi import HTTPException

    from app.routers import compliance_packs as route

    pack = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    monkeypatch.setattr(route.svc, "get_pack", AsyncMock(return_value=pack))
    monkeypatch.setattr(route, "resolve_project_scope", AsyncMock())
    monkeypatch.setattr(route.svc, "load_pack_bytes", AsyncMock(side_effect=RuntimeError("storage")))
    db = SimpleNamespace(add=MagicMock(), commit=AsyncMock())

    with pytest.raises(HTTPException) as refused:
        await route.download_compliance_pack(
            pack_id=pack.id, current_user=SimpleNamespace(id=uuid.uuid4()), db=db,
        )

    assert refused.value.status_code == 502
    db.add.assert_not_called()
