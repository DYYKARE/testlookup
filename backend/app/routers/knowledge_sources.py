"""Knowledge source registry, connector test, and governance endpoints (RAG-1 / RAG-2 / RAG-3)."""
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import (
    get_current_active_user,
    require_knowledge_source_access,
    require_role,
)
from app.db.postgres import get_db
from app.models.postgres import KnowledgeSourceType, User, UserRole
from app.models.schemas import (
    ConnectorConfigTestRequest,
    ConnectorTestResult,
    KnowledgeConfluenceSpaceScopeUpdate,
    KnowledgeDomainAllowlistUpdate,
    KnowledgeSourceCreate,
    KnowledgeSourceFreshnessResponse,
    KnowledgeSourceListResponse,
    KnowledgeSourceResponse,
    KnowledgeSourceSyncResponse,
    KnowledgeSourceUpdate,
    KnowledgeSyncEventResponse,
)
from app.services import knowledge_source_service as svc
from app.services.activity.service import ActorRef, record as record_activity

router = APIRouter(prefix="/api/v1/knowledge-sources", tags=["Knowledge Sources"])

_OFFLINE_CONNECTION_TEST_TYPES: frozenset[str] = frozenset({
    KnowledgeSourceType.JIRA_ISSUE.value,
    KnowledgeSourceType.JIRA_EPIC.value,
    KnowledgeSourceType.CONFLUENCE_PAGE.value,
})


# ── RAG-1: Source CRUD ────────────────────────────────────────────────────────


