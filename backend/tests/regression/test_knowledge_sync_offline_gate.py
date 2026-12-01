"""Regression: knowledge sync fetched external content even in offline mode.

Bug pinned (review/knowledge-sync-service, 2026-06-02): ``run_sync`` had no
``AI_OFFLINE_MODE`` gate (nor did the connectors / router), so syncing a
Jira / Confluence / external-URL source made outbound network calls even when
the air-gapped kill switch was on — violating "offline mode is a hard gate
above feature flags". Fix: short-circuit external-fetch source types before
touching the network (UPLOADED_DOC stays enabled: it is read from the
deployment's own object storage).

2026-11-19: INTERNAL_URL is gated too. It was left out as "same-network", but
it is fetched by the same public-only connector as EXTERNAL_URL, so in offline
mode it was a way to reach a public host.
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

pytest.importorskip("sqlalchemy")

from app.core.config import settings  # noqa: E402
from app.db import storage  # noqa: E402
from app.models.postgres import KnowledgeSourceType  # noqa: E402
from app.services import knowledge_sync_service as svc  # noqa: E402
from app.services.connectors.base import ConnectorFetchError, FetchedContent  # noqa: E402


def _source(source_type: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), source_type=source_type,
        canonical_url="https://example.com/x", external_id=None,
        content_hash="h", sync_status="synced", sync_error=None,
        last_synced_at=None, storage_path=None, created_at=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stype", [
    KnowledgeSourceType.JIRA_ISSUE.value,
    KnowledgeSourceType.JIRA_EPIC.value,
    KnowledgeSourceType.CONFLUENCE_PAGE.value,
    KnowledgeSourceType.INTERNAL_URL.value,
    KnowledgeSourceType.EXTERNAL_URL.value,
])
async def test_offline_skips_external_fetch_without_connector(stype):
    db = AsyncMock()
    with patch.object(settings, "AI_OFFLINE_MODE", True), \
         patch.object(svc, "get_connector", MagicMock(side_effect=AssertionError("must not fetch"))) as gc:
        result = await svc.run_sync(db, _source(stype), trigger="manual")

    assert result["status"] == "skipped"
    assert result["reason"] == "offline_mode"
    gc.assert_not_called()        # no connector resolved → no network call
    db.commit.assert_not_awaited()  # no state mutation persisted


@pytest.fixture
def sealed_uploaded_source(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "AI_OFFLINE_MODE", True)
    monkeypatch.setattr(settings, "LOCAL_STORAGE_PATH", str(tmp_path))
    local = storage.LocalStorageProvider()
    monkeypatch.setattr(storage, "get_storage_provider", lambda: local)

    source = _source(KnowledgeSourceType.UPLOADED_DOC.value)
    source.canonical_url = f"{source.project_id}/knowledge.txt"
    db = AsyncMock()
    db.add = MagicMock()
    return source, local, db


@pytest.mark.asyncio
async def test_offline_worker_reads_the_uploaded_document_from_platform_storage(sealed_uploaded_source):
    source, local, db = sealed_uploaded_source
    body = "Fixture document for the sealed profile"
    await local.put_object(
        key=source.canonical_url, content=body.encode(), bucket=settings.KNOWLEDGE_DOCS_BUCKET,
    )
    source.content_hash = FetchedContent.compute_hash(body)

    result = await svc.run_sync(db, source, trigger="manual")

    # A hash match proves the connector read the source and used the normal sync path.
    assert result["status"] == "skipped"
    assert "reason" not in result
    assert source.sync_status == "synced"
    assert source.last_synced_at is not None
    db.add.assert_called_once()
    event = db.add.call_args.args[0]
    assert event.status == "skipped"
    assert event.content_hash == source.content_hash
    assert db.commit.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "message", "retryable"), [
    ("missing", "Document not found in storage", False),
    ("unavailable", "Failed to download document from storage", True),
    ("timeout", "Knowledge document storage read timed out", True),
])
async def test_offline_worker_records_safe_storage_failure_before_indexing(
    monkeypatch, sealed_uploaded_source, failure, message, retryable,
):
    source, local, db = sealed_uploaded_source
    marker = "fixture-worker-storage-diagnostic-marker"
    source.canonical_url = f"{source.project_id}/{marker}.txt"
    if failure == "unavailable":
        monkeypatch.setattr(local, "get_object_content", AsyncMock(side_effect=OSError(marker)))
    elif failure == "timeout":
        async def stalled_read(*, key, bucket):
            await asyncio.Event().wait()

        monkeypatch.setattr(local, "get_object_content", stalled_read)
        monkeypatch.setattr(settings, "KNOWLEDGE_SYNC_TIMEOUT_SECONDS", 0)
    no_write = AsyncMock(side_effect=AssertionError("must not store raw content after read failure"))
    monkeypatch.setattr(svc, "store_raw_content", no_write)

    with capture_logs() as logs:
        sync = svc.run_sync(db, source, trigger="manual")
        if retryable:
            with pytest.raises(ConnectorFetchError) as error:
                await asyncio.wait_for(sync, timeout=2)
            assert error.value.retryable is True
            assert error.value.__suppress_context__ is True
            assert str(error.value) == message
        else:
            result = await sync
            assert result["status"] == "failed"
            assert result["error"] == message

    assert marker not in repr(logs)
    assert source.sync_status == "failed"
    assert source.sync_error == message
    assert source.content_hash == "h"
    assert source.storage_path is None
    db.add.assert_called_once()
    event = db.add.call_args.args[0]
    assert event.status == "failed"
    assert event.error_message == source.sync_error
    assert event.content_changed is False
    assert db.commit.await_count == 2
    db.execute.assert_not_awaited()
    no_write.assert_not_awaited()


@pytest.mark.asyncio
async def test_online_external_proceeds_to_fetch():
    conn = MagicMock()
    conn.fetch_content = AsyncMock(side_effect=ConnectorFetchError("stop", retryable=False))
    db = AsyncMock()
    db.add = MagicMock()
    from app.services import defect_jira_service

    # A Jira source first asks which Jira project its project may read: here
    # the project has no Jira key, so the sync is not narrowed.
    no_key = AsyncMock(return_value=defect_jira_service.JiraKeyScope(project_key=None, default_key=None, any_key=False))
    with patch.object(settings, "AI_OFFLINE_MODE", False), \
         patch.object(defect_jira_service, "jira_key_scope", no_key), \
         patch.object(svc, "bind_to_deployment", AsyncMock(return_value=conn)), \
         patch.object(svc, "get_connector", MagicMock(return_value=conn)) as gc:
        result = await svc.run_sync(db, _source(KnowledgeSourceType.JIRA_ISSUE.value))

    conn.fetch_content.assert_awaited_once()
    gc.assert_called_once()     # online → external fetch attempted
    assert result["status"] == "failed"
