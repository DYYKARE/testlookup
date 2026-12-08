"""Project CRUD endpoints."""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import and_, case, false, func, not_, null, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import (
    _api_key_bound_project,
    get_accessible_project_ids,
    get_current_active_user,
    require_project_access,
    require_role,
)
from app.db.mongo import get_mongo_db
from app.db.postgres import get_db
from app.services.activity.service import ActorRef, record as record_activity
from app.models.postgres import (
    InstanceRetentionPolicy,
    Project,
    ProjectRetentionPolicy,
    User,
    UserRole,
)
from app.models.schemas import (
    ProjectCreate,
    ProjectResetRequest,
    ProjectResetResponse,
    ProjectRestoreResponse,
    ProjectResponse,
    ProjectUpdate,
)
from app.services.project_reset_service import (
    ConfirmationMismatch,
    ProjectNotFound,
    ResetBlockedByHold,
    ResetBlockedByUpload,
    reset_project,
)
from app.services import retention_hold_service
from app.services.project_provisioning import provision_new_project
from app.services.retention_service import effective_enabled_expr

router = APIRouter(prefix="/api/v1/projects", tags=["Projects"])


def _retention_status(enabled: bool | None) -> str:
    """Map the LEFT-JOINed effective policy flag onto the three-state posture.

    ``None`` is not "disabled": ``list_projects`` selects NULL only when the
    project has NO policy row AND no enabling instance default (W22b) — i.e.
    retention was never configured for this project at all. That is the
    population S1's nudge targets, and folding it into "disabled" would make it
    invisible. Otherwise the value is the EFFECTIVE ``enabled`` (the project's
    own, else the instance default's).
    """
    if enabled is None:
        return "unconfigured"
    return "enabled" if enabled else "disabled"


@router.get("", response_model=list[ProjectResponse])
async def list_projects(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
    include_archived: bool = Query(
        False,
        description="W17 ADM-04: also list archived projects, with when / by whom (ADMIN only; 403 otherwise).",
    ),
):
    # S1: the retention posture rides along on a LEFT JOIN rather than a
    # per-project lookup. W22b: the column is the EFFECTIVE enabled (the
    # project's own, else the instance default — one more LEFT JOIN on the
    # single instance row), and it reads NULL in exactly one case — no policy
    # row AND no enabling instance default — the state the activation nudge
    # exists to catch.
    # W17 ADM-04: the archiver's name rides on the same query (a second LEFT
    # JOIN), so the list stays ONE execute whatever the number of projects.
    archiver = aliased(User)
    retention_enabled = case(
        (
            and_(
                ProjectRetentionPolicy.id.is_(None),
                not_(func.coalesce(InstanceRetentionPolicy.enabled, false())),
            ),
            null(),
        ),
        else_=effective_enabled_expr(ProjectRetentionPolicy, InstanceRetentionPolicy),
    )
    stmt = (
        select(Project, retention_enabled, archiver.full_name, archiver.username)
        .outerjoin(
            ProjectRetentionPolicy,
            ProjectRetentionPolicy.project_id == Project.id,
        )
        .outerjoin(InstanceRetentionPolicy, InstanceRetentionPolicy.id == 1)
        .outerjoin(archiver, archiver.id == Project.archived_by_user_id)
        .order_by(Project.name)
    )
    if include_archived:
        if _role_value(current_user) != UserRole.ADMIN.value or _api_key_bound_project(current_user) is not None:
            raise HTTPException(status_code=403, detail="Only an administrator can list archived projects.")
    else:
        stmt = stmt.where(Project.is_active.is_(True))
    # Tenant isolation: non-admin users only see projects they belong to
    accessible = await get_accessible_project_ids(db, current_user)
    if accessible is not None:
        stmt = stmt.where(Project.id.in_(accessible))
    result = await db.execute(stmt)
    return [
        ProjectResponse.model_validate(project).model_copy(
            update={
                "retention_status": _retention_status(enabled),
                "archived_by_name": (archiver_full or archiver_user) if project.is_active is False else None,
            }
        )
        for project, enabled, archiver_full, archiver_user in result.all()
    ]


