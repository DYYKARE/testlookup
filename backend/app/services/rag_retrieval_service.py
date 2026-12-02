"""RAG retrieval service — query ChromaDB knowledge_chunks for relevant evidence (RAG-7)."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Optional

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.postgres import KnowledgeChunk, KnowledgeSource, User
from app.services.knowledge_chunking_service import _get_or_create_knowledge_collection

logger = structlog.get_logger(__name__)


class RagSourceSelectionUnavailable(RuntimeError):
    """A selected knowledge source is unavailable to this project."""


class RagRetrievalUnavailable(RuntimeError):
    """The knowledge index could not execute a retrieval."""

    def __init__(self, *, timed_out: bool = False) -> None:
        self.reason = "retrieval_timeout" if timed_out else "retrieval_unavailable"
        super().__init__("Knowledge retrieval timed out" if timed_out else "Knowledge retrieval is temporarily unavailable")


@dataclass
class RetrievedChunk:
    vector_id: str
    source_id: uuid.UUID
    source_title: str
    section_heading: Optional[str]
    chunk_text: str
    relevance_score: float
    requirement_id: Optional[str]
    chunk_text_preview: Optional[str] = None
    canonical_url: Optional[str] = None


async def retrieve_chunks(
    db: AsyncSession,
    project_id: uuid.UUID,
    query_text: str,
    source_ids: Optional[list[uuid.UUID]] = None,
    top_k: int = 10,
    min_score: float = 0.0,
    user: Optional[User] = None,
) -> list[RetrievedChunk]:
    """
    Query ChromaDB knowledge_chunks collection and return ranked results
    with citation metadata. Filters by project scope and optionally by source_ids.
    """
    from app.services.feature_flags import is_enabled
    # The chunks are this project's, retrieved for ``user``: ask for both, so
    # a project or role allow-list on knowledge_rag means what it says.
    if not await is_enabled("knowledge_rag", project_id=project_id, user=user):
        return []

    if source_ids:
        # Resolve the explicit selection in PostgreSQL before opening the
        # vector store. A partial match must not silently change the inputs.
        selected_ids = set(source_ids)
        available = await db.scalars(
            select(KnowledgeSource.id).where(
                KnowledgeSource.project_id == project_id,
                KnowledgeSource.id.in_(selected_ids),
                KnowledgeSource.is_archived.is_(False),
            )
        )
        if set(available.all()) != selected_ids:
            raise RagSourceSelectionUnavailable(
                "One or more selected knowledge sources are not available in this project"
            )
        source_ids = list(dict.fromkeys(source_ids))

    timeout_seconds = settings.KNOWLEDGE_RETRIEVAL_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(timeout_seconds):
            chunks = await _retrieve_vector_chunks(project_id, query_text, source_ids, top_k)
    except TimeoutError:
        logger.warning("chromadb_retrieval_timed_out", reason="retrieval_timeout", timeout_seconds=timeout_seconds)
        raise RagRetrievalUnavailable(timed_out=True) from None

    # Filter by min_score
    if min_score > 0:
        chunks = [c for c in chunks if c.relevance_score >= min_score]

    # Enrich with source titles and classification from PostgreSQL
    source_id_set = {c.source_id for c in chunks}
    if source_id_set:
        vector_id_set = {c.vector_id for c in chunks}
        result = await db.execute(
            select(
                KnowledgeSource.id,
                KnowledgeSource.title,
                KnowledgeSource.classification,
                KnowledgeSource.canonical_url,
                KnowledgeChunk.vector_id,
            ).join(
                KnowledgeChunk,
                KnowledgeChunk.source_id == KnowledgeSource.id,
            ).where(
                KnowledgeSource.id.in_(source_id_set),
                KnowledgeSource.project_id == project_id,
                KnowledgeSource.is_archived.is_(False),
                KnowledgeChunk.project_id == project_id,
                KnowledgeChunk.vector_id.in_(vector_id_set),
                KnowledgeChunk.is_active.is_(True),
            )
        )
        active_rows = result.all()
        source_meta = {
            row.id: (row.title, row.classification or "internal", row.canonical_url)
            for row in active_rows
        }
        active_pairs = {(row.id, row.vector_id) for row in active_rows}
        # PostgreSQL is authoritative for source lifecycle and tenancy. Stale
        # or corrupted vectors must not survive a source archive/delete,
        # failed partial upsert, failed vector retirement, or borrow metadata
        # from another project. Every returned vector must have its own active
        # relational KnowledgeChunk row.
        chunks = [
            chunk
            for chunk in chunks
            if (chunk.source_id, chunk.vector_id) in active_pairs
        ]
        for chunk in chunks:
            title, classification, canonical_url = source_meta[chunk.source_id]
            chunk.source_title = title
            chunk.canonical_url = canonical_url

            # RAG-13: Apply redaction to chunk text before it reaches the UI or LLM
            from app.services.rag_redaction_service import redact_chunk_text
            chunk.chunk_text = redact_chunk_text(chunk.chunk_text, classification)
            chunk.chunk_text_preview = chunk.chunk_text[:500] if chunk.chunk_text else None

    return chunks


async def _retrieve_vector_chunks(
    project_id: uuid.UUID, query_text: str, source_ids: list[uuid.UUID] | None, top_k: int,
) -> list[RetrievedChunk]:
    try:
        collection = await _get_or_create_knowledge_collection()
    except Exception:
        logger.warning("chromadb_unavailable_for_retrieval", reason="retrieval_unavailable")
        raise RagRetrievalUnavailable() from None

    scope = [{"project_id": {"$eq": str(project_id)}}, {"is_active": {"$eq": 1}}]
    if not source_ids:
        results = await _query_collection(collection, query_text, top_k, {"$and": scope})
        return _parse_results(results)

    chunks: list[RetrievedChunk] = []
    for source_id in source_ids:
        where = {"$and": [*scope, {"source_id": {"$eq": str(source_id)}}]}
        results = await _query_collection(collection, query_text, top_k, where)
        # A mismatched result must not displace an authoritative selection.
        chunks.extend(chunk for chunk in _parse_results(results) if chunk.source_id == source_id)
    chunks.sort(key=lambda chunk: chunk.relevance_score, reverse=True)
    return chunks[:top_k]


async def _query_collection(collection, query_text: str, top_k: int, where: dict) -> dict:
    try:
        return await asyncio.to_thread(
            collection.query,
            query_texts=[query_text],
            n_results=top_k,
            where=where,
            include=["documents", "distances", "metadatas"],
        )
    except Exception:
        logger.warning("chromadb_query_unavailable_for_retrieval", reason="retrieval_unavailable")
        raise RagRetrievalUnavailable() from None


def _parse_results(results: dict) -> list[RetrievedChunk]:
    """Parse ChromaDB query results into RetrievedChunk list."""
    chunks: list[RetrievedChunk] = []
    if not results or not results.get("ids") or not results["ids"][0]:
        return chunks

    ids = results["ids"][0]
    documents = results.get("documents", [[]])[0]
    distances = results.get("distances", [[]])[0]
    metadatas = results.get("metadatas", [[]])[0]

    for i, vid in enumerate(ids):
        meta = metadatas[i] if i < len(metadatas) else {}
        doc = documents[i] if i < len(documents) else ""
        # ChromaDB returns cosine distance, convert to similarity score
        distance = distances[i] if i < len(distances) else 1.0
        score = max(0.0, 1.0 - distance)

        try:
            source_id = uuid.UUID(meta.get("source_id", ""))
        except (ValueError, AttributeError):
            continue

        chunks.append(RetrievedChunk(
            vector_id=vid,
            source_id=source_id,
            source_title="",  # enriched later
            section_heading=meta.get("section_heading") or None,
            chunk_text=doc,
            relevance_score=round(score, 4),
            requirement_id=meta.get("requirement_id") or None,
            chunk_text_preview=doc[:500] if doc else None,
        ))

    return chunks
