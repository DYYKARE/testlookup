"""Pilot Draft dependency states and metadata-only failure reporting."""

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.models.postgres import UserRole

from app.models.schemas import RagGenerateRequest, RagRetrieveRequest
from app.routers import rag_generation as router
from app.services import rag_generation_service as generation
from app.services import rag_retrieval_service as retrieval

WITHHELD_CONTENT = "private-requirement-canary"


@pytest.fixture
def workflow(monkeypatch):
    project_id, source_id = uuid.uuid4(), uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [source_id])
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.QA_ENGINEER)
    monkeypatch.setattr(router, "resolve_project_scope", AsyncMock())
    monkeypatch.setattr("app.services.feature_flags.is_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(generation, "require_rag_enabled_async", AsyncMock())
    return project_id, source_id, db, user


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["open", "query", "empty"])
async def test_draft_and_preview_distinguish_index_unavailable_from_empty(workflow, monkeypatch, operation):
    project_id, source_id, db, user = workflow
    collection = SimpleNamespace(query=MagicMock(return_value={}))
    lookup = AsyncMock(return_value=collection)
    if operation == "open":
        lookup.side_effect = ConnectionError(WITHHELD_CONTENT)
    elif operation == "query":
        collection.query.side_effect = ConnectionError(WITHHELD_CONTENT)
    retrieval_log = MagicMock()
    generation_log = MagicMock()
    model = AsyncMock()
    monkeypatch.setattr(retrieval, "_get_or_create_knowledge_collection", lookup)
    monkeypatch.setattr(retrieval, "logger", retrieval_log)
    monkeypatch.setattr(generation, "logger", generation_log)
    monkeypatch.setattr(generation, "_call_llm_generate", model)

    with pytest.raises(HTTPException) as response:
        await router.rag_generate(
            payload=RagGenerateRequest(project_id=project_id, source_ids=[source_id], persist=True),
            db=db,
            current_user=user,
        )

    assert response.value.status_code == (409 if operation == "empty" else 503)
    assert WITHHELD_CONTENT not in response.value.detail
    assert generation_log.error.call_args.kwargs["reason"] == (
        "insufficient_evidence" if operation == "empty" else "retrieval_unavailable"
    )
    assert "error" not in generation_log.error.call_args.kwargs
    preview = router.rag_retrieve(
        payload=RagRetrieveRequest(project_id=project_id, source_ids=[source_id], query_text="Checkout"),
        db=db,
        current_user=user,
    )
    if operation == "empty":
        assert (await preview).total == 0
        retrieval_log.warning.assert_not_called()
    else:
        with pytest.raises(HTTPException) as preview_response:
            await preview
        assert preview_response.value.status_code == 503
        assert preview_response.value.detail == response.value.detail
        assert retrieval_log.warning.call_args.kwargs == {"reason": "retrieval_unavailable"}
    model.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["provider_payload", "unavailable", "raised", "timeout"])
async def test_draft_provider_faults_keep_only_stable_reason(workflow, monkeypatch, failure):
    project_id, _, db, user = workflow
    model = AsyncMock(return_value={"test_cases": [], "error": WITHHELD_CONTENT})
    if failure == "unavailable":
        model.return_value["error_code"] = "model_unavailable"
    elif failure == "raised":
        model.side_effect = ConnectionError(WITHHELD_CONTENT)
    elif failure == "timeout":
        model.side_effect = TimeoutError(WITHHELD_CONTENT)
    log = MagicMock()
    monkeypatch.setattr("app.services.test_case_ai_agent.ai_generate_test_cases", model)
    monkeypatch.setattr("app.services.llm_factory.live_llm_timeout_seconds", AsyncMock(return_value=3))
    monkeypatch.setattr(generation, "logger", log)

    with pytest.raises(HTTPException) as response:
        await router.rag_generate(
            payload=RagGenerateRequest(project_id=project_id, prompt_text="Checkout", persist=True),
            db=db,
            current_user=user,
        )

    assert response.value.status_code == 503
    assert WITHHELD_CONTENT not in response.value.detail
    assert WITHHELD_CONTENT not in str(log.mock_calls)
    expected_reasons = {"timeout": "item_timeout", "unavailable": "model_unavailable"}
    assert log.error.call_args.kwargs["reason"] == expected_reasons.get(failure, "engine_error")
    if failure == "timeout":
        log.warning.assert_called_once_with("llm_generation_timed_out", timeout_seconds=3)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["open", "query"])
async def test_retrieval_deadline_completes_the_request(workflow, monkeypatch, stage):
    project_id, source_id, db, user = workflow
    cancelled = asyncio.Event()
    log = MagicMock()

    async def stalled(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(retrieval.settings, "KNOWLEDGE_RETRIEVAL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(retrieval, "logger", log)
    if stage == "open":
        monkeypatch.setattr(retrieval, "_get_or_create_knowledge_collection", stalled)
    else:
        monkeypatch.setattr(retrieval, "_get_or_create_knowledge_collection", AsyncMock())
        monkeypatch.setattr(retrieval, "_query_collection", stalled)
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router.get_db] = lambda: db
    app.dependency_overrides[router.get_current_active_user] = lambda: user

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async with asyncio.timeout(3):
            response = await client.post(
                "/api/v1/test-management/cases/rag-retrieve",
                json={"project_id": str(project_id), "source_ids": [str(source_id)], "query_text": "Checkout"},
            )

    assert response.status_code == 503
    assert response.json() == {"detail": "Knowledge retrieval timed out"}
    assert cancelled.is_set()
    log.warning.assert_called_once_with(
        "chromadb_retrieval_timed_out", reason="retrieval_timeout", timeout_seconds=0.01,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["setup", "dispatch"])
async def test_generation_tool_never_logs_or_returns_provider_exception_content(monkeypatch, caplog, stage):
    from app.services import test_case_ai_agent as agent

    model = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError(WITHHELD_CONTENT)))
    get_llm = AsyncMock(return_value=model)
    if stage == "setup":
        get_llm.side_effect = RuntimeError(WITHHELD_CONTENT)
    monkeypatch.setattr(agent, "get_llm", get_llm)
    response = await agent.generate_test_cases_tool.ainvoke({"requirements": "Checkout"})

    assert json.loads(response)["error_code"] == "model_unavailable"
    assert WITHHELD_CONTENT not in response
    assert WITHHELD_CONTENT not in caplog.text
    assert caplog.records[-1].reason == "model_unavailable"
    assert caplog.records[-1].exc_info is None
