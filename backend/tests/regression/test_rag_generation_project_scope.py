"""Regression: RAG generation endpoints were a systemic cross-tenant IDOR.

Bug pinned (review/rag-generation-service, 2026-06-02):

``rag_retrieve`` / ``rag_generate`` (body ``project_id``), ``list_stale_cases``
(query ``project_id``), and the case-id endpoints ``get_case_citations`` /
``dismiss_stale`` only required a role — never the caller's access to the
target project/case. So a QA_ENGINEER could retrieve another tenant's RAG
chunks, GENERATE+persist test cases into a foreign project, list its stale
cases, and read/dismiss its generated cases. Fix: verify project access
(``resolve_project_scope``) on the project_id endpoints, and a
case→project access helper on the case-id endpoints.
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient

pytest.importorskip("sqlalchemy")

from app.models.postgres import (  # noqa: E402
    GenerationBatch,
    GenerationCaseSource,
    ManagedTestCase,
    RequirementCoverage,
    User,
    UserRole,
)
from app.models.schemas import RagGenerateRequest, RagRetrieveRequest  # noqa: E402
from app.routers import rag_generation as rg  # noqa: E402
from app.services import feature_flags  # noqa: E402
from app.services import rag_generation_service as generation  # noqa: E402
from app.services import rag_retrieval_service as retrieval  # noqa: E402


def _deny(*_a, **_k):
    raise HTTPException(status_code=403, detail="Forbidden")


@pytest.mark.asyncio
async def test_rag_retrieve_denies_foreign_project():
    payload = SimpleNamespace(project_id=uuid.uuid4())
    with patch.object(rg, "resolve_project_scope", AsyncMock(side_effect=_deny)):
        with pytest.raises(HTTPException) as exc:
            await rg.rag_retrieve(
                payload=payload, db=AsyncMock(),
                current_user=SimpleNamespace(id=uuid.uuid4()),
            )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_rag_generate_denies_foreign_project_before_generating():
    payload = SimpleNamespace(project_id=uuid.uuid4())
    gen = AsyncMock(side_effect=AssertionError("must not generate for a foreign project"))
    with patch.object(rg, "resolve_project_scope", AsyncMock(side_effect=_deny)), \
         patch("app.services.rag_generation_service.grounded_generate", gen):
        with pytest.raises(HTTPException) as exc:
            await rg.rag_generate(
                payload=payload, db=AsyncMock(),
                current_user=SimpleNamespace(id=uuid.uuid4()),
            )
    assert exc.value.status_code == 403
    gen.assert_not_called()


@pytest.mark.asyncio
async def test_list_stale_cases_denies_foreign_project():
    with patch.object(rg, "resolve_project_scope", AsyncMock(side_effect=_deny)):
        with pytest.raises(HTTPException) as exc:
            await rg.list_stale_cases(
                project_id=uuid.uuid4(), page=1, size=20, db=AsyncMock(),
                current_user=SimpleNamespace(id=uuid.uuid4()),
            )
    assert exc.value.status_code == 403


# ── case → project access helper (citations / dismiss-stale) ─────────────────


@pytest.mark.asyncio
async def test_require_case_project_access_denies_foreign_case():
    case = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=case)
    with patch.object(rg, "resolve_project_scope", AsyncMock(side_effect=_deny)):
        with pytest.raises(HTTPException) as exc:
            await rg._require_case_project_access(db, SimpleNamespace(id=uuid.uuid4()), case.id)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_require_case_project_access_404_when_missing():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    with patch.object(rg, "resolve_project_scope", AsyncMock()):
        with pytest.raises(HTTPException) as exc:
            await rg._require_case_project_access(db, SimpleNamespace(id=uuid.uuid4()), uuid.uuid4())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_require_case_project_access_allows_own_case():
    case = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=case)
    scope = AsyncMock(return_value=(case.project_id, None))
    with patch.object(rg, "resolve_project_scope", scope):
        result = await rg._require_case_project_access(db, SimpleNamespace(id=uuid.uuid4()), case.id)
    assert result is case
    assert str(case.project_id) in str(scope.await_args)



@pytest.mark.asyncio
@pytest.mark.parametrize("generate", [False, True], ids=["preview", "generate"])
async def test_explicit_unavailable_source_refuses_the_entire_selection(generate):
    project_id, allowed_id, unavailable_id = (uuid.uuid4() for _ in range(3))
    db = AsyncMock()
    db.add = MagicMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [allowed_id])
    collection = AsyncMock()
    llm = AsyncMock()
    user = SimpleNamespace(id=uuid.uuid4())
    with (
        patch.object(rg, "resolve_project_scope", AsyncMock(return_value=(project_id, None))),
        patch("app.services.feature_flags.is_enabled", AsyncMock(return_value=True)),
        patch.object(generation, "require_rag_enabled_async", AsyncMock()),
        patch.object(retrieval, "_get_or_create_knowledge_collection", collection),
        patch.object(generation, "_call_llm_generate", llm),
        pytest.raises(HTTPException) as refused,
    ):
        source_ids = [allowed_id, unavailable_id]
        if generate:
            await rg.rag_generate(
                RagGenerateRequest(project_id=project_id, source_ids=source_ids, persist=True),
                db=db,
                current_user=user,
            )
        else:
            await rg.rag_retrieve(
                RagRetrieveRequest(project_id=project_id, source_ids=source_ids, query_text="Checkout"),
                db=db,
                current_user=user,
            )

    assert refused.value.status_code == 404
    assert refused.value.detail == "One or more selected knowledge sources are not available in this project"
    db.scalars.assert_awaited_once()
    statement = db.scalars.await_args.args[0]
    where = str(statement.whereclause)
    assert "knowledge_sources.project_id" in where
    assert "knowledge_sources.is_archived IS false" in where
    collection.assert_not_awaited()
    llm.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_pause_refuses_new_grounded_work_and_preserves_admitted_draft(monkeypatch):
    project_id, source_id, author_id = (uuid.uuid4() for _ in range(3))
    author = User(id=author_id, role=UserRole.QA_ENGINEER, username="draft-author", is_active=True)
    chunk = retrieval.RetrievedChunk(
        vector_id="refresh-guide",
        source_id=source_id,
        source_title="Checkout guide",
        section_heading="Refresh",
        chunk_text="The discount survives a refresh.",
        chunk_text_preview="The discount survives a refresh.",
        relevance_score=0.95,
        requirement_id="CHECKOUT-1",
    )
    provider_entered, resume_provider = asyncio.Event(), asyncio.Event()
    enabled = True

    async def flag_value(name, **scope):
        if name != "knowledge_rag":
            return False
        assert scope["project_id"] == project_id
        assert scope["user"] is author
        return enabled

    async def generate(_prompt, _config, **_scope):
        assert not provider_entered.is_set(), "Paused request reached the model"
        provider_entered.set()
        await resume_provider.wait()
        return [{"title": "CHECKOUT-1 refresh", "steps": [], "evidence_ids": ["EVIDENCE-1"]}]

    rows = []
    committed = []

    async def flush():
        for row in rows:
            if isinstance(row, (GenerationBatch, ManagedTestCase)) and row.id is None:
                row.id = uuid.uuid4()

    async def write():
        committed[:] = rows

    writer = SimpleNamespace(
        add=rows.append,
        flush=flush,
        commit=AsyncMock(side_effect=write),
        execute=AsyncMock(return_value=SimpleNamespace(
            all=lambda: [SimpleNamespace(id=source_id, content_hash="a" * 64)],
        )),
    )
    reader = SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, identity: next(
            row for row in committed if isinstance(row, model) and row.id == identity
        )),
        execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(
            all=lambda: [row for row in committed if isinstance(row, GenerationCaseSource)]
        ))),
    )

    async def read_actor():
        return author

    async def request_session(request: Request):
        return reader if request.method == "GET" else writer

    app = FastAPI()
    app.include_router(rg.router)
    app.dependency_overrides[rg.get_current_active_user] = read_actor
    app.dependency_overrides[rg.get_db] = request_session
    scope_check = AsyncMock(return_value=(project_id, {project_id}))
    context = AsyncMock(return_value=[chunk])
    model = AsyncMock(side_effect=generate)
    monkeypatch.setattr(rg, "resolve_project_scope", scope_check)
    monkeypatch.setattr(feature_flags, "is_enabled", flag_value)
    monkeypatch.setattr(generation, "retrieve_chunks", context)
    monkeypatch.setattr(generation, "_call_llm_generate", model)

    root = "/api/v1/test-management/cases"
    payload = {
        "project_id": str(project_id),
        "source_ids": [str(source_id)],
        "persist": True,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        pending = asyncio.create_task(client.post(root + "/rag-generate", json=payload))
        try:
            await asyncio.wait_for(provider_entered.wait(), timeout=5)
            assert not pending.done()
            (batch,) = rows
            assert batch.status == "pending" and committed == []

            enabled = False
            refused = await asyncio.wait_for(
                client.post(root + "/rag-generate", json=payload), timeout=5,
            )
            assert refused.status_code == 503
            assert "Knowledge RAG feature is not enabled" in refused.json()["detail"]
            assert rows == [batch] and committed == []
        finally:
            resume_provider.set()
            accepted = await asyncio.wait_for(pending, timeout=5)

        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["batch_id"] == str(batch.id)
        (case_id,) = accepted.json()["created_ids"]
        readback = await client.get(f"{root}/{case_id}/citations")

    assert readback.status_code == 200, readback.text
    (citation,) = readback.json()
    assert (citation["source_id"], citation["chunk_vector_id"], citation["chunk_text_preview"]) == (
        str(source_id), chunk.vector_id, chunk.chunk_text_preview,
    )
    (case,) = [row for row in committed if isinstance(row, ManagedTestCase)]
    assert (str(case.id), case.status, case.version, case.generation_batch_id) == (
        case_id, "draft", 1, batch.id,
    )
    assert batch.status == "complete"
    # The admitted request's coverage claim names the same saved Draft (AI-S10).
    (coverage,) = [row for row in committed if isinstance(row, RequirementCoverage)]
    assert (coverage.requirement_id, coverage.coverage_status, coverage.covered_by_case_ids) == (
        "CHECKOUT-1", "covered", [case_id],
    )
    scope_check.assert_awaited_with(reader, author, str(project_id))
    writer.commit.assert_awaited_once()
    context.assert_awaited_once()
    model.assert_awaited_once()