@router.get("", response_model=KnowledgeSourceListResponse)
async def list_knowledge_sources(
    project_id: uuid.UUID = Query(...),
    source_type: Optional[str] = None,
    sync_status: Optional[str] = None,
    classification: Optional[str] = None,
    include_archived: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await svc.list_sources(
        db, current_user, project_id,
        source_type=source_type,
        sync_status=sync_status,
        classification=classification,
        include_archived=include_archived,
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=KnowledgeSourceResponse,
    status_code=201,
    dependencies=[Depends(require_role(UserRole.QA_ENGINEER))],
)
async def create_knowledge_source(
    payload: KnowledgeSourceCreate,
    project_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    source = await svc.create_source(db, project_id, payload.model_dump(), current_user)
    await db.flush()
    # W21 ACT-01: outcome rows, committed with the source write itself.
    await record_activity(
        db, project_id=source.project_id, event_type="knowledge_source.added", actor=ActorRef.from_user(current_user),
        entity_id=source.id, entity_label=source.title, context={"source_type": source.source_type},
    )
    await db.commit()
    await db.refresh(source)
    return source


@router.get("/{source_id}", response_model=KnowledgeSourceResponse)
async def get_knowledge_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
    _: User = Depends(require_knowledge_source_access()),
):
    return await svc.get_source_or_404(db, source_id, current_user)


@router.patch(
    "/{source_id}",
    response_model=KnowledgeSourceResponse,
    dependencies=[
        Depends(require_role(UserRole.QA_ENGINEER)),
        Depends(require_knowledge_source_access()),
    ],
)
async def update_knowledge_source(
    source_id: uuid.UUID,
    payload: KnowledgeSourceUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    source = await svc.update_source(db, source_id, payload.model_dump(exclude_none=True), current_user)
    await db.commit()
    await db.refresh(source)
    return source


@router.delete(
    "/{source_id}",
    status_code=204,
    dependencies=[
        Depends(require_role(UserRole.QA_ENGINEER)),
        Depends(require_knowledge_source_access()),
    ],
)
async def delete_knowledge_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    source = await svc.get_source_or_404(db, source_id, current_user)
    await svc.delete_source(db, source_id, current_user)
    await record_activity(
        db, project_id=source.project_id, event_type="knowledge_source.removed", actor=ActorRef.from_user(current_user),
        entity_id=source.id, entity_label=source.title,
    )
    await db.commit()


# ── RAG-1: Sync trigger ──────────────────────────────────────────────────────


@router.post(
    "/{source_id}/sync",
    response_model=KnowledgeSourceSyncResponse,
    dependencies=[
        Depends(require_role(UserRole.QA_ENGINEER)),
        Depends(require_knowledge_source_access()),
    ],
)
async def trigger_sync(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    result = await svc.trigger_sync(db, source_id, current_user)
    await db.commit()
    return result


# ── RAG-4: Sync history ───────────────────────────────────────────────────────


@router.get("/{source_id}/sync-history", response_model=list[KnowledgeSyncEventResponse])
async def get_sync_history(
    source_id: uuid.UUID,
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
    _: User = Depends(require_knowledge_source_access()),
):
    # get_source_or_404 asks again for the source's own project.
    await svc.require_rag_enabled_async(db, any_scope=True)
    await svc.get_source_or_404(db, source_id, current_user)
    from app.services.knowledge_sync_service import get_sync_history as _get_history
    return await _get_history(db, source_id, limit=limit)


# ── RAG-6: Freshness ─────────────────────────────────────────────────────────


@router.get("/{source_id}/freshness", response_model=KnowledgeSourceFreshnessResponse)
async def get_freshness(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
    _: User = Depends(require_knowledge_source_access()),
):
    # get_source_or_404 asks again for the source's own project.
    await svc.require_rag_enabled_async(db, any_scope=True)
    source = await svc.get_source_or_404(db, source_id, current_user)
    from app.services.knowledge_sync_service import get_freshness as _get_freshness
    return await _get_freshness(db, source)


# ── RAG-2: Connector test ────────────────────────────────────────────────────


@router.post(
    "/connectors/test",
    response_model=ConnectorTestResult,
    summary="Test the deployment's connector for one knowledge source type",
    dependencies=[Depends(require_role(UserRole.QA_ENGINEER))],
)
async def test_connector(
    payload: ConnectorConfigTestRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_active_user),
):
    """Test the deployment's connector for one source type.

    Needs QA Engineer or higher and Knowledge RAG enabled for at least one
    project. While `AI_OFFLINE_MODE` is on, `jira_issue`, `jira_epic` and
    `confluence_page` answer `success=false` with `error="offline_mode"` before
    any credential is read or call is made, and a URL type answers that URL
    fetches are disabled in offline mode. `uploaded_document` probes the
    configured document storage and answers `storage_unavailable` or
    `storage_timeout` when the probe fails.
    """
    # Deployment-wide: a connector is the install's, not one project's, so
    # it may be tested while RAG is on for any project (allow-lists apply
    # to the project-scoped endpoints, not to this one).
    await svc.require_rag_enabled_async(db, any_scope=True)
    if settings.AI_OFFLINE_MODE and payload.source_type in _OFFLINE_CONNECTION_TEST_TYPES:
        return ConnectorTestResult(
            success=False,
            latency_ms=0,
            error="offline_mode",
            detail="AI_OFFLINE_MODE is enabled — outbound calls are disabled",
        )
    from app.services.connectors.registry import bind_to_deployment, get_connector
    try:
        connector = get_connector(payload.source_type)
    except ValueError as e:
        return ConnectorTestResult(success=False, error=str(e))
    connector = await bind_to_deployment(connector, db)
    result = await connector.test_connection()
    return ConnectorTestResult(**result)


# ── RAG-3: Domain allowlist ───────────────────────────────────────────────────


@router.get("/governance/domain-allowlist")
async def get_domain_allowlist(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_active_user),
):
    # Deployment-wide: one domain allow-list serves every project, so it is
    # readable while RAG is on for any project.
    await svc.require_rag_enabled_async(db, any_scope=True)
    domains = await svc.get_domain_allowlist(db)
    return {"domains": domains}


@router.put(
    "/governance/domain-allowlist",
    dependencies=[Depends(require_role(UserRole.ADMIN))],
)
async def update_domain_allowlist(
    payload: KnowledgeDomainAllowlistUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    from app.services.settings_audit_service import log_settings_change

    domains = await svc.set_domain_allowlist(db, payload.domains)
    # Who changed which hosts the server may fetch knowledge documents from, and when
    # (it was a log line only; the Confluence space scope below has always been audited).
    await log_settings_change(
        db, svc.ALLOWLIST_SETTINGS_KEY, "updated", current_user, changed_fields=["domains"],
    )
    await db.commit()
    return {"domains": domains}


# ── Confluence space scope (security review 2026-11-20, TL-01) ────────────────
#
# Which Confluence spaces a project's knowledge sources may read with the
# deployment's Confluence account. ADMIN only, reads included: the answer
# lists project ids and the spaces of other teams.


@router.get(
    "/governance/confluence-spaces",
    dependencies=[Depends(require_role(UserRole.ADMIN))],
)
async def get_confluence_space_scope(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_active_user),
):
    return await svc.get_confluence_space_scope(db)


# activity: none -- an instance setting an ADMIN changes for every project at once; it has no single project's feed. Recorded in settings_audit_log.
@router.put(
    "/governance/confluence-spaces",
    dependencies=[Depends(require_role(UserRole.ADMIN))],
)
async def update_confluence_space_scope(
    payload: KnowledgeConfluenceSpaceScopeUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    from app.services.settings_audit_service import log_settings_change

    scope = await svc.set_confluence_space_scope(
        db, payload.default, {str(pid): keys for pid, keys in payload.projects.items()},
    )
    # Who widened or narrowed what the Confluence account may copy, and when.
    await log_settings_change(
        db, svc.CONFLUENCE_SPACE_SCOPE_SETTINGS_KEY, "updated", current_user,
        changed_fields=["default", "projects"],
    )
    await db.commit()
    return scope
