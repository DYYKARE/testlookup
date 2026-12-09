"""Local sign-in, password changes and account creation leave an identity event.

Was: a successful password sign-in, a password change, a first-time reset, a
redeemed reset link and an administrator creating an account (an ADMIN
included) wrote only a process log line. The audit trail could not say who
signed in or who created an account.

Now each stages one ``identity_events`` row in the handler's transaction, with
the person's id, the actor's id and, where the handler has it, the client
address. No name is stored. A failed password sign-in still writes no row.
"""
from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.models.postgres import IdentityEvent, IdentityEventType
from app.routers import api_keys as api_keys_routes
from app.routers import auth as auth_routes
from app.routers import users as users_routes

NEW_TYPES = (
    IdentityEventType.LOGIN_SUCCESS, IdentityEventType.PASSWORD_CHANGED,
    IdentityEventType.PASSWORD_RESET_REDEEMED, IdentityEventType.USER_CREATED,
    IdentityEventType.USER_REGISTERED, IdentityEventType.USER_INVITED, IdentityEventType.INVITATION_REVOKED,
    IdentityEventType.INVITATION_ACCEPTED, IdentityEventType.LOGOUT, IdentityEventType.LOGOUT_ALL,
    IdentityEventType.API_KEY_CREATED,
)


def test_the_new_event_types_fit_the_column() -> None:
    width = IdentityEvent.__table__.c.event_type.type.length
    assert all(len(event_type.value) <= width for event_type in NEW_TYPES)


def test_the_helper_stages_one_row_without_a_name() -> None:
    db, user_id = MagicMock(), uuid.uuid4()
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.9"))
    auth_routes._record_identity_event(db, IdentityEventType.LOGIN_SUCCESS, user_id, request, detail={"method": "password"})
    (event,) = (call.args[0] for call in db.add.call_args_list)
    assert isinstance(event, IdentityEvent)
    assert (event.event_type, event.user_id, event.actor_id) == (IdentityEventType.LOGIN_SUCCESS, user_id, user_id)
    assert (event.ip_address, event.success, event.detail) == ("203.0.113.9", True, {"method": "password"})
    assert event.actor_name is None
    db.commit.assert_not_called()                                # the handler owns the transaction


def test_the_helper_copes_without_a_request() -> None:
    db = MagicMock()
    auth_routes._record_identity_event(db, IdentityEventType.PASSWORD_CHANGED, uuid.uuid4(), None)
    assert db.add.call_args.args[0].ip_address is None


@pytest.mark.parametrize(("handler", "event_type"), [
    (auth_routes.login, "LOGIN_SUCCESS"),
    (auth_routes.change_password, "PASSWORD_CHANGED"),
    (auth_routes.first_time_reset, "PASSWORD_CHANGED"),
    (auth_routes.reset_password, "PASSWORD_RESET_REDEEMED"),
    (users_routes.admin_create_user, "USER_CREATED"),
    (auth_routes.register, "USER_REGISTERED"),
    (auth_routes.accept_invitation, "INVITATION_ACCEPTED"),
    (auth_routes.logout, "LOGOUT_ALL"),
    (auth_routes.logout, "LOGOUT"),
    (users_routes.invite_user, "USER_INVITED"),
    (users_routes.revoke_invitation, "INVITATION_REVOKED"),
    (api_keys_routes.create_api_key, "API_KEY_CREATED"),
])
def test_each_handler_records_its_event_before_its_final_commit(handler, event_type: str) -> None:
    """The event is staged in the handler's own transaction: it commits with the change or not at all."""
    source = inspect.getsource(handler)
    recorded = source.rindex(f"IdentityEventType.{event_type}")
    assert "await db.commit()" in source[recorded:], f"{handler.__name__} records {event_type} after its last commit"


def test_an_invitation_event_names_the_invitation_not_the_address() -> None:
    db = MagicMock()
    actor = SimpleNamespace(id=uuid.uuid4(), username="zqxw-admin")
    invitation = SimpleNamespace(id=uuid.uuid4(), role="QA_ENGINEER", email="invitee@example.test")
    users_routes._record_invitation_event(db, IdentityEventType.USER_INVITED, invitation, actor)
    event = db.add.call_args.args[0]
    assert (event.event_type, event.user_id, event.actor_id) == (IdentityEventType.USER_INVITED, None, actor.id)
    assert event.detail == {"invitation_id": str(invitation.id), "role": "QA_ENGINEER"}
    assert event.actor_name is None and "invitee@example.test" not in str(event.detail)


def test_a_failed_sign_in_still_writes_no_per_attempt_event() -> None:
    assert not hasattr(IdentityEventType, "LOGIN_FAILED")