def _role_value(user: User) -> str:
    role = getattr(user, "role", None)
    return str(getattr(role, "value", role) or "")


#: What a caller who is not an instance administrator is told when a request
#: would set or change ``projects.jira_project_key``.
JIRA_KEY_NEEDS_ADMIN_DETAIL = (
    "Only an instance administrator can set or change a project's Jira key: it decides which "
    "Jira project this project can reach through the shared Jira account. Leave the Jira key "
    "as it is, or ask an administrator to change it."
)


def refuse_jira_key_change(current_user: User, current: str | None, requested: str | None) -> None:
    """403 when ``requested`` differs from ``current`` and the caller is not an instance ADMIN.

    ``projects.jira_project_key`` binds every Jira key the project's members
    may use (``defect_jira_service.JiraKeyScope``), so a QA_LEAD who could set
    it could point the project at any Jira project. The other fields of the
    same request keep the route's own floor. Re-sending the stored value is
    not a change. An API key bound to one project is refused whatever its
    owner's role: it is a pipeline's credential, not an administrator.
    """
    if (requested or "").strip() == (current or "").strip():
        return
    if _role_value(current_user) == UserRole.ADMIN.value and _api_key_bound_project(current_user) is None:
        return
    raise HTTPException(status_code=403, detail=JIRA_KEY_NEEDS_ADMIN_DETAIL)


#: The other two project fields that aim a deployment-wide credential. ``splunk_index`` is the index the shared
#: Splunk token searches for this project; ``ocp_namespace`` is the namespace the shared cluster token reads pods
#: and events from. Whoever sets them chooses whose logs the project's members and AI tools can pull.
SHARED_CREDENTIAL_TARGET_FIELDS: dict[str, str] = {
    "splunk_index": (
        "Only an instance administrator can set or change a project's Splunk index: it decides which "
        "index this project can search through the shared Splunk account. Leave it as it is, or ask "
        "an administrator to change it."
    ),
    "ocp_namespace": (
        "Only an instance administrator can set or change a project's OpenShift namespace: it decides "
        "which namespace this project can read through the shared cluster account. Leave it as it is, "
        "or ask an administrator to change it."
    ),
}


def refuse_shared_credential_target_change(
    current_user: User, field: str, current: str | None, requested: str | None
) -> None:
    """403 when ``requested`` differs from ``current`` and the caller is not an instance ADMIN.

    Same rule as :func:`refuse_jira_key_change`, for the same reason: the field does not describe the project,
    it points a credential the whole deployment shares. A QA_LEAD who could set it could read another team's
    logs or pod events. Re-sending the stored value is not a change; a project-bound API key is refused.
    """
    if (requested or "").strip() == (current or "").strip():
        return
    if _role_value(current_user) == UserRole.ADMIN.value and _api_key_bound_project(current_user) is None:
        return
    raise HTTPException(status_code=403, detail=SHARED_CREDENTIAL_TARGET_FIELDS[field])


