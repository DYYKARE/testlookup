"""A scoped API key needs a write-granting scope to submit test results.

``project:read`` is documented as "read only: any write is refused", yet such a key could upload runs: the ingest
routes authenticate with ``get_api_key_context``, which never read the key's scopes. ``ensure_ingest_role`` (the
gate every ingest and stream-session route already calls) now also checks the scope.
"""
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import deps
from app.core.deps import (
    INGEST_SCOPE_REQUIRED_DETAIL,
    ApiKeyGrant,
    ensure_ingest_role,
    ensure_ingest_scope,
)
from app.models.postgres import UserRole


def _user(scopes=None, *, role=UserRole.QA_ENGINEER, via_key=True):
    user = SimpleNamespace(role=role, is_active=True)
    if via_key:
        deps._bind_api_key_grant(user, ApiKeyGrant(key_id=uuid.uuid4(), scopes=tuple(scopes or ()), expires_at=None))
    return user


@pytest.mark.parametrize("scopes", [["project:read"], ["project:read", "something:else"]])
def test_a_key_without_a_write_scope_is_refused(scopes):
    with pytest.raises(HTTPException) as refused:
        ensure_ingest_role(_user(scopes))
    assert refused.value.status_code == 403
    assert refused.value.detail == INGEST_SCOPE_REQUIRED_DETAIL
    assert "stream:write" in refused.value.detail


@pytest.mark.parametrize(
    "scopes",
    [["stream:write"], ["project:write"], ["project:admin"], ["project:read", "stream:write"], []],
)
def test_a_key_with_a_write_scope_and_a_legacy_unscoped_key_still_ingest(scopes):
    ensure_ingest_role(_user(scopes))
    ensure_ingest_scope(_user(scopes))


def test_a_signed_in_session_is_unaffected():
    ensure_ingest_role(_user(via_key=False))


def test_the_role_floor_still_applies_first():
    with pytest.raises(HTTPException) as refused:
        ensure_ingest_role(_user(["stream:write"], role=UserRole.VIEWER))
    assert "role" in refused.value.detail


def test_every_ingest_route_goes_through_the_gate():
    """The scope check lives in ``ensure_ingest_role``; a route that skipped it would take a read-only key."""
    import inspect

    from app.routers import ingest, stream

    for module, minimum in ((ingest, 3), (stream, 3)):
        assert inspect.getsource(module).count("ensure_ingest_role(current_user)") >= minimum, module.__name__
    assert "ensure_ingest_scope(user)" in inspect.getsource(ensure_ingest_role)
