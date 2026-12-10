"""Two opt-in governance rules; both are off by default.

* ``GOVERNANCE_REQUIRES_INTERACTIVE_SESSION``: a release verdict override, a
  quarantine approval and publishing, deactivating or deleting a gate policy
  need a signed-in person. By default they accept the credentials of any
  QA-lead or administrator write, a project's CI key included.
* ``QUARANTINE_APPROVER_MUST_DIFFER``: the person who approves a quarantine is
  not the one who proposed it.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.core import deps
from app.core.config import Settings, settings
from app.core.deps import governance_by_a_person
from app.main import app


def _caller(kind) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role="ADMIN", is_active=True, _kind=kind)


@pytest.fixture
def kinds(monkeypatch):
    monkeypatch.setattr(deps, "credential_kind", lambda user: user._kind)


def test_both_are_off_by_default() -> None:
    assert Settings.model_fields["GOVERNANCE_REQUIRES_INTERACTIVE_SESSION"].default is False
    assert Settings.model_fields["QUARANTINE_APPROVER_MUST_DIFFER"].default is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [deps.CREDENTIAL_KIND_JWT, "api_key", None])
async def test_off_every_credential_passes(kinds, monkeypatch, kind) -> None:
    monkeypatch.setattr(settings, "GOVERNANCE_REQUIRES_INTERACTIVE_SESSION", False)
    assert await governance_by_a_person(_caller(kind)) is None


@pytest.mark.asyncio
async def test_on_a_signed_in_session_passes(kinds, monkeypatch) -> None:
    monkeypatch.setattr(settings, "GOVERNANCE_REQUIRES_INTERACTIVE_SESSION", True)
    assert await governance_by_a_person(_caller(deps.CREDENTIAL_KIND_JWT)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["api_key", None])
async def test_on_an_api_key_or_an_unknown_credential_is_refused(kinds, monkeypatch, kind) -> None:
    monkeypatch.setattr(settings, "GOVERNANCE_REQUIRES_INTERACTIVE_SESSION", True)
    with pytest.raises(HTTPException) as refused:
        await governance_by_a_person(_caller(kind))
    assert refused.value.status_code == 403
    assert "GOVERNANCE_REQUIRES_INTERACTIVE_SESSION" in refused.value.detail


def _routes_with_the_dependency() -> set[tuple[str, str]]:
    found = set()
    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        if any(d.call is governance_by_a_person for d in dependant.dependencies):
            for method in route.methods or ():
                found.add((method, route.path))
    return found


def test_the_governance_decisions_carry_the_dependency() -> None:
    found = _routes_with_the_dependency()
    assert len(found) == 5, sorted(found)
    endings = {(method, path.rsplit("/", 1)[-1]) for method, path in found}
    assert endings == {("POST", "override"), ("POST", "approve"), ("POST", "publish"),
                       ("POST", "deactivate"), ("DELETE", "{policy_id}")}


@pytest.mark.asyncio
async def test_a_proposer_cannot_approve_their_own_quarantine_when_asked(monkeypatch) -> None:
    from app.routers import flaky_quarantine as router

    proposer = SimpleNamespace(id=uuid.uuid4(), role="QA_LEAD")
    row = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), proposed_by_user_id=proposer.id)
    payload = SimpleNamespace(notes="ok", quarantine_duration_days=None)
    approve = AsyncMock(return_value="approved")
    with patch.object(router.svc, "get_request", AsyncMock(return_value=row)), \
         patch.object(router, "resolve_project_scope", AsyncMock()), \
         patch.object(router.svc, "approve", approve):
        monkeypatch.setattr(settings, "QUARANTINE_APPROVER_MUST_DIFFER", False)
        assert await router.approve_quarantine(row.id, payload, proposer, AsyncMock()) == "approved"

        monkeypatch.setattr(settings, "QUARANTINE_APPROVER_MUST_DIFFER", True)
        with pytest.raises(HTTPException) as refused:
            await router.approve_quarantine(row.id, payload, proposer, AsyncMock())
        assert refused.value.status_code == 403 and approve.await_count == 1

        someone_else = SimpleNamespace(id=uuid.uuid4(), role="QA_LEAD")
        assert await router.approve_quarantine(row.id, payload, someone_else, AsyncMock()) == "approved"
