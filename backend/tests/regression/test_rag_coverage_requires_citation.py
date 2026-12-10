"""Regression (AI-S10): generated text alone must not mark a requirement covered.

Bug pinned (AI-native pilot handoff, 2026-12-05):

``rag_generation_service._map_coverage`` set ``coverage_status="covered"``
whenever a retrieved requirement identifier appeared anywhere in the raw
generated case JSON. A case that merely named ``CHECKOUT-2`` in its title,
with no validated citation, recorded durable coverage for it, and the row
never said which saved Draft supported the claim. Fix: support needs a
distinct candidate whose validated citation resolves to a chunk of that
requirement; saved Drafts are listed, and a preview claims no case.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("sqlalchemy")

from app.models.postgres import (  # noqa: E402
    GenerationBatch,
    GenerationCaseSource,
    ManagedTestCase,
    RequirementCoverage,
    User,
    UserRole,
)
from app.services import rag_generation_service as generation  # noqa: E402
from app.services.rag_retrieval_service import RetrievedChunk  # noqa: E402


def _chunk(source_id: uuid.UUID, vector_id: str, requirement_id: str) -> RetrievedChunk:
    return RetrievedChunk(
        vector_id=vector_id,
        source_id=source_id,
        source_title="Checkout guide",
        section_heading="Checkout",
        chunk_text=f"{requirement_id} synthetic requirement text.",
        chunk_text_preview=f"{requirement_id} synthetic requirement text.",
        relevance_score=0.9,
        requirement_id=requirement_id,
    )


#: EVIDENCE-1 = CHECKOUT-1, EVIDENCE-2 = CHECKOUT-2, EVIDENCE-3 = CHECKOUT-3.
CANDIDATES = [
    # Positive control: a validated citation to CHECKOUT-1.
    {"title": "Discount survives a refresh", "steps": [], "evidence_ids": ["EVIDENCE-1"]},
    # Unsupported: names CHECKOUT-2 and CHECKOUT-3 but cites nothing valid.
    {
        "title": "CHECKOUT-2 and CHECKOUT-3 are mentioned only",
        "description": "Covers CHECKOUT-2.",
        "steps": [],
        "evidence_ids": ["EVIDENCE-9"],
    },
    # Duplicate of the positive control (case and spacing differ).
    {"title": "discount  survives a REFRESH", "steps": [], "evidence_ids": ["EVIDENCE-1"]},
]


async def _generate(monkeypatch, *, persist: bool):
    project_id, source_id = uuid.uuid4(), uuid.uuid4()
    author = User(id=uuid.uuid4(), role=UserRole.QA_ENGINEER, username="author", is_active=True)
    chunks = [
        _chunk(source_id, "vec-1", "CHECKOUT-1"),
        _chunk(source_id, "vec-2", "CHECKOUT-2"),
        _chunk(source_id, "vec-3", "CHECKOUT-3"),
    ]
    rows: list = []

    async def flush():
        for row in rows:
            if isinstance(row, (GenerationBatch, ManagedTestCase)) and row.id is None:
                row.id = uuid.uuid4()

    db = SimpleNamespace(
        add=rows.append,
        flush=flush,
        commit=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(
            all=lambda: [SimpleNamespace(id=source_id, content_hash="a" * 64)],
        )),
    )
    monkeypatch.setattr(generation, "require_rag_enabled_async", AsyncMock())
    monkeypatch.setattr(generation, "retrieve_chunks", AsyncMock(return_value=chunks))
    monkeypatch.setattr(generation, "_call_llm_generate", AsyncMock(return_value=[dict(c) for c in CANDIDATES]))
    monkeypatch.setattr(generation, "audit_event", AsyncMock())
    monkeypatch.setattr("app.services.rag_faithfulness_service.evaluate", AsyncMock(return_value=None))
    monkeypatch.setattr(generation, "stage_test_case_snapshot", lambda *_a, **_k: None)
    result = await generation.grounded_generate(
        db, project_id, "Verify checkout", [source_id], None, author, persist=persist,
    )
    coverage = {row.requirement_id: row for row in rows if isinstance(row, RequirementCoverage)}
    return result, rows, coverage


@pytest.mark.asyncio
async def test_saved_drafts_cover_only_the_requirement_they_cite(monkeypatch):
    result, rows, coverage = await _generate(monkeypatch, persist=True)

    # Authored Drafts and their readback are unchanged: every candidate is saved.
    drafts = [row for row in rows if isinstance(row, ManagedTestCase)]
    assert [str(case.id) for case in drafts] == result.created_ids
    assert len(drafts) == 3 and {case.status for case in drafts} == {"draft"}
    links = [row for row in rows if isinstance(row, GenerationCaseSource)]
    assert [(link.case_id, link.chunk_vector_id) for link in links] == [
        (drafts[0].id, "vec-1"), (drafts[2].id, "vec-1"),
    ]

    assert set(coverage) == {"CHECKOUT-1", "CHECKOUT-2", "CHECKOUT-3"}
    cited = coverage["CHECKOUT-1"]
    # The duplicate candidate is saved but is not a second, distinct supporter.
    assert (cited.coverage_status, cited.covered_by_case_ids) == ("covered", [result.created_ids[0]])
    for mentioned_only in ("CHECKOUT-2", "CHECKOUT-3"):
        row = coverage[mentioned_only]
        assert (row.coverage_status, row.covered_by_case_ids) == ("uncovered", None)
    assert result.gaps_noted == ["CHECKOUT-2", "CHECKOUT-3"]
    assert result.coverage_summary == "1/3 requirements covered (33%)"


@pytest.mark.asyncio
async def test_preview_claims_no_saved_case(monkeypatch):
    result, rows, coverage = await _generate(monkeypatch, persist=False)

    assert result.created_ids == []
    assert not [row for row in rows if isinstance(row, (ManagedTestCase, GenerationCaseSource))]
    cited = coverage["CHECKOUT-1"]
    assert (cited.coverage_status, cited.covered_by_case_ids) == ("proposed", None)
    assert coverage["CHECKOUT-2"].coverage_status == "uncovered"
    assert result.gaps_noted == ["CHECKOUT-2", "CHECKOUT-3"]
    assert result.coverage_summary == "1/3 requirements cited by unsaved candidates (33%)"
