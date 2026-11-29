"""D-58 follow-up: the synchronous ``POST /plans/ai-create`` saves no plan on a model failure.

Owner decision 2026-11-28. The async route (the app's button) was fixed in batch 7;
this API-only route still answered 201 with a plan in no order when the model failed
(``ai_optimize_plan`` returns ``{"error": ...}`` and the route saved it anyway). Now:

* no model can answer -> 409 with the async route's sentence, before any model call;
* the model call fails, or its answer is unreadable -> 502 with the worker's sentence,
  and nothing is added or committed.

The failure cases drive the REAL ``ai_optimize_plan``, tool, ``get_llm`` and
``BudgetedLLM`` with a fake ``ChatOllama`` underneath (a mocked wrapper once hid a crash).
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

P = uuid.UUID("22222222-2222-4222-8222-222222222222")
URL = "/api/v1/test-management/plans/ai-create"


class _Session:
    """Any session the model path opens on its own (budget, usage); records writes."""

    def __init__(self, sink):
        self.sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *args, **kwargs):
        return MagicMock(scalar_one_or_none=MagicMock(return_value=None),
                         scalars=lambda: SimpleNamespace(all=lambda: []))

    def add(self, obj):
        self.sink.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.fixture
def world(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.core.deps as deps
    import app.db.postgres as postgres
    from app.db.postgres import get_db
    from app.routers import test_management
    from app.services import ai_config_resolver, llm_policy_service, model_status_service

    state = SimpleNamespace(
        cases=[SimpleNamespace(id=uuid.uuid4(), title="login", priority="high", test_type="functional",
                               estimated_duration_minutes=None)],
        ai={"provider": "ollama", "model": "qwen2.5:7b", "temperature": 0.1, "max_tokens": 256,
            # Its own base URL: the circuit breaker keys on it, so these failures open no other test's circuit.
            "base_url": f"http://127.0.0.1:{20000 + uuid.uuid4().int % 10000}",
            "offline_mode": False, "analysis_mode": "auto"},
        probe={"reachable": True, "models": ["qwen2.5:7b"], "error": None},
        built=[], side_writes=[],
    )

    async def _config(**_kwargs):
        return dict(state.ai)

    async def _probe(*_args, **_kwargs):
        return dict(state.probe)

    monkeypatch.setattr(ai_config_resolver, "get_effective_ai_config", _config)
    monkeypatch.setattr(model_status_service, "probe_ollama", _probe)
    monkeypatch.setattr(llm_policy_service, "enforce_provider_policy_async", AsyncMock())
    monkeypatch.setattr(deps, "resolve_project_scope", AsyncMock(return_value=(P, None)))
    monkeypatch.setattr(postgres, "AsyncSessionLocal", lambda: _Session(state.side_writes))

    async def _execute(*_args, **_kwargs):
        cases = state.cases
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

    state.db = SimpleNamespace(execute=AsyncMock(side_effect=_execute), add=MagicMock(),
                               flush=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock())

    async def _db():
        yield state.db

    user = SimpleNamespace(id=uuid.uuid4(), role="QA_ENGINEER", is_active=True, api_key_project_id=None,
                           full_name="qa", username="qa")
    app = FastAPI()
    app.include_router(test_management.router)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[deps.get_current_active_user] = lambda: user
    state.http = TestClient(app, raise_server_exceptions=False)
    return state


def _model(monkeypatch, world, *, raises: BaseException | None = None, answer: str = "never"):
    class _Model(FakeListChatModel):
        async def _agenerate(self, *args, **kwargs):
            if raises is not None:
                raise raises
            return await super()._agenerate(*args, **kwargs)

        def _generate(self, *args, **kwargs):
            if raises is not None:
                raise raises
            return super()._generate(*args, **kwargs)

    def _chat_ollama(**kwargs):
        world.built.append(kwargs)
        return _Model(responses=[answer] * 8)

    monkeypatch.setattr("langchain_ollama.ChatOllama", _chat_ollama)


def _post(world):
    return world.http.post(URL, json={"project_id": str(P), "plan_name": "AI plan"})


def _nothing_saved(world):
    world.db.add.assert_not_called()
    world.db.commit.assert_not_awaited()


def test_no_model_that_can_answer_is_refused_before_any_model_call(monkeypatch, world):
    from app.routers.test_management_plans import AI_PLAN_NO_MODEL

    _model(monkeypatch, world)
    world.probe = {"reachable": False, "models": [], "error": "refused"}

    resp = _post(world)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"].startswith(AI_PLAN_NO_MODEL)
    assert world.built == []
    _nothing_saved(world)


def test_a_failing_model_call_saves_no_plan(monkeypatch, world):
    from app.worker.tasks import AI_PLAN_NO_ANSWER

    _model(monkeypatch, world, raises=ConnectionError("connection refused"))

    resp = _post(world)

    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == AI_PLAN_NO_ANSWER
    assert world.built, "the real wrapper built the model client"
    _nothing_saved(world)


def test_an_unreadable_model_answer_saves_no_plan(monkeypatch, world):
    from app.worker.tasks import AI_PLAN_NO_ANSWER

    _model(monkeypatch, world, answer="I would run login first, then the rest.")

    resp = _post(world)

    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == AI_PLAN_NO_ANSWER
    _nothing_saved(world)