@router.post(
    "",
    response_model=ProjectResponse,
    status_code=201,
    dependencies=[Depends(require_role(UserRole.QA_LEAD))],
)
async def create_project(
    payload: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    refuse_jira_key_change(current_user, None, payload.jira_project_key)
    for field in SHARED_CREDENTIAL_TARGET_FIELDS:
        refuse_shared_credential_target_change(current_user, field, None, getattr(payload, field, None))
    existing = await db.execute(select(Project).where(Project.slug == payload.slug))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"Project with slug '{payload.slug}' already exists")
    # Identity assigned at construction so the row is addressable before a
    # flush — the activity event is staged in this same transaction.
    project = Project(id=uuid.uuid4(), **payload.model_dump())
    db.add(project)
    await db.flush()

    # What every new project needs (W24: the project import builds its copy
    # through the same helper), staged on this session BEFORE the commit below,
    # in this order: the creator's ProjectMember, the default QA lead (the
    # supplied one validated, else the synthetic one provisioned), then
    # enroll_service_accounts_in_project(db, project.id), the active release
    # (migration 0150) and the project.created activity event.
    enrolled_service_accounts = await provision_new_project(db, project=project, creator=current_user)

    await db.commit()
    await db.refresh(project)

    # Invalidate the creator's cached membership set so the new project
    # shows up in their accessible-project queries immediately instead of
    # after the 5-minute Redis TTL. Service accounts need the same treatment
    # for the same reason — a stale "no projects" cache is indistinguishable
    # from never having been enrolled.
    from app.core.deps import invalidate_membership_cache
    await invalidate_membership_cache(current_user.id)
    for account_id in enrolled_service_accounts:
        await invalidate_membership_cache(account_id)

    return project


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_project_access()),
):
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.put(
    "/{project_id}",
    response_model=ProjectResponse,
    dependencies=[
        Depends(require_role(UserRole.QA_LEAD, allow_project_key=True)),
        Depends(require_project_access()),
    ],
)
async def update_project(
    project_id: uuid.UUID,
    payload: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Update a project's attributes. Only non-None fields are applied. Requires QA_LEAD or higher."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    updates = payload.model_dump(exclude_none=True)
    if "jira_project_key" in updates:
        refuse_jira_key_change(current_user, project.jira_project_key, updates["jira_project_key"])
    for field in SHARED_CREDENTIAL_TARGET_FIELDS:
        if field in updates:
            refuse_shared_credential_target_change(current_user, field, getattr(project, field, None), updates[field])

    # 0079: validate default_qa_lead_user_id, if changing, before persisting.
    # ``exclude_none=True`` means the key is only present when the caller
    # explicitly sent a UUID — passing ``null`` to clear is not possible via
    # this update path (current schema convention; revisit if clearing is
    # needed).
    if "default_qa_lead_user_id" in updates:
        from app.services.suite_review_service import assert_user_is_qa_lead_on_project
        await assert_user_is_qa_lead_on_project(
            db, updates["default_qa_lead_user_id"], project.id,
        )

    before = {field: getattr(project, field, None) for field in updates}
    # What actually DIFFERS, not merely what was sent. `if updates:` was true
    # for a PUT that re-sent the current value, so a no-op recorded a
    # "settings changed" row whose own diff said changed_fields: [] while the
    # summary named the field.
    changed = {f: v for f, v in updates.items() if before.get(f) != v}

    for field, value in updates.items():
        setattr(project, field, value)

    # Epic ACT. Staged on THIS session, before the commit, so the ledger row
    # and the change it describes land together or not at all — a
    # "settings changed" row for an update that rolled back would be a lie.
    if changed:
        await record_activity(
            db,
            project_id=project.id,
            event_type="project.updated",
            actor=ActorRef.from_user(current_user),
            entity_id=project.id,
            entity_label=project.name,
            before={f: before[f] for f in changed},
            after=changed,
            context={"changed": ", ".join(sorted(changed))},
        )

    await db.commit()
    # W10 INT-03: the AI log / pod lookups of this project read its Splunk
    # index and OpenShift namespace through a 30 s cache; this process sees
    # the change at once (other processes within 30 s).
    if "splunk_index" in changed or "ocp_namespace" in changed:
        from app.services.integration_config_service import invalidate_runtime_integrations

        invalidate_runtime_integrations(project_id)
    await db.refresh(project)
    return project


@router.delete(
    "/{project_id}",
    status_code=204,
    dependencies=[
        Depends(require_role(UserRole.QA_LEAD, allow_project_key=True)),
        Depends(require_project_access()),
    ],
)
async def delete_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Soft-delete a project and revoke everything that grants access to it.

    The soft delete used to be the whole handler, which meant "deleted"
    revoked nothing: the auto-provisioned QA-lead account stayed live, and
    API keys and anonymous report share links stayed usable. See
    ``project_access_revocation_service`` for the revocation contract.
    """
    from app.services.project_access_revocation_service import (
        revoke_project_credentials,
    )

    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    was_active = project.is_active is not False
    project.is_active = False
    if was_active:
        # W17 ADM-04: when and by whom, for the Archived list; an already
        # archived project keeps its first stamp.
        project.archived_at = datetime.now(timezone.utc)
        project.archived_by_user_id = getattr(current_user, "id", None)
        await record_activity(
            db,
            project_id=project.id,
            event_type="project.archived",
            actor=ActorRef.from_user(current_user),
            entity_id=project.id,
            entity_label=project.name,
        )
    await revoke_project_credentials(db, project)
    await db.commit()
    # VIZ-212: all-projects analytics filter on is_active, so they must drop
    # this project's rows now rather than at TTL. The project bump also bumps
    # the all-projects epoch.
    from app.services.cache_service import bump_analytics_epoch

    await bump_analytics_epoch(project_id)


@router.post(
    "/{project_id}/restore",
    response_model=ProjectRestoreResponse,
    dependencies=[Depends(require_project_access())],
)
async def restore_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    """Bring an archived project back (W17 ADM-04). ADMIN only.

    Archive revoked the project's API keys, report share links and default
    QA-lead account on purpose; restoring does NOT bring them back (new keys
    and links can be created; the QA lead is re-enabled by resetting its
    password from Members). Members keep their memberships; runs and history
    are untouched. 409 when the project is not archived.
    """
    from app.models.postgres import ApiKey
    from app.services.cache_service import bump_analytics_epoch

    project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.is_active is not False:
        raise HTTPException(status_code=409, detail="This project is not archived.")
    project.is_active = True
    project.archived_at = None
    project.archived_by_user_id = None
    revoked_keys = (await db.execute(
        select(func.count()).select_from(ApiKey).where(ApiKey.project_id == project.id, ApiKey.is_active.is_(False))
    )).scalar_one()
    await record_activity(
        db,
        project_id=project.id,
        event_type="project.restored",
        actor=ActorRef.from_user(current_user),
        entity_id=project.id,
        entity_label=project.name,
    )
    await db.commit()
    await bump_analytics_epoch(project_id)
    return ProjectRestoreResponse(project_id=project.id, api_keys_still_revoked=int(revoked_keys or 0))


@router.post(
    "/{project_id}/reset",
    response_model=ProjectResetResponse,
    dependencies=[
        # N20: a project-bound key may reset its own project (CI);
        # require_project_access() below refuses it every other project.
        Depends(require_role(UserRole.ADMIN, allow_project_key=True)),
        # Project-scope guard alongside the ADMIN role gate. An unbound ADMIN
        # bypasses its membership check, so for them it changes nothing; for a
        # project-bound key it is the check that keeps the key inside its own
        # project. It also ties the route to its ``{project_id}`` scope so the
        # architectural authorization ratchet
        # (test_architectural_authorization.py) recognises it as guarded.
        Depends(require_project_access()),
    ],
)
async def reset_project_data(
    project_id: uuid.UUID,
    payload: ProjectResetRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Wipe project-scoped data. ADMIN-only.

    ``mode="runs"`` deletes every TestRun in the project (cascades to
    test_cases, ai_analyses, failure_clusters, agent_pipeline_runs,
    release_decisions, etc.) but keeps the test_suites and canonical
    catalog so the project's authored structure survives.

    ``mode="full"`` runs the ``runs`` deletes and then also wipes
    test_suites, canonical_test_cases, releases, release_gate_policies,
    perf_baselines, flaky_quarantine_requests, managed_test_cases,
    test_plans, test_strategies, and knowledge_sources. The Project
    row, its members, API keys, and AI/SSO config survive.

    Both modes first delete the runs' stored MongoDB documents; the
    per-collection counts are returned as ``documents``.

    Two-step confirmation: ``payload.confirmation_name`` must equal
    the project's ``name`` exactly (case-sensitive). A mismatch
    returns 422 and nothing is deleted.
    """
    # W21 ACT-01: ``project.reset`` is an attempt event -- written on its own
    # session so the row survives a reset that fails part-way. Written HERE,
    # before the service takes its FOR UPDATE lock on the project row: an
    # insert on another session needs a key-share lock on that row and would
    # wait on this request forever. Only a confirmed request records (the
    # service repeats the same check under the lock).
    target = await db.get(Project, project_id)
    if (
        target is not None
        and target.is_active
        and payload.confirmation_name == target.name
        and payload.mode in ("runs", "full")
    ):
        # W22a ACT-05: a held project refuses BEFORE the attempt row, so a
        # refused reset never leaves "Project data reset was issued" in the
        # ledger. The service checks again under its row lock.
        held = await retention_hold_service.any_live_hold(
            db, project_id=project_id, now=datetime.now(timezone.utc)
        )
        if held:
            raise HTTPException(
                status_code=409, detail={"blockers": [h.sentence() for h in held]}
            )
        await record_activity(
            None,
            project_id=project_id,
            event_type="project.reset",
            actor=ActorRef.from_user(current_user),
            entity_id=project_id,
            entity_label=target.name,
            context={"mode": payload.mode},
        )
    try:
        result = await reset_project(
            db,
            project_id=project_id,
            mode=payload.mode,
            confirmation_name=payload.confirmation_name,
            actor_id=current_user.id,
            actor_name=current_user.full_name or current_user.email,
            # W32 F-7: the runs' Mongo documents go first (synchronous getter).
            mongo=get_mongo_db(),
        )
    except ProjectNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfirmationMismatch as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ResetBlockedByHold as exc:
        raise HTTPException(status_code=409, detail={"blockers": exc.reasons}) from exc
    except ResetBlockedByUpload as exc:
        raise HTTPException(status_code=409, detail={"blockers": [str(exc)]}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result


@router.post(
    "/{project_id}/default-qa-lead/reset-password",
    dependencies=[
        # The response carries the plaintext password of a shared QA_LEAD
        # login: whoever holds it acts as "<Project> QA Lead", not as
        # themselves. Handing one out is an admin's call (owner decision
        # D-82, 2026-11-28); before that a QA lead could mint it, and with
        # project access alone a VIEWER could (E2E 2026-10-10). The
        # Projects -> Members card offers the button to admins only. No
        # project-bound key: a CI credential has no business minting a
        # person's login.
        Depends(require_role(UserRole.ADMIN)),
        Depends(require_project_access()),
    ],
)
async def reset_default_qa_lead_password_endpoint(
    project_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Reset the project's auto-provisioned QA-lead account password.

    Administrators only (D-82). The account is a shared, per-project
    triage inbox, not a personal user: its password is a QA_LEAD login
    whose actions are recorded under the shared account rather than a
    person, so giving one out is an admin decision.

    Idempotently provisions the QA-lead user first if it doesn't exist
    yet (covers projects created before this feature shipped). Returns
    the new password so the operator can hand it off; the response is
    not persisted anywhere else.
    """
    from app.services import default_qa_lead_service
    from app.services.access_audit_service import log_access_change

    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        # Looked up on the module at call time so a test can replace it.
        user, password = await default_qa_lead_service.reset_default_qa_lead_password(
            db, project,
            may_reactivate=(
                _role_value(current_user) == UserRole.ADMIN.value
                and _api_key_bound_project(current_user) is None
            ),
        )
    except default_qa_lead_service.DefaultQaLeadProjectArchived as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "This project is archived, so its shared QA-lead account stays "
                "turned off. Restore the project first, then reset the password."
            ),
        ) from exc
    except default_qa_lead_service.DefaultQaLeadTurnedOff as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "This project's shared QA-lead account is turned off. Only an "
                "admin can turn it back on, by resetting its password here."
            ),
        ) from exc
    except default_qa_lead_service.DefaultQaLeadIsPersonalAccount as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "This project's default QA lead is a personal account, not the "
                "shared QA-lead account, so its password cannot be reset here. "
                "The person changes it from their own profile or with the "
                "forgot-password link."
            ),
        ) from exc
    # Who rotated the shared login, and for which project. Never the value.
    await log_access_change(
        db, "default_qa_lead_password_reset", current_user,
        target_user_id=user.id, project_id=project.id,
    )
    await db.commit()
    # D-82: the body carries a one-time password; no cache may keep it.
    response.headers["Cache-Control"] = "no-store"
    return {
        "user_id": str(user.id),
        "email": user.email,
        "username": user.username,
        "password": password,
        "project_id": str(project.id),
        "actor_id": str(current_user.id),
        # S-D-3: the reset re-enables the shared account (archive turned it off).
        "is_active": bool(getattr(user, "is_active", True)),
    }
