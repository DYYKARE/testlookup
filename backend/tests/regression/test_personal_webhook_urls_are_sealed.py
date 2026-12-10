"""A person's Slack or Teams webhook URL is encrypted at rest and never returned.

An incoming-webhook URL is a credential for posting into a channel. The
deployment-wide ones were encrypted and answered as "set"; a person's own, in
``notification_preferences``, was a clear-text column the API returned.
"""
from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.schemas import NotificationPreferenceCreate, NotificationPreferenceResponse
from app.services import notification_service
from app.services import notification_webhook_secret as sealed

# Built from parts so that no scanner reads a credential into this file.
URL = "https://hooks.slack.com/services/" + "/".join(("T000", "B000", "not-a-real-one"))


def test_a_sealed_value_hides_the_url_and_opens_again():
    stored = sealed.seal(URL)

    assert stored.startswith("enc:v1:") and "hooks.slack.com" not in stored and "not-a-real-one" not in stored
    assert sealed.unseal(stored) == URL
    assert sealed.seal(stored) == stored, "sealing twice must not wrap the value again"


def test_blank_is_nothing_and_a_value_from_before_sealing_is_still_read():
    assert sealed.seal(None) is None and sealed.seal("  ") is None
    assert sealed.unseal(None) is None
    assert sealed.unseal(URL) == URL


def test_a_value_no_key_opens_reads_as_no_webhook():
    assert sealed.unseal("enc:v1:not-a-fernet-token") is None


def test_the_hint_is_the_host_and_never_the_path():
    assert sealed.host_hint(sealed.seal(URL)) == "hooks.slack.com"
    assert sealed.host_hint(URL) == "hooks.slack.com"
    assert sealed.host_hint(None) is None


def test_none_keeps_blank_removes_and_a_url_replaces():
    pref = SimpleNamespace(slack_webhook_url=sealed.seal(URL))

    sealed.apply(pref, "slack_webhook_url", None)
    assert sealed.unseal(pref.slack_webhook_url) == URL

    sealed.apply(pref, "slack_webhook_url", URL + "-2")
    assert sealed.unseal(pref.slack_webhook_url) == URL + "-2"

    sealed.apply(pref, "slack_webhook_url", "")
    assert pref.slack_webhook_url is None


def _row(**changes):
    values = dict(
        id=uuid.uuid4(), user_id=uuid.uuid4(), project_id=None, channel="slack", enabled=True,
        events=["run_failed"], failure_rate_threshold=80.0, email_override=None,
        slack_webhook_url=sealed.seal(URL), teams_webhook_url=None,
        created_at=datetime.now(timezone.utc), updated_at=None,
    )
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("stored", [sealed.seal(URL), URL], ids=["sealed", "from-before-sealing"])
def test_the_response_says_set_and_the_host_and_carries_no_url(stored):
    row = sealed.with_hints(_row(slack_webhook_url=stored))  # as the route returns it
    out = NotificationPreferenceResponse.model_validate(row).model_dump(mode="json")

    assert out["slack_webhook_url"] is None and out["teams_webhook_url"] is None
    assert out["slack_webhook_set"] is True and out["slack_webhook_host"] == "hooks.slack.com"
    assert out["teams_webhook_set"] is False and out["teams_webhook_host"] is None
    assert "not-a-real-one" not in str(out) and "enc:v1:" not in str(out)


def _payload(**changes):
    values = dict(channel="slack", enabled=True, events=["run_failed"], failure_rate_threshold=80.0)
    values.update(changes)
    return NotificationPreferenceCreate(**values)


def _db_returning(pref):
    result = SimpleNamespace(scalar_one_or_none=lambda: pref)
    return SimpleNamespace(execute=AsyncMock(return_value=result), add=MagicMock(), flush=AsyncMock())


@pytest.mark.asyncio
async def test_a_new_preference_is_stored_sealed(monkeypatch):
    monkeypatch.setattr(notification_service, "authorize_preference_project", AsyncMock())
    db = _db_returning(None)

    pref = await notification_service.upsert_preference(
        db, _payload(slack_webhook_url=URL), SimpleNamespace(id=uuid.uuid4())
    )

    assert sealed.is_sealed(pref.slack_webhook_url) and sealed.unseal(pref.slack_webhook_url) == URL
    assert pref.teams_webhook_url is None


@pytest.mark.asyncio
async def test_an_edit_that_sends_no_url_keeps_the_saved_one(monkeypatch):
    existing = _row()
    monkeypatch.setattr(notification_service, "authorize_preference_project", AsyncMock())
    monkeypatch.setattr(notification_service, "get_preference_or_404", AsyncMock(return_value=existing))

    await notification_service.update_preference(
        MagicMock(), existing.id, _payload(enabled=False), SimpleNamespace(id=existing.user_id)
    )

    assert existing.enabled is False
    assert sealed.unseal(existing.slack_webhook_url) == URL


@pytest.mark.asyncio
async def test_delivery_and_the_test_send_get_the_real_url(monkeypatch):
    existing = _row()
    monkeypatch.setattr(notification_service, "_bound_project", lambda _user: None)

    _, slack, teams = await notification_service.resolve_notification_overrides(
        _db_returning(existing), SimpleNamespace(id=existing.user_id), existing.id
    )

    assert slack == URL and teams is None


@pytest.mark.asyncio
async def test_values_from_before_sealing_are_sealed_by_the_maintenance_task():
    old = SimpleNamespace(slack_webhook_url=URL, teams_webhook_url=None)
    mixed = SimpleNamespace(slack_webhook_url=sealed.seal(URL), teams_webhook_url=URL + "-teams")
    result = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [old, mixed]))
    db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())

    assert await sealed.seal_stored_plaintext(db) == 2

    for row in (old, mixed):
        assert sealed.is_sealed(row.slack_webhook_url)
    assert sealed.unseal(old.slack_webhook_url) == URL
    assert sealed.unseal(mixed.teams_webhook_url) == URL + "-teams" and old.teams_webhook_url is None
    db.commit.assert_not_awaited()  # the worker owns the commit
    # Only rows that still hold a clear-text value are selected.
    statement = str(db.execute.await_args.args[0])
    assert "slack_webhook_url" in statement and "teams_webhook_url" in statement and "LIKE" in statement.upper()


def test_the_migration_widens_both_columns_and_follows_the_head():
    path = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0270_notification_webhook_text.py"
    spec = importlib.util.spec_from_file_location("migration_0270", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    assert (migration.revision, migration.down_revision) == ("0270", "0269")
    migration.op = MagicMock()
    migration.upgrade()
    altered = [(c.args[1], type(c.kwargs["type_"]).__name__) for c in migration.op.alter_column.call_args_list]
    assert altered == [("slack_webhook_url", "Text"), ("teams_webhook_url", "Text")]
    migration.op.execute.assert_not_called()  # the type only: sealing needs the application's key


def test_the_model_matches_the_migration():
    from sqlalchemy import Text

    from app.models.postgres import NotificationPreference

    for name in sealed.FIELDS:
        assert isinstance(NotificationPreference.__table__.c[name].type, Text)


def test_the_response_model_hides_the_url_even_without_the_routes_hints():
    out = NotificationPreferenceResponse.model_validate(_row()).model_dump(mode="json")

    assert out["slack_webhook_url"] is None and out["slack_webhook_set"] is True
    assert out["slack_webhook_host"] is None and "enc:v1:" not in str(out)
