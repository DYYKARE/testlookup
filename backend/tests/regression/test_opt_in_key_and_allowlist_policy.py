"""Three hardening switches an operator can turn on; all are off by default.

* ``API_KEY_REQUIRE_SCOPES``: a new API key must name its scopes (an empty
  list is full access with the owner's role).
* ``API_KEY_MAX_LIFETIME_DAYS``: a new key expires within that many days.
* ``KNOWLEDGE_URL_ALLOWLIST_REQUIRED``: an empty domain allow-list admits no
  URL knowledge source (by default it admits every public host).

Off, nothing changes; existing keys are never touched.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.core.config import Settings, settings
from app.models.postgres import UserRole
from app.models.schemas import ApiKeyCreate
from app.routers.api_keys import create_api_key
from app.services.connectors.url_connector import url_host_on_allowlist


def test_all_three_are_off_by_default() -> None:
    fields = Settings.model_fields
    assert fields["API_KEY_REQUIRE_SCOPES"].default is False
    assert fields["API_KEY_MAX_LIFETIME_DAYS"].default == 0
    assert fields["KNOWLEDGE_URL_ALLOWLIST_REQUIRED"].default is False


def _user() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), role=UserRole.QA_ENGINEER.value, username="dana", email="dana@example.test",
        full_name="Dana", is_active=True,
    )


async def _create(payload: ApiKeyCreate):
    """Call the handler; return the constructor arguments of the key it built."""
    built: dict = {}

    def _key(**kwargs):
        built.update(kwargs)
        key = MagicMock()
        key.id = uuid.uuid4()
        key.user_id = kwargs.get("user_id")
        key.name = kwargs.get("name")
        key.key_hint = "qai_abc..."
        key.scopes = kwargs.get("scopes") or []
        key.project_id = None
        key.is_active = True
        key.expires_at = kwargs.get("expires_at")
        key.last_used_at = None
        key.created_at = datetime.now(timezone.utc)
        return key

    db = AsyncMock()
    db.add = MagicMock()
    with patch("app.routers.api_keys.ApiKey", side_effect=_key):
        await create_api_key(payload=payload, db=db, current_user=_user())
    return built


@pytest.mark.asyncio
async def test_by_default_a_key_may_have_no_scopes_and_no_expiry() -> None:
    built = await _create(ApiKeyCreate(name="ci key"))
    assert built["expires_at"] is None and not built["scopes"]


@pytest.mark.asyncio
async def test_required_scopes_refuse_an_empty_list_and_accept_a_named_one(monkeypatch) -> None:
    monkeypatch.setattr(settings, "API_KEY_REQUIRE_SCOPES", True)
    with pytest.raises(HTTPException) as refused:
        await _create(ApiKeyCreate(name="ci key"))
    assert refused.value.status_code == 422 and "API_KEY_REQUIRE_SCOPES" in refused.value.detail
    built = await _create(ApiKeyCreate(name="ci key", scopes=["stream:write"]))
    assert built["scopes"] == ["stream:write"]


@pytest.mark.asyncio
async def test_a_lifetime_limit_is_applied_when_no_expiry_is_asked_for(monkeypatch) -> None:
    monkeypatch.setattr(settings, "API_KEY_MAX_LIFETIME_DAYS", 90)
    built = await _create(ApiKeyCreate(name="ci key"))
    remaining = built["expires_at"] - datetime.now(timezone.utc)
    assert timedelta(days=89, hours=23) < remaining <= timedelta(days=90)


@pytest.mark.asyncio
async def test_a_lifetime_limit_refuses_more_days_and_accepts_fewer(monkeypatch) -> None:
    monkeypatch.setattr(settings, "API_KEY_MAX_LIFETIME_DAYS", 90)
    with pytest.raises(HTTPException) as refused:
        await _create(ApiKeyCreate(name="ci key", expires_days=180))
    assert refused.value.status_code == 422 and "90 days" in refused.value.detail
    built = await _create(ApiKeyCreate(name="ci key", expires_days=30))
    assert built["expires_at"] - datetime.now(timezone.utc) <= timedelta(days=30)


def test_an_empty_allow_list_admits_every_host_by_default_and_none_when_required(monkeypatch) -> None:
    url = "https://docs.example.com/runbook"
    assert url_host_on_allowlist(url, []) is True and url_host_on_allowlist(url, None) is True
    monkeypatch.setattr(settings, "KNOWLEDGE_URL_ALLOWLIST_REQUIRED", True)
    assert url_host_on_allowlist(url, []) is False and url_host_on_allowlist(url, None) is False
    assert url_host_on_allowlist(url, ["example.com"]) is True
    assert url_host_on_allowlist("https://other.test/x", ["example.com"]) is False
