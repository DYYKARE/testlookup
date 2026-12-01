"""Regression coverage for offline knowledge-connector connection tests."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from app.core.deps import get_current_active_user
from app.db import storage
from app.db.postgres import get_db
from app.models.postgres import UserRole
from app.models.schemas import ConnectorConfigTestRequest
from app.routers import knowledge_sources as knowledge_routes
from app.services import feature_flags
from app.services.connectors import confluence_connector, jira_connector, url_connector
from app.services.connectors.document_connector import DocumentConnector


OFFLINE_RESULT = {
    "success": False,
    "latency_ms": 0,
    "error": "offline_mode",
    "detail": "AI_OFFLINE_MODE is enabled — outbound calls are disabled",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", ["jira_issue", "jira_epic", "confluence_page"])
async def test_route_offline_refuses_before_connector_binding(source_type):
    db = AsyncMock()
    get_connector = MagicMock(side_effect=AssertionError("must not resolve connector"))
    bind_connector = AsyncMock(side_effect=AssertionError("must not resolve deployment secrets"))

    with patch.object(knowledge_routes.settings, "AI_OFFLINE_MODE", True), \
         patch.object(knowledge_routes.svc, "require_rag_enabled_async", AsyncMock()), \
         patch("app.services.connectors.registry.get_connector", get_connector), \
         patch("app.services.connectors.registry.bind_to_deployment", bind_connector):
        result = await knowledge_routes.test_connector(
            ConnectorConfigTestRequest(source_type=source_type), db=db, _=MagicMock(),
        )

    assert result.model_dump() == OFFLINE_RESULT
    get_connector.assert_not_called()
    bind_connector.assert_not_awaited()


def _connector_client():
    def override_db():
        return AsyncMock()

    app = FastAPI()
    app.include_router(knowledge_routes.router)
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(role=UserRole.QA_ENGINEER)
    app.dependency_overrides[get_db] = override_db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_sealed_route_probes_only_platform_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(knowledge_routes.settings, "AI_OFFLINE_MODE", True)
    monkeypatch.setattr(knowledge_routes.settings, "LOCAL_STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(feature_flags, "is_enabled", AsyncMock(return_value=True))

    local = storage.LocalStorageProvider()
    probe = AsyncMock(wraps=local.probe_bucket)
    monkeypatch.setattr(local, "probe_bucket", probe)
    monkeypatch.setattr(storage, "get_storage_provider", lambda: local)
    http = MagicMock(side_effect=AssertionError("must not create HTTP client"))
    monkeypatch.setattr(url_connector, "get_public_http_client", http)

    async with _connector_client() as client:
        endpoint = "/api/v1/knowledge-sources/connectors/test"
        uploaded = await client.post(endpoint, json={"source_type": "uploaded_document"})
        assert uploaded.status_code == 200
        assert uploaded.json()["success"] is True
        assert uploaded.json()["error"] is None
        assert uploaded.json()["detail"] == "Knowledge document storage is accessible"
        for source_type in ("internal_url", "external_url"):
            url = await client.post(endpoint, json={"source_type": source_type})
            assert url.status_code == 200
            assert url.json() == {
                "success": True, "latency_ms": 0, "error": None,
                "detail": "URL fetches are disabled in offline mode",
            }
        for source_type in ("jira_issue", "jira_epic", "confluence_page"):
            external = await client.post(endpoint, json={"source_type": source_type})
            assert external.status_code == 200
            assert external.json() == OFFLINE_RESULT

    probe.assert_awaited_once_with(bucket=knowledge_routes.settings.KNOWLEDGE_DOCS_BUCKET)
    http.assert_not_called()


@pytest.mark.asyncio
async def test_platform_storage_probe_failure_is_safe_in_http_response_and_logs(monkeypatch):
    marker = "fixture-storage-diagnostic-marker"
    monkeypatch.setattr(knowledge_routes.settings, "AI_OFFLINE_MODE", True)
    monkeypatch.setattr(feature_flags, "is_enabled", AsyncMock(return_value=True))
    failed_store = SimpleNamespace(probe_bucket=AsyncMock(side_effect=OSError(marker)))
    monkeypatch.setattr(storage, "get_storage_provider", lambda: failed_store)

    with capture_logs() as logs:
        async with _connector_client() as client:
            response = await client.post(
                "/api/v1/knowledge-sources/connectors/test", json={"source_type": "uploaded_document"},
            )

    assert response.status_code == 200
    assert response.json()["success"] is False
    assert response.json()["error"] == "storage_unavailable"
    assert response.json()["detail"] == "Cannot access knowledge document storage"
    assert marker not in response.text
    assert marker not in repr(logs)
    assert any(
        entry["event"] == "knowledge_document_storage_probe_failed" and entry["error_type"] == "OSError"
        for entry in logs
    )


@pytest.mark.asyncio
async def test_platform_storage_probe_stops_at_timeout(monkeypatch):
    wait_for_storage = asyncio.Event()
    async def stalled_probe(*, bucket):
        await wait_for_storage.wait()

    stalled_store = SimpleNamespace(probe_bucket=stalled_probe)
    monkeypatch.setattr(storage, "get_storage_provider", lambda: stalled_store)
    monkeypatch.setattr(knowledge_routes.settings, "KNOWLEDGE_SYNC_TIMEOUT_SECONDS", 0)
    with capture_logs() as logs:
        result = await asyncio.wait_for(DocumentConnector().test_connection(), timeout=1)

    assert result["success"] is False
    assert result["error"] == "storage_timeout"
    assert result["detail"] == "Knowledge document storage probe timed out"
    assert logs[0]["error_type"] == "TimeoutError"


class _OfflineSettings:
    AI_OFFLINE_MODE = True

    def __getattr__(self, name):
        raise AttributeError(f"must not read credential setting {name}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connector_module", "connector_factory"),
    [
        (jira_connector, jira_connector.JiraKnowledgeConnector),
        (confluence_connector, confluence_connector.ConfluenceKnowledgeConnector),
    ],
)
async def test_connector_offline_refuses_before_credentials_or_http(
    connector_module, connector_factory,
):
    http_client = MagicMock(side_effect=AssertionError("must not create HTTP client"))

    with patch.object(connector_module, "settings", _OfflineSettings()), \
         patch.object(connector_module, "get_integration_http_client", http_client):
        result = await connector_factory().test_connection()

    assert result == OFFLINE_RESULT
    http_client.assert_not_called()


@pytest.mark.asyncio
async def test_route_online_still_binds_and_tests_connector():
    db = AsyncMock()
    connector = MagicMock()
    bound_connector = MagicMock()
    bound_connector.test_connection = AsyncMock(return_value={
        "success": True,
        "latency_ms": 12,
        "error": None,
        "detail": "Authenticated",
    })
    get_connector = MagicMock(return_value=connector)
    bind_connector = AsyncMock(return_value=bound_connector)

    with patch.object(knowledge_routes.settings, "AI_OFFLINE_MODE", False), \
         patch.object(knowledge_routes.svc, "require_rag_enabled_async", AsyncMock()), \
         patch("app.services.connectors.registry.get_connector", get_connector), \
         patch("app.services.connectors.registry.bind_to_deployment", bind_connector):
        result = await knowledge_routes.test_connector(
            ConnectorConfigTestRequest(source_type="jira_issue"), db=db, _=MagicMock(),
        )

    assert result.success is True
    get_connector.assert_called_once_with("jira_issue")
    bind_connector.assert_awaited_once_with(connector, db)
    bound_connector.test_connection.assert_awaited_once_with()
