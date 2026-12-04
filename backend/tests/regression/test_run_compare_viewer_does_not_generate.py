"""Run Compare reads never generate; only its explicit command may do so.

Both GET endpoints deliberately keep ``include_ai_report`` for compatibility,
but it now means "attach the existing state": ready, queued, or failed. A cache
miss returns the normal comparison with ``ai_report: null`` for every caller.

``POST /api/v1/runs/compare/report`` is the only interactive generation path.
It requires effective ``analysis.trigger`` permission in the target project and
requires ``project:write`` or ``project:admin`` from a scoped API key. JWT
sessions and legacy empty-scope keys remain governed by project permission.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models import FakeListChatModel

from app.core import deps
from app.core.config import settings
from app.core.permissions import Permission
from app.models.postgres import UserRole
from app.routers import run_compare as router
from app.services import llm_circuit_breaker
from app.services import llm_cost_reservation as cost
from app.services import run_compare_ai_service, run_compare_service
from app.services.llm_cost_reservation import Reservation
from app.services.llm_factory import BudgetedLLM

pytestmark = pytest.mark.regression

PROJECT = uuid.UUID("11111111-1111-4111-8111-111111111111")
LEFT = uuid.UUID("55555555-5555-4555-8555-555555555555")
RIGHT = uuid.UUID("33333333-3333-4333-8333-333333333333")

CACHED = {"status": "ready", "executive_summary": "cached summary", "risk_level": "LOW"}
QUEUED = {
    "status": "queued",
    "executive_summary": "",
    "message": "AI comparison report is still being generated.",
}

MODEL_ANSWER = json.dumps({
    "executive_summary": "One test newly fails.",
    "risk_level": "MEDIUM",
    "key_differences": ["1 new failure"],
    "new_risks": [],
    "resolved_risks": [],
    "duration_concerns": [],
    "recommended_actions": [],
    "confidence": 70,
    "confidence_reason": "grounded in the diff",
})


def _user(role: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), is_active=True, role=role)


def _key_user(role: str, scopes: tuple[str, ...]) -> SimpleNamespace:
    return deps._bind_api_key_grant(
        deps._bind_credential_kind(_user(role), deps.CREDENTIAL_KIND_API_KEY),
        deps.ApiKeyGrant(key_id=uuid.uuid4(), scopes=scopes, expires_at=None),
    )


def _side(run_id: uuid.UUID) -> dict:
    return {
        "id": run_id,
        "project_id": PROJECT,
        "build_number": str(run_id.int % 1000),
        "branch": "main",
        "status": "FAILED",
        "total_tests": 2,
        "passed_tests": 1,
        "failed_tests": 1,
    }


def _comparison(*, selection=None, suite_name=None) -> dict:
    return {
        "left": _side(LEFT),
        "right": _side(RIGHT),
        "scope": "suite" if suite_name else "run",
        "suite_name": suite_name,
        "selection": selection,
        "new_failures": 1,
        "test_deltas": [],
    }


class _Rows:
    """Answers the two ``select(TestRun.project_id)`` lookups."""

    def scalar_one_or_none(self):
        return PROJECT


class _Db:
    def __init__(self):
        self.rollbacks = 0
        self.flushes = 0
        self.added: list[object] = []

    async def execute(self, *_a, **_k):
        return _Rows()

    async def rollback(self):
        self.rollbacks += 1

    async def flush(self):
        self.flushes += 1

    def add(self, row):
        self.added.append(row)


class _MembershipRows:
    def __init__(self, role: str):
        self.role = role

    def one_or_none(self):
        return self.role, []


class _MembershipDb:
    def __init__(self, role: str):
        self.role = role

    async def execute(self, *_a, **_k):
        return _MembershipRows(self.role)


@pytest.fixture
def spies(monkeypatch):
    calls: dict[str, list] = {
        "cache": [], "generate": [], "queue": [], "enqueue": [], "permission": [], "activity": [],
    }
    state = {
        "cached": None,
        "has_analysis_permission": True,
        "timeout": False,
        "user": _user("VIEWER"),
        "db": _Db(),
    }

    async def _scope(_db, _user, project_id=None):
        return PROJECT, {PROJECT}

    async def _pair(_db, *, project_id, suite_name):
        return SimpleNamespace(id=LEFT, branch="main"), SimpleNamespace(id=RIGHT, branch="main")

    async def _compare(_db, left, right, **kwargs):
        return _comparison(selection=kwargs.get("selection"), suite_name=kwargs.get("suite_name"))

    async def _cached(_db, **kwargs):
        calls["cache"].append(kwargs)
        return state["cached"]

    async def _holds(_db, user, _project_id, _min_role, _permission):
        calls["permission"].append(user.id)
        return state["has_analysis_permission"] and user.role in {
            "QA_ENGINEER", "QA_LEAD", "ADMIN", "RELEASE_MANAGER", "DEVELOPER",
        }

    async def _generate(_db, **kwargs):
        calls["generate"].append(kwargs)
        if state["timeout"]:
            raise asyncio.TimeoutError
        return {"status": "ready", "executive_summary": "generated"}

    async def _queue(_db, **kwargs):
        calls["queue"].append(kwargs)

    async def _record_activity(_db, **kwargs):
        calls["activity"].append(kwargs)

    class _Task:
        @staticmethod
        def delay(**kwargs):
            calls["enqueue"].append(kwargs)

    monkeypatch.setattr(router, "resolve_project_scope", _scope)
    monkeypatch.setattr(run_compare_service, "resolve_latest_suite_pair", _pair)
    monkeypatch.setattr(run_compare_service, "compare_runs", _compare)
    monkeypatch.setattr(run_compare_ai_service, "get_cached_report", _cached)
    monkeypatch.setattr(run_compare_ai_service, "generate_and_save_report", _generate)
    monkeypatch.setattr(run_compare_ai_service, "mark_queued", _queue)
    monkeypatch.setattr(router, "holds_role_for_project_write", _holds)
    monkeypatch.setattr(router, "record_activity", _record_activity)
    monkeypatch.setattr("app.worker.tasks.generate_run_compare_report", _Task, raising=False)
    return calls, state


@pytest.fixture
def http(spies):
    calls, state = spies
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router.get_db] = lambda: state["db"]
    app.dependency_overrides[router.get_current_active_user] = lambda: state["user"]
    return TestClient(app, raise_server_exceptions=False), calls, state


GET_CASES = (
    f"/api/v1/runs/compare?left={LEFT}&right={RIGHT}",
    f"/api/v1/runs/compare/latest?suite_name=Auth&project_id={PROJECT}",
)
POST = f"/api/v1/runs/compare/report?left={LEFT}&right={RIGHT}"


@pytest.mark.parametrize("path", GET_CASES, ids=["selected-runs", "latest-suite"])
@pytest.mark.parametrize("cached", [None, CACHED], ids=["miss", "hit"])
def test_get_only_reads_report_state_and_always_serves_the_comparison(http, path, cached):
    client, calls, state = http
    state["user"] = _key_user("QA_ENGINEER", ("project:read",))
    state["cached"] = cached

    response = client.get(path)

    assert response.status_code == 200
    assert response.json()["new_failures"] == 1
    assert (response.json()["ai_report"] is None) is (cached is None)
    assert len(calls["cache"]) == 1
    assert calls["permission"] == []
    assert calls["activity"] == []
    assert calls["generate"] == calls["queue"] == calls["enqueue"] == []
    assert state["db"].added == [] and state["db"].flushes == state["db"].rollbacks == 0


@pytest.mark.parametrize("path", GET_CASES, ids=["selected-runs", "latest-suite"])
def test_get_returns_existing_queued_state_without_dispatching_again(http, path):
    client, calls, state = http
    state["cached"] = QUEUED

    response = client.get(path)

    assert response.status_code == 200
    assert response.json()["ai_report"]["status"] == "queued"
    assert calls["generate"] == calls["queue"] == calls["enqueue"] == []


@pytest.mark.parametrize("path", GET_CASES, ids=["selected-runs", "latest-suite"])
def test_get_opt_out_skips_even_the_cache_read(http, path):
    client, calls, _state = http

    response = client.get(f"{path}&include_ai_report=false")

    assert response.status_code == 200
    assert response.json()["ai_report"] is None
    assert calls["cache"] == []
    assert calls["generate"] == calls["queue"] == calls["enqueue"] == []


@pytest.mark.parametrize("scopes", [
    ("project:read",),
    ("stream:write",),
    ("project:read", "stream:write"),
])
def test_post_refuses_a_scoped_key_without_project_write(http, scopes):
    client, calls, state = http
    state["user"] = _key_user("QA_ENGINEER", scopes)

    response = client.post(POST)

    assert response.status_code == 403
    assert response.json()["detail"] == deps.PROJECT_WRITE_SCOPE_DETAIL
    assert calls["activity"] == []
    assert calls["cache"] == calls["generate"] == calls["queue"] == calls["enqueue"] == []


@pytest.mark.parametrize("scopes", [(), ("project:write",), ("project:admin",)])
def test_post_allows_legacy_and_write_scoped_keys_with_project_permission(http, scopes):
    client, calls, state = http
    user = _key_user("QA_ENGINEER", scopes)
    state["user"] = user

    response = client.post(POST)

    assert response.status_code == 200
    assert response.json()["ai_report"]["executive_summary"] == "generated"
    assert calls["generate"][0]["created_by_user_id"] == user.id
    [activity] = calls["activity"]
    assert activity["event_type"] == "analysis.triggered"
    assert activity["project_id"] == PROJECT
    assert activity["actor"].actor_type == "api_key"
    assert activity["actor"].actor_id == user.id
    assert activity["entity_id"] == RIGHT
    assert activity["target_id"] == str(LEFT)
    assert activity["context"] == {"kind": "run_comparison"}
    assert calls["queue"] == calls["enqueue"] == []


@pytest.mark.parametrize("role", ["QA_ENGINEER", "RELEASE_MANAGER", "DEVELOPER", "ADMIN"])
def test_post_allows_a_signed_in_user_with_effective_analysis_permission(http, role):
    client, calls, state = http
    state["user"] = _user(role)

    response = client.post(POST)

    assert response.status_code == 200
    assert response.json()["ai_report"]["status"] == "ready"
    assert len(calls["generate"]) == 1
    [activity] = calls["activity"]
    assert activity["actor"].actor_type == "user"
    assert activity["actor"].actor_id == state["user"].id


def test_post_refuses_missing_effective_project_permission(http):
    client, calls, state = http
    state["user"] = _user("QA_ENGINEER")
    state["has_analysis_permission"] = False

    response = client.post(POST)

    assert response.status_code == 403
    assert "analysis.trigger" in response.json()["detail"]
    assert calls["activity"] == []
    assert calls["cache"] == calls["generate"] == calls["queue"] == calls["enqueue"] == []


def test_post_returns_a_pending_report_without_reenqueueing_it(http):
    client, calls, state = http
    state["user"] = _user("QA_ENGINEER")
    state["cached"] = QUEUED

    response = client.post(POST)

    assert response.status_code == 200
    assert response.json()["ai_report"]["status"] == "queued"
    assert calls["activity"] == []
    assert calls["generate"] == calls["queue"] == calls["enqueue"] == []


def test_post_timeout_preserves_attribution_and_dispatches_the_existing_worker(http):
    client, calls, state = http
    user = _user("QA_ENGINEER")
    state["user"] = user
    state["timeout"] = True

    response = client.post(POST)

    assert response.status_code == 200
    assert response.json()["ai_report"]["status"] == "queued"
    assert calls["queue"][0]["created_by_user_id"] == user.id
    assert calls["enqueue"] == [{
        "project_id": str(PROJECT),
        "left_run_id": str(LEFT),
        "right_run_id": str(RIGHT),
        "suite_name": None,
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize(("instance_role", "project_role", "allowed"), [
    ("QA_ENGINEER", "VIEWER", False),
    ("QA_ENGINEER", "QA_ENGINEER", True),
    ("DEVELOPER", "DEVELOPER", True),
])
async def test_effective_project_permission_intersects_instance_and_membership(instance_role, project_role, allowed):
    assert await deps.holds_role_for_project_write(
        _MembershipDb(project_role),
        _user(instance_role),
        PROJECT,
        UserRole.QA_ENGINEER,
        Permission.ANALYSIS_TRIGGER,
    ) is allowed


# ── Positive control through the real budget wrapper ──────────────────────────


@pytest.fixture
def real_generation(monkeypatch):
    """Use the real report service, agent, and budget wrapper with a scripted model."""
    reserved = {"n": 0}

    async def _scope(_db, _user, project_id=None):
        return PROJECT, {PROJECT}

    async def _compare(_db, left, right, **kwargs):
        payload = _comparison(selection=kwargs.get("selection"), suite_name=kwargs.get("suite_name"))
        payload.update({
            "regressed": 0, "fixed": 0, "still_failing": 0,
            "duration_spikes": 0, "delta_pass_rate": -5.0,
        })
        return payload

    async def _none(*_a, **_k):
        return None

    async def _holds(_db, user, _project_id, _min_role, _permission):
        return user.role in {"QA_ENGINEER", "QA_LEAD", "ADMIN"}

    async def _reserve(provider, model, *, input_tokens, max_output_tokens):
        reserved["n"] += 1
        return Reservation(key="k", project_id=str(PROJECT), estimated_usd=0.01, ttl_seconds=60)

    class _Uncapped:
        def is_capped(self):
            return False

    async def _cap(_project_id):
        return _Uncapped()

    async def _get_llm(*_a, **_k):
        return BudgetedLLM(FakeListChatModel(responses=[MODEL_ANSWER]), provider="ollama", model="llama3.1")

    monkeypatch.setattr(router, "resolve_project_scope", _scope)
    monkeypatch.setattr(router, "holds_role_for_project_write", _holds)
    monkeypatch.setattr(router, "record_activity", _none)
    monkeypatch.setattr(run_compare_service, "compare_runs", _compare)
    monkeypatch.setattr(run_compare_ai_service, "get_cached_report", _none)
    monkeypatch.setattr(run_compare_ai_service, "mark_queued", _none)
    monkeypatch.setattr(run_compare_ai_service, "_get_row", _none)
    monkeypatch.setattr("app.services.llm_cost_budget.check_and_apply_cap", _cap)
    monkeypatch.setattr(settings, "LLM_CLUSTER_MAX_CONCURRENT", 0)
    monkeypatch.setattr(llm_circuit_breaker, "require_available", _none)
    monkeypatch.setattr(llm_circuit_breaker.LLMCircuitBreaker, "record_failure", staticmethod(_none))
    monkeypatch.setattr(llm_circuit_breaker.LLMCircuitBreaker, "record_success", staticmethod(_none))
    monkeypatch.setattr(cost, "reserve", _reserve)
    monkeypatch.setattr(cost, "settle", _none)
    monkeypatch.setattr("app.services.llm_factory.get_llm", _get_llm)
    return reserved


@pytest.mark.asyncio
async def test_get_never_reaches_the_model_even_for_a_qa_engineer(real_generation):
    result = await router.compare_two_runs(
        left=LEFT, right=RIGHT, suite_name=None, include_ai_report=True,
        db=_Db(), current_user=_user("QA_ENGINEER"),
    )
    assert result["ai_report"] is None
    assert real_generation["n"] == 0


@pytest.mark.asyncio
async def test_explicit_post_reaches_the_budgeted_model_once(real_generation):
    result = await router.generate_run_compare_report(
        left=LEFT, right=RIGHT, suite_name=None,
        db=_Db(), current_user=_user("QA_ENGINEER"),
    )
    assert result["ai_report"]["executive_summary"] == "One test newly fails."
    assert real_generation["n"] == 1
