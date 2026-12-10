"""What a project reset leaves outside PostgreSQL and MongoDB, and its removal.

A reset deletes the project's runs. Their uploaded originals in object
storage and their entries in the search index were never visited: the run rows
were the only way to find them, so once those were gone no later purge,
preview or deletion job could reach the objects. "Wipe project data" left the
unredacted uploads behind for good.

The reset now notes, before it deletes the runs, which object prefixes and run
ids they had (:func:`collect`). After its commit a background task removes
them (:func:`purge`). After, not before: a reset that rolls back must not have
deleted anything, and deleting thousands of prefixes does not fit in a request.
"""
from __future__ import annotations

import uuid
from typing import Any, Sequence

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.postgres import TestRun

logger = structlog.get_logger(__name__)

#: Runs handed to one background task.
RUNS_PER_TASK = 200
#: A run has its canonical prefix and at most one stored legacy prefix.
PREFIXES_PER_RUN = 2


async def collect(db: AsyncSession, project_id: uuid.UUID) -> dict[str, list[str]]:
    """The object prefixes and run ids of every run of the project, read before the runs are deleted.

    A run's canonical prefix is ``uploads/{project}/{run}/``. Its stored
    ``minio_prefix`` comes from the uploader, so it is kept only when it lies
    inside the project (``run_deletion_service.safe_artifact_prefixes``); one
    that does not is reported in ``refused`` and never deleted.
    """
    from app.services.run_deletion_service import safe_artifact_prefixes

    rows = (
        await db.execute(
            select(TestRun.id, TestRun.minio_prefix).where(TestRun.project_id == project_id)
        )
    ).all()
    run_ids: list[str] = []
    prefixes: list[str] = []
    refused: list[str] = []
    for run_id, minio_prefix in rows:
        run_ids.append(str(run_id))
        safe, not_safe = safe_artifact_prefixes(project_id, run_id, minio_prefix)
        prefixes.extend(safe)
        refused.extend(not_safe)
    return {
        "run_ids": run_ids,
        "prefixes": list(dict.fromkeys(prefixes)),
        "refused": list(dict.fromkeys(refused)),
    }


def batches(pending: dict[str, list[str]]) -> list[dict[str, Any]]:
    """Split what :func:`collect` found into task-sized pieces.

    Run ids and prefixes are dealt out separately: a piece need not carry the
    prefixes of its own runs, only every list must be handed over exactly once.
    """
    run_ids = list(pending.get("run_ids") or [])
    prefixes = list(pending.get("prefixes") or [])
    pieces: list[dict[str, Any]] = []
    start = 0
    while start < len(run_ids) or start * PREFIXES_PER_RUN < len(prefixes):
        pieces.append({
            "run_ids": run_ids[start:start + RUNS_PER_TASK],
            "prefixes": prefixes[
                start * PREFIXES_PER_RUN:(start + RUNS_PER_TASK) * PREFIXES_PER_RUN
            ],
        })
        start += RUNS_PER_TASK
    return pieces


async def purge(
    project_id: uuid.UUID, run_ids: Sequence[str], prefixes: Sequence[str]
) -> dict[str, Any]:
    """Delete the objects under ``prefixes`` and the runs' search-index documents.

    Every prefix is checked again to lie inside the project before it is
    deleted: the list travelled through the task queue. A store that cannot be
    reached is reported (``None`` for the index, an ``errors`` count for
    objects) and the rest is still attempted.
    """
    from app.db.storage import get_storage_provider
    from app.services.semantic_search import purge_runs_documents

    project = str(project_id)
    inside = (f"uploads/{project}/", f"{project}/")
    storage = get_storage_provider()
    objects_deleted = 0
    errors = 0
    skipped = 0
    for prefix in prefixes:
        if not isinstance(prefix, str) or ".." in prefix or not prefix.startswith(inside):
            skipped += 1
            continue
        try:
            objects_deleted += int(await storage.delete_prefix(prefix) or 0)
        except Exception as exc:  # noqa: BLE001 - one prefix must not stop the rest
            errors += 1
            logger.warning("project_reset_object_delete_failed", project_id=project, error_type=type(exc).__name__)
    try:
        index_documents = await purge_runs_documents(project, list(run_ids), execute=True)
    except Exception as exc:  # noqa: BLE001
        index_documents = None
        logger.warning("project_reset_index_purge_failed", project_id=project, error_type=type(exc).__name__)
    return {
        "prefixes": len(prefixes),
        "prefixes_skipped": skipped,
        "objects_deleted": objects_deleted,
        "object_errors": errors,
        "search_index_documents": index_documents,
    }
