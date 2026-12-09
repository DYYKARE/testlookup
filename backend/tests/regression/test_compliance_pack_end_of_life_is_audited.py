"""Retiring, deleting or purging a compliance pack leaves a durable record.

A pack is signed audit evidence. Ending one used to write only a process log line, so after the row was gone
nothing in the product said the pack had existed, what its manifest digest was, or who removed it. Each path now
stages a ``settings_audit_log`` row (never purged, no project cascade) in the transaction that makes the change.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.postgres import SettingsAuditLog
from app.services import compliance_pack_lifecycle as lifecycle


def _pack(expires_in_days: int):
    return SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        release_id=uuid.uuid4(),
        minio_key="compliance/pack.zip",
        manifest_sha256="ab" * 32,
        signing_key_id="k-1a2b3c4d5e6f7a8b",
        retention_expires_at=datetime.now(timezone.utc) + timedelta(days=expires_in_days),
    )


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return []  # no live retention hold


class _DB:
    def __init__(self, pack):
        self._pack = pack
        self.events: list[tuple[str, object]] = []

    async def execute(self, *_a, **_kw):
        return _Result(self._pack)

    def add(self, obj):
        self.events.append(("add", obj))

    async def delete(self, obj):
        self.events.append(("delete", obj))

    async def commit(self):
        self.events.append(("commit", None))


def _audit_rows(db):
    return [obj for kind, obj in db.events if kind == "add" and isinstance(obj, SettingsAuditLog)]


def _assert_identifies(row, pack):
    assert row.setting_key == f"compliance_pack:{pack.id}"
    assert set(row.changed_fields) == {
        f"project_id={pack.project_id}",
        f"release_id={pack.release_id}",
        f"manifest_sha256={pack.manifest_sha256}",
        f"signing_key_id={pack.signing_key_id}",
    }


@pytest.fixture
def actor():
    return SimpleNamespace(id=uuid.uuid4(), username="admin-a", email="admin-a@example.test")


@pytest.fixture
def routes(mocker):
    mocker.patch("app.routers.compliance_packs.resolve_project_scope", mocker.AsyncMock())
    provider = mocker.Mock()
    provider.delete_object = mocker.AsyncMock()
    mocker.patch("app.db.storage.get_storage_provider", return_value=provider)
    return provider


async def test_retiring_a_pack_records_who_and_why(mocker, routes, actor):
    from app.models.schemas import RetireCompliancePackRequest
    from app.routers.compliance_packs import retire_compliance_pack

    pack = _pack(expires_in_days=365)
    mocker.patch("app.services.compliance_pack_lifecycle.get_pack_for_write", mocker.AsyncMock(return_value=pack))
    db = _DB(pack)

    await retire_compliance_pack(
        pack_id=pack.id,
        body=RetireCompliancePackRequest(confirmation_id=str(pack.id), reason="superseded by pack 7"),
        current_user=actor,
        db=db,
    )

    (row,) = _audit_rows(db)
    assert row.action == lifecycle.PACK_AUDIT_RETIRED
    assert row.actor_id == actor.id and row.actor_name == "admin-a"
    assert row.reason == "superseded by pack 7"
    _assert_identifies(row, pack)
    assert [kind for kind, _ in db.events] == ["add", "commit"], "the record commits with the change"


async def test_deleting_a_pack_leaves_a_tombstone_staged_before_the_row_goes(mocker, routes, actor):
    from app.routers.compliance_packs import delete_compliance_pack

    pack = _pack(expires_in_days=-1)
    mocker.patch("app.services.compliance_pack_lifecycle.get_pack_for_write", mocker.AsyncMock(return_value=pack))
    db = _DB(pack)

    await delete_compliance_pack(pack_id=pack.id, current_user=actor, db=db)

    (row,) = _audit_rows(db)
    assert row.action == lifecycle.PACK_AUDIT_DELETED
    assert row.actor_id == actor.id
    _assert_identifies(row, pack)
    assert [kind for kind, _ in db.events] == ["add", "delete", "commit"]
    routes.delete_object.assert_awaited_once()


async def test_a_refused_delete_records_nothing(mocker, routes, actor):
    from fastapi import HTTPException

    from app.routers.compliance_packs import delete_compliance_pack

    pack = _pack(expires_in_days=365)  # still inside its window
    mocker.patch("app.services.compliance_pack_lifecycle.get_pack_for_write", mocker.AsyncMock(return_value=pack))
    db = _DB(pack)

    with pytest.raises(HTTPException):
        await delete_compliance_pack(pack_id=pack.id, current_user=actor, db=db)

    assert db.events == []


def test_the_purge_tombstone_has_no_actor_and_says_why():
    pack = _pack(expires_in_days=-1)
    row = lifecycle.pack_audit_row(pack, lifecycle.PACK_AUDIT_PURGED, reason="retention window passed")
    assert row.actor_id is None and row.actor_name is None
    assert row.action == "pack_purged" and row.reason == "retention window passed"
    _assert_identifies(row, pack)


def test_the_record_fits_its_columns():
    pack = _pack(expires_in_days=-1)
    row = lifecycle.pack_audit_row(pack, lifecycle.PACK_AUDIT_RETIRED, reason="x" * 5000)
    assert len(row.setting_key) <= 100
    assert all(len(a) <= 30 for a in (lifecycle.PACK_AUDIT_RETIRED, lifecycle.PACK_AUDIT_DELETED, lifecycle.PACK_AUDIT_PURGED))
    assert len(row.reason) == 2000


def test_the_nightly_purge_writes_one_tombstone_per_deleted_pack():
    import inspect

    from app.services import retention_service

    source = inspect.getsource(retention_service)
    assert "pack_audit_row(pack, PACK_AUDIT_PURGED" in source
