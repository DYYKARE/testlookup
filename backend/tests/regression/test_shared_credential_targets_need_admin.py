"""A project's Splunk index and OpenShift namespace aim deployment-wide credentials.

``splunk_index`` is what the shared Splunk token searches for the project; ``ocp_namespace`` is where the shared
cluster token reads pods and events. A QA lead could set either on their own project and read another team's logs.
They now follow the rule the Jira key already had: only an instance administrator may set or change them.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.models.postgres import UserRole
from app.routers import projects
from app.routers.projects import (
    SHARED_CREDENTIAL_TARGET_FIELDS,
    refuse_shared_credential_target_change,
)


def _user(role: UserRole, bound_project=None):
    user = SimpleNamespace(role=role)
    if bound_project is not None:
        user._api_key_project_id = bound_project
    return user


@pytest.fixture(autouse=True)
def _bound_project(monkeypatch):
    monkeypatch.setattr(projects, "_api_key_bound_project", lambda user: getattr(user, "_api_key_project_id", None))


@pytest.mark.parametrize("field", sorted(SHARED_CREDENTIAL_TARGET_FIELDS))
class TestOnlyAnAdministratorMayAimTheSharedCredential:
    @pytest.mark.parametrize("role", [r for r in UserRole if r is not UserRole.ADMIN])
    def test_every_other_role_is_refused(self, field, role):
        with pytest.raises(HTTPException) as refused:
            refuse_shared_credential_target_change(_user(role), field, None, "payments-prod")
        assert refused.value.status_code == 403
        assert "administrator" in refused.value.detail

    def test_an_administrator_may_set_and_change_it(self, field):
        refuse_shared_credential_target_change(_user(UserRole.ADMIN), field, None, "payments-prod")
        refuse_shared_credential_target_change(_user(UserRole.ADMIN), field, "qa", "payments-prod")

    def test_a_project_bound_key_is_refused_even_for_an_administrator(self, field):
        with pytest.raises(HTTPException):
            refuse_shared_credential_target_change(_user(UserRole.ADMIN, bound_project="p1"), field, "qa", "prod")

    def test_resending_the_stored_value_is_not_a_change(self, field):
        refuse_shared_credential_target_change(_user(UserRole.QA_LEAD), field, "qa-testing", "qa-testing")
        refuse_shared_credential_target_change(_user(UserRole.QA_LEAD), field, "qa-testing", " qa-testing ")
        refuse_shared_credential_target_change(_user(UserRole.QA_LEAD), field, None, None)
        refuse_shared_credential_target_change(_user(UserRole.QA_LEAD), field, None, "")

    def test_clearing_a_stored_value_is_a_change(self, field):
        with pytest.raises(HTTPException):
            refuse_shared_credential_target_change(_user(UserRole.QA_LEAD), field, "qa-testing", "")


def test_both_routes_apply_the_check():
    """Create and update each consult the check for every field in the table."""
    import inspect

    assert set(SHARED_CREDENTIAL_TARGET_FIELDS) == {"splunk_index", "ocp_namespace"}
    for handler in (projects.create_project, projects.update_project):
        assert "refuse_shared_credential_target_change" in inspect.getsource(handler)
