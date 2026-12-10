"""Being assigned a failure is not access that outlives membership, and authority follows the shared rule.

A person removed from a project kept the failures assigned to them, could
still change their triage status, and as a suite's explicit owner kept being
assigned its new failures. Reassign and triage authority read the project role
alone, so an instance VIEWER who was a project QA lead, or a key limited to
``project:write``, could reassign.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.postgres import TestStatus, UserRole
from app.services import failed_test_assignment_service as assignment
from app.services import failed_test_reassignment_service as reassignment
from app.services import failed_test_triage_service as triage
from app.services.failed_test_triage_service import TriageError, update_triage_status

pytestmark = pytest.mark.asyncio


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=value)
    return result


def _user(role: str = UserRole.QA_ENGINEER.value) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=role)


def _case(assignee: uuid.UUID | None, status: str = TestStatus.FAILED.value) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), suite_name="Smoke", status=status, test_run_id=uuid.uuid4(),
        assigned_to_user_id=assignee, triage_status="PENDING_REVIEW", triage_notes=None,
        triage_updated_at=None, triage_updated_by_user_id=None,
    )


def _db(*results) -> AsyncMock:
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.flush = AsyncMock()
    return db


async def test_an_assignee_who_is_no_longer_a_member_cannot_triage() -> None:
    actor = _user()
    case = _case(actor.id)
    db = _db(_scalar(case), _scalar(uuid.uuid4()), _scalar(None))
    with pytest.raises(TriageError) as refused:
        await update_triage_status(db, case.id, "REVIEWED_APPROVED", None, actor)
    assert refused.value.status_code == 403
    assert case.triage_status == "PENDING_REVIEW"


async def test_a_non_member_gets_the_same_refusal_whatever_the_tests_status() -> None:
    """The status used to be reported (422) before the caller was authorised."""
    answers = []
    for status in (TestStatus.PASSED.value, TestStatus.FAILED.value):
        actor = _user()
        case = _case(uuid.uuid4(), status=status)
        db = _db(_scalar(case), _scalar(uuid.uuid4()), _scalar(None))
        with pytest.raises(TriageError) as refused:
            await update_triage_status(db, case.id, "REVIEWED_APPROVED", None, actor)
        answers.append((refused.value.status_code, refused.value.detail))
    assert answers[0] == answers[1] and answers[0][0] == 403
    assert "PASSED" not in answers[0][1]


async def test_a_member_who_is_the_assignee_still_triages() -> None:
    actor = _user()
    case = _case(actor.id)
    db = _db(_scalar(case), _scalar(uuid.uuid4()), _scalar(UserRole.TESTER.value))
    result = await update_triage_status(db, case.id, "REVIEWED_APPROVED", "ok", actor)
    assert result.triage_status == "REVIEWED_APPROVED"


@pytest.mark.parametrize("module, call", [
    (triage, lambda actor, project: triage._actor_can_triage(
        _db(_scalar(UserRole.QA_LEAD.value)), actor, _case(uuid.uuid4()), project)),
    (reassignment, lambda actor, project: reassignment._actor_has_authority(_db(), actor, project)),
])
async def test_manager_authority_is_the_shared_rule(module, call) -> None:
    actor, project = _user(UserRole.VIEWER.value), uuid.uuid4()
    with patch("app.core.deps.holds_role_for_project_write", AsyncMock(return_value=False)) as rule:
        assert await call(actor, project) is False
    assert rule.await_args.args[1:] == (actor, project, UserRole.QA_LEAD)


async def test_an_instance_viewer_who_is_project_qa_lead_cannot_reassign() -> None:
    """The real rule, not a stand-in: the lower of the two roles decides."""
    actor, project = _user(UserRole.VIEWER.value), uuid.uuid4()
    actor.is_active = True
    db = _db(_scalar(SimpleNamespace(role=UserRole.QA_LEAD.value, additional_roles=None)))
    assert await reassignment._actor_has_authority(db, actor, project) is False


async def test_removal_unassigns_open_failures_and_suite_ownership() -> None:
    project, user = uuid.uuid4(), uuid.uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[SimpleNamespace(rowcount=4), SimpleNamespace(rowcount=2)])

    counts = await assignment.release_work_of_removed_member(db, project, user)

    assert counts == {"failures_unassigned": 4, "suites_unowned": 2}
    failures, suites = (str(call.args[0]) for call in db.execute.await_args_list)
    assert failures.startswith("UPDATE test_cases SET assigned_to_user_id=")
    assert "triage_status" in failures and "test_runs.project_id" in failures
    assert suites.startswith("UPDATE test_suite_owners SET owner_user_id=")
    db.commit.assert_not_called()


async def test_member_removal_calls_it_before_the_commit() -> None:
    import inspect

    from app.routers import users

    source = inspect.getsource(users.remove_project_member)
    assert source.index("release_work_of_removed_member(db, project_id, user_id)") < source.index("await db.commit()")
