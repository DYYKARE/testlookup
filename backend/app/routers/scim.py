"""SCIM 2.0 provisioning router — user lifecycle management for IdP integration."""
import json
import logging
import re
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import invalidate_membership_cache, require_role
from app.core.scim_errors import SCIMJSONResponse
from app.db.postgres import get_db
from app.models.postgres import IdentityEventType, SCIMToken, User, UserRole
from app.models.schemas import (
    SCIM_DISPLAY_NAME_MAX_LENGTH,
    SCIM_EMAILS_MAX_ITEMS,
    SCIM_EXTERNAL_ID_MAX_LENGTH,
    SCIM_GROUP_DISPLAY_MAX_LENGTH,
    SCIM_GROUP_VALUE_MAX_LENGTH,
    SCIM_GROUPS_MAX_ITEMS,
    SCIM_USER_SCHEMA,
    SCIM_USERNAME_MAX_LENGTH,
    SCIMEmail,
    SCIMListResponse,
    SCIMPatchRequestPayload,
    SCIMTokenCreate,
    SCIMTokenCreatedResponse,
    SCIMTokenResponse,
    SCIMUserRequest,
    SCIMUserResource,
)
from app.services.scim_service import (
    SCIMInvalidFilterError,
    SCIMUserNotFoundError,
    _scope_user_query,
    create_scim_token,
    normalize_scim_pagination,
    scim_create_user,
    scim_delete_user,
    scim_get_user,
    scim_identity_map,
    scim_list_users,
    scim_update_user,
    scim_visible_user_ids,
    user_to_scim_resource,
    validate_scim_token,
)
from app.services.scim_discovery import (
    GROUP_SCHEMA,
    group_resource_type,
    group_schema,
    USER_SCHEMA as DISCOVERY_USER_SCHEMA,
    discovery_list,
    service_provider_configuration,
    user_resource_type,
    user_schema,
)
from app.services.scim_projection import (
    SCIMProjection,
    SCIMProjectionError,
    parse_scim_projection,
    project_scim_resource,
)
from app.services import user_lockout
from app.services.sso_service import log_identity_event

logger = logging.getLogger(__name__)

_SCIM_PATCH_PATHS = {
    "username": "userName",
    "externalid": "externalId",
    "active": "active",
    "displayname": "displayName",
    "name": "name",
    "name.formatted": "name.formatted",
    "emails": "emails",
    "groups": "groups",
}

router = APIRouter(
    prefix="/api/v1/scim/v2",
    tags=["SCIM 2.0"],
    default_response_class=SCIMJSONResponse,
)

# SCIM token management router (protected — admin only)
token_router = APIRouter(prefix="/api/v1/scim-tokens", tags=["SCIM Tokens"])


async def _raise_scim_integrity_conflict(db: AsyncSession, exc: IntegrityError) -> None:
    """Recover a failed transaction and expose no database implementation detail."""
    await db.rollback()
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="SCIM resource conflicts with existing directory data",
    ) from exc


def _scim_group_refs(value: object) -> list[dict[str, str]] | None:
    """Preserve SCIM group identity and display data in a canonical form."""
    if not isinstance(value, list) or len(value) > SCIM_GROUPS_MAX_ITEMS:
        return None
    refs_by_value: dict[str, dict[str, str]] = {}
    for item in value:
        if isinstance(item, dict):
            group_value = item.get("value")
            display = item.get("display")
        elif hasattr(item, "value"):
            group_value = item.value
            display = getattr(item, "display", None)
        else:
            group_value = item if isinstance(item, str) else None
            display = None
        if (not isinstance(group_value, str) or not group_value) and isinstance(display, str):
            group_value = display
        if not isinstance(group_value, str) or not group_value:
            return None
        if len(group_value) > SCIM_GROUP_VALUE_MAX_LENGTH:
            return None
        if isinstance(display, str) and len(display) > SCIM_GROUP_DISPLAY_MAX_LENGTH:
            return None
        ref = {"value": group_value}
        if isinstance(display, str) and display:
            ref["display"] = display
        existing = refs_by_value.get(group_value)
        if existing is not None:
            existing_display = existing.get("display")
            new_display = ref.get("display")
            if existing_display and new_display and existing_display != new_display:
                return None
            if not existing_display and new_display:
                existing["display"] = new_display
            continue
        refs_by_value[group_value] = ref
    return list(refs_by_value.values())


def _scim_patch_email(value: object) -> str | None:
    """Return the primary/first email from a valid SCIM email array."""
    if not isinstance(value, list) or not value or len(value) > SCIM_EMAILS_MAX_ITEMS:
        return None
    try:
        candidates = [SCIMEmail.model_validate(item) for item in value]
    except ValidationError:
        return None
    primary = [item for item in candidates if item.primary]
    if len(primary) > 1:
        return None
    selected = str((primary[0] if primary else candidates[0]).value).strip().casefold()
    return selected or None


def _scim_patch_string(
    value: object,
    attribute: str,
    max_length: int,
    *,
    allow_empty: bool = False,
) -> str:
    """Validate a PATCH scalar against its persistence boundary."""
    if not isinstance(value, str) or (not allow_empty and not value):
        qualifier = "a string" if allow_empty else "a non-empty string"
        raise HTTPException(status_code=400, detail=f"{attribute} must be {qualifier}")
    if len(value) > max_length:
        raise HTTPException(
            status_code=400,
            detail=f"{attribute} must be at most {max_length} characters",
        )
    return value


def _scim_group_names(refs: list[dict[str, str]]) -> list[str]:
    """Return display-first names used by configured role mappings."""
    return [ref.get("display") or ref["value"] for ref in refs]


def _scim_display_name(payload: SCIMUserRequest) -> str | None:
    """Resolve the persisted display name without discarding name.formatted."""
    if payload.displayName:
        return payload.displayName
    if payload.name:
        if payload.name.formatted:
            return payload.name.formatted
        parts = [payload.name.givenName, payload.name.familyName]
        return " ".join(part for part in parts if part) or None
    return None


def _scim_patch_name(value: object) -> str:
    """Resolve a PATCH name object into the application's formatted name."""
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="name must be an object")
    supported = {"formatted", "givenName", "familyName"}
    unknown = set(value) - supported
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported name attribute: {sorted(unknown)[0]}",
        )
    normalized = {
        key: _scim_patch_string(
            item,
            f"name.{key}",
            SCIM_DISPLAY_NAME_MAX_LENGTH,
            allow_empty=True,
        )
        for key, item in value.items()
    }
    if normalized.get("formatted"):
        return normalized["formatted"]
    derived = " ".join(
        part
        for part in (normalized.get("givenName"), normalized.get("familyName"))
        if part
    )
    if len(derived) > SCIM_DISPLAY_NAME_MAX_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=(
                f"derived name.formatted must be at most "
                f"{SCIM_DISPLAY_NAME_MAX_LENGTH} characters"
            ),
        )
    return derived


def _scim_group_filter_name(path: str | None) -> str | None:
    """Extract a group name from ``groups[value eq \"name\"]``."""
    if not path:
        return None
    match = re.fullmatch(
        r'groups\[value\s+eq\s+("(?:\\.|[^"\\])*")\]',
        path,
        flags=re.IGNORECASE,
    )
    if match is None:
        return None
    try:
        value = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, str) and value else None


def _canonical_scim_patch_path(path: str | None) -> str | None:
    """Canonicalize SCIM attribute names without modifying filter values."""
    if path is None:
        return None
    unqualified = path
    core_prefix = f"{SCIM_USER_SCHEMA}:"
    if path.casefold().startswith(core_prefix.casefold()):
        unqualified = path[len(core_prefix):]
    return _SCIM_PATCH_PATHS.get(unqualified.casefold(), unqualified)


def _canonical_scim_patch_object(value: dict) -> dict:
    """Canonicalize bulk keys and reject aliases that target one attribute twice."""
    canonical: dict = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("PATCH attribute names must be strings")
        canonical_key = _canonical_scim_patch_path(key)
        if canonical_key not in _SCIM_PATCH_PATHS.values():
            raise ValueError(f"Unsupported PATCH attribute: {key}")
        if canonical_key in canonical:
            raise ValueError(f"Duplicate PATCH attribute: {canonical_key}")
        canonical[canonical_key] = item
    return canonical


# ── SCIM Bearer Token Authentication ────────────────────────────────────────


async def verify_scim_bearer(
    request: Request,
    authorization: str = Header(..., alias="Authorization"),
    db: AsyncSession = Depends(get_db),
) -> SCIMToken:
    """Validate the SCIM bearer token from the Authorization header."""
    if not settings.SCIM_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="SCIM provisioning is not enabled",
        )

    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization scheme — expected Bearer token",
        )

    bearer_token = authorization[7:]
    token = await validate_scim_token(db, bearer_token)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired SCIM token",
        )

    return token


# ── SCIM User Endpoints ─────────────────────────────────────────────────────


def _scim_base_url(request: Request) -> str:
    return f"{str(request.base_url).rstrip('/')}{router.prefix}"


def _scim_projection_or_400(
    attributes: str | None,
    excluded_attributes: str | None,
) -> SCIMProjection:
    try:
        return parse_scim_projection(attributes, excluded_attributes)
    except SCIMProjectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"detail": str(exc), "scimType": "invalidValue"},
        ) from exc


def _scim_projected_user(document: dict, projection: SCIMProjection):
    if projection.active:
        return project_scim_resource(document, projection)
    return SCIMUserResource(**document)


@router.get("/ServiceProviderConfig")
async def scim_service_provider_config(
    request: Request,
    _scim_token: SCIMToken = Depends(verify_scim_bearer),
):
    """SCIM 2.0: Discover implemented protocol capabilities."""
    return service_provider_configuration(_scim_base_url(request))


@router.get("/ResourceTypes")
async def scim_resource_types(
    request: Request,
    _scim_token: SCIMToken = Depends(verify_scim_bearer),
):
    """SCIM 2.0: List provisionable resource types."""
    return discovery_list([user_resource_type(_scim_base_url(request)), group_resource_type(_scim_base_url(request))])


@router.get("/ResourceTypes/{resource_type}")
async def scim_resource_type(
    resource_type: str,
    request: Request,
    _scim_token: SCIMToken = Depends(verify_scim_bearer),
):
    """SCIM 2.0: Retrieve one provisionable resource type."""
    if resource_type.casefold() == "group":
        return group_resource_type(_scim_base_url(request))
    if resource_type.casefold() != "user":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource type not found")
    return user_resource_type(_scim_base_url(request))


@router.get("/Schemas")
async def scim_schemas(
    request: Request,
    _scim_token: SCIMToken = Depends(verify_scim_bearer),
):
    """SCIM 2.0: List supported resource schemas."""
    return discovery_list([user_schema(_scim_base_url(request)), group_schema(_scim_base_url(request))])


@router.get("/Schemas/{schema_uri:path}")
async def scim_schema(
    schema_uri: str,
    request: Request,
    _scim_token: SCIMToken = Depends(verify_scim_bearer),
):
    """SCIM 2.0: Retrieve one supported resource schema."""
    if schema_uri.casefold() == GROUP_SCHEMA.casefold():
        return group_schema(_scim_base_url(request))
    if schema_uri.casefold() != DISCOVERY_USER_SCHEMA.casefold():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schema not found")
    return user_schema(_scim_base_url(request))


@router.get("/Users")
async def scim_list(
    request: Request,
    startIndex: int = Query(1, description="1-based start index (values below 1 become 1)"),
    count: int = Query(100, description="Requested page size (coerced to the provider's 200-item cap)"),
    filter: str | None = None,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
    attributes: str | None = None,
    excludedAttributes: str | None = None,
):
    """SCIM 2.0: List users."""
    projection = _scim_projection_or_400(attributes, excludedAttributes)
    start_index, page_size = normalize_scim_pagination(startIndex, count)
    try:
        users, total = await scim_list_users(
            db,
            start_index=start_index,
            count=page_size,
            filter_str=filter,
            sso_config_id=scim_token.sso_config_id,
        )
    except SCIMInvalidFilterError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"detail": str(exc), "scimType": "invalidFilter"},
        ) from exc
    identities = await scim_identity_map(
        db,
        [user.id for user in users],
        scim_token.sso_config_id,
    )
    base_url = str(request.base_url).rstrip("/")

    resources = [
        _scim_projected_user(
            user_to_scim_resource(user, base_url, identities.get(user.id)),
            projection,
        )
        for user in users
    ]
    if projection.active:
        return {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
            "totalResults": total,
            "startIndex": start_index,
            "itemsPerPage": len(users),
            "Resources": resources,
        }
    return SCIMListResponse(
        totalResults=total,
        startIndex=start_index,
        itemsPerPage=len(users),
        Resources=resources,
    )


@router.get("/Users/{user_id}")
async def scim_get(
    user_id: uuid.UUID,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
    attributes: str | None = None,
    excludedAttributes: str | None = None,
):
    """SCIM 2.0: Get a single user."""
    projection = _scim_projection_or_400(attributes, excludedAttributes)
    user = await scim_get_user(db, user_id, sso_config_id=scim_token.sso_config_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    identities = await scim_identity_map(db, [user.id], scim_token.sso_config_id)
    base_url = str(request.base_url).rstrip("/")
    return _scim_projected_user(
        user_to_scim_resource(user, base_url, identities.get(user.id)),
        projection,
    )


@router.post("/Users", status_code=201)
async def scim_create(
    payload: SCIMUserRequest,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
    attributes: str | None = None,
    excludedAttributes: str | None = None,
):
    """SCIM 2.0: Create a user."""
    projection = _scim_projection_or_400(attributes, excludedAttributes)
    if not payload.emails:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one email is required",
        )
    email = _scim_patch_email(payload.emails)
    if email is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="emails must contain valid values and at most one primary",
        )
    if scim_token.sso_config_id is not None and not payload.externalId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="externalId is required for an IdP-bound SCIM token",
        )

    display_name = _scim_display_name(payload)

    group_refs = _scim_group_refs(payload.groups)
    if group_refs is None:
        raise HTTPException(status_code=400, detail="groups contain conflicting or invalid values")
    groups = _scim_group_names(group_refs)
    client_ip = request.client.host if request.client else None

    try:
        user = await scim_create_user(
            db=db,
            username=payload.userName,
            email=email,
            display_name=display_name,
            external_id=payload.externalId,
            groups=groups,
            group_refs=group_refs,
            active=payload.active,
            sso_config_id=scim_token.sso_config_id,
            ip_address=client_ip,
        )
        await db.commit()
        await db.refresh(user)
    except IntegrityError as exc:
        await _raise_scim_integrity_conflict(db, exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    base_url = str(request.base_url).rstrip("/")
    identities = await scim_identity_map(db, [user.id], scim_token.sso_config_id)
    return _scim_projected_user(
        user_to_scim_resource(user, base_url, identities.get(user.id)),
        projection,
    )


@router.put("/Users/{user_id}")
async def scim_replace(
    user_id: uuid.UUID,
    payload: SCIMUserRequest,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
    attributes: str | None = None,
    excludedAttributes: str | None = None,
):
    """SCIM 2.0: Replace (full update) a user."""
    projection = _scim_projection_or_400(attributes, excludedAttributes)
    if scim_token.sso_config_id is not None and not payload.externalId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="externalId is required for an IdP-bound SCIM token",
        )
    if not payload.emails:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one email is required",
        )
    email = _scim_patch_email(payload.emails)
    if email is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="emails must contain valid values and at most one primary",
        )

    display_name = _scim_display_name(payload)

    group_refs = _scim_group_refs(payload.groups)
    if group_refs is None:
        raise HTTPException(status_code=400, detail="groups contain conflicting or invalid values")
    groups = _scim_group_names(group_refs)
    client_ip = request.client.host if request.client else None

    try:
        user = await scim_update_user(
            db=db,
            user_id=user_id,
            username=payload.userName,
            email=email,
            display_name=display_name,
            external_id=payload.externalId,
            active=payload.active,
            groups=groups,
            group_refs=group_refs,
            sso_config_id=scim_token.sso_config_id,
            ip_address=client_ip,
            full_replace=True,
        )
        await db.commit()
        await user_lockout.finish_staged(db)
        await db.refresh(user)
    except IntegrityError as exc:
        await _raise_scim_integrity_conflict(db, exc)
    except SCIMUserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    base_url = str(request.base_url).rstrip("/")
    identities = await scim_identity_map(db, [user.id], scim_token.sso_config_id)
    return _scim_projected_user(
        user_to_scim_resource(user, base_url, identities.get(user.id)),
        projection,
    )


@router.patch("/Users/{user_id}")
async def scim_patch(
    user_id: uuid.UUID,
    payload: SCIMPatchRequestPayload,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
    attributes: str | None = None,
    excludedAttributes: str | None = None,
):
    """SCIM 2.0: Patch (partial update) a user."""
    projection = _scim_projection_or_400(attributes, excludedAttributes)
    client_ip = request.client.host if request.client else None

    username = None
    email = None
    display_name = None
    clear_display_name = False
    external_id = None
    active = None
    groups = None
    group_operations: list[tuple[str, list[dict[str, str]] | None]] = []

    if not payload.Operations:
        raise HTTPException(status_code=400, detail="At least one PATCH operation is required")

    for op in payload.Operations:
        op_type = op.op.lower()
        path = _canonical_scim_patch_path(op.path)
        if op_type == "replace":
            if path == "userName":
                username = _scim_patch_string(
                    op.value, "userName", SCIM_USERNAME_MAX_LENGTH
                )
            elif path == "externalId":
                external_id = _scim_patch_string(
                    op.value, "externalId", SCIM_EXTERNAL_ID_MAX_LENGTH
                )
            elif path == "active":
                if not isinstance(op.value, bool):
                    raise HTTPException(status_code=400, detail="active must be a boolean")
                active = op.value
            elif path == "displayName":
                display_name = _scim_patch_string(
                    op.value,
                    "displayName",
                    SCIM_DISPLAY_NAME_MAX_LENGTH,
                    allow_empty=True,
                )
                clear_display_name = False
            elif path == "name.formatted":
                display_name = _scim_patch_string(
                    op.value,
                    "name.formatted",
                    SCIM_DISPLAY_NAME_MAX_LENGTH,
                    allow_empty=True,
                )
                clear_display_name = False
            elif path == "name":
                display_name = _scim_patch_name(op.value)
                clear_display_name = False
            elif path == "emails":
                email = _scim_patch_email(op.value)
                if email is None:
                    raise HTTPException(status_code=400, detail="emails must contain a valid value")
            elif path == "groups":
                refs = _scim_group_refs(op.value)
                if refs is None:
                    raise HTTPException(status_code=400, detail="groups must be an array")
                group_operations.append(("replace", refs))
            elif path is None and isinstance(op.value, dict):
                # Bulk replace
                try:
                    bulk_value = _canonical_scim_patch_object(op.value)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if "userName" in bulk_value:
                    username = _scim_patch_string(
                        bulk_value["userName"], "userName", SCIM_USERNAME_MAX_LENGTH
                    )
                if "externalId" in bulk_value:
                    external_id = _scim_patch_string(
                        bulk_value["externalId"],
                        "externalId",
                        SCIM_EXTERNAL_ID_MAX_LENGTH,
                    )
                if "active" in bulk_value:
                    if not isinstance(bulk_value["active"], bool):
                        raise HTTPException(status_code=400, detail="active must be a boolean")
                    active = bulk_value["active"]
                if "displayName" in bulk_value:
                    display_name = _scim_patch_string(
                        bulk_value["displayName"],
                        "displayName",
                        SCIM_DISPLAY_NAME_MAX_LENGTH,
                        allow_empty=True,
                    )
                    clear_display_name = False
                if "name.formatted" in bulk_value:
                    display_name = _scim_patch_string(
                        bulk_value["name.formatted"],
                        "name.formatted",
                        SCIM_DISPLAY_NAME_MAX_LENGTH,
                        allow_empty=True,
                    )
                    clear_display_name = False
                if "name" in bulk_value:
                    display_name = _scim_patch_name(bulk_value["name"])
                    clear_display_name = False
                if "emails" in bulk_value:
                    email = _scim_patch_email(bulk_value["emails"])
                    if email is None:
                        raise HTTPException(status_code=400, detail="emails must contain a valid value")
                if "groups" in bulk_value:
                    refs = _scim_group_refs(bulk_value["groups"])
                    if refs is None:
                        raise HTTPException(status_code=400, detail="groups must be an array")
                    group_operations.append(("replace", refs))
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported PATCH path: {op.path}")
        elif op_type == "add" and path == "groups":
            refs = _scim_group_refs(op.value)
            if refs is None:
                raise HTTPException(status_code=400, detail="groups must be an array")
            group_operations.append(("add", refs))
        elif op_type == "remove":
            filtered_name = _scim_group_filter_name(path)
            if filtered_name is not None:
                group_operations.append(("remove", [{"value": filtered_name}]))
            elif path == "groups":
                if op.value is None:
                    group_operations.append(("replace", []))
                else:
                    refs = _scim_group_refs(op.value)
                    if refs is None:
                        raise HTTPException(status_code=400, detail="groups must be an array")
                    group_operations.append(("remove", refs))
            elif path in {"displayName", "name", "name.formatted"}:
                display_name = None
                clear_display_name = True
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported PATCH path: {op.path}")
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported PATCH operation: {op.op}")

    if external_id is not None and scim_token.sso_config_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="externalId updates require an IdP-bound SCIM token",
        )

    try:
        user = await scim_update_user(
            db=db,
            user_id=user_id,
            username=username,
            email=email,
            display_name=display_name,
            clear_display_name=clear_display_name,
            external_id=external_id,
            active=active,
            groups=groups,
            group_operations=group_operations or None,
            sso_config_id=scim_token.sso_config_id,
            ip_address=client_ip,
        )
        await db.commit()
        await user_lockout.finish_staged(db)
        await db.refresh(user)
    except IntegrityError as exc:
        await _raise_scim_integrity_conflict(db, exc)
    except SCIMUserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    base_url = str(request.base_url).rstrip("/")
    identities = await scim_identity_map(db, [user.id], scim_token.sso_config_id)
    return _scim_projected_user(
        user_to_scim_resource(user, base_url, identities.get(user.id)),
        projection,
    )


@router.delete("/Users/{user_id}", status_code=204, response_class=Response)
async def scim_delete(
    user_id: uuid.UUID,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
):
    """SCIM 2.0: Delete a user — deactivate (soft-delete) by default, or erase the person's data when the
    operator setting ``scim_delete_action`` is ``erase`` (W38).

    Deactivate (the default): the account is switched off and kept; a later ``GET`` still answers it with
    ``active: false``. Erase: the W31 erasure with the identity provider as the requester — the account is locked
    out at once (sessions, tokens and keys) in this request's one commit, the person's data is pseudonymised by the
    worker afterwards, and a pending erasure request of theirs is accepted. A retry while that erasure runs, or a
    ``DELETE`` of an erased account, changes nothing. When the erasure is refused (a service account, an export
    still running) the account is deactivated instead and the refusal is recorded as a failed identity event.
    Each of those cases answers 204 with no body.

    The last active administrator is never deactivated or erased over SCIM: the request is refused with 409 and
    the account stays active. A token that is not bound to an identity provider reaches only accounts that SCIM
    created or that have a federated link; any other id answers 404.
    """
    client_ip = request.client.host if request.client else None

    try:
        job_id = await scim_delete_user(
            db,
            user_id=user_id,
            sso_config_id=scim_token.sso_config_id,
            scim_token_id=getattr(scim_token, "id", None),
            ip_address=client_ip,
        )
        await db.commit()
        await user_lockout.finish_staged(db)
    except IntegrityError as exc:
        await _raise_scim_integrity_conflict(db, exc)
    except SCIMUserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )

    if job_id is not None:
        # AFTER the commit (the worker must see the job): the erasure route's order — the membership cache,
        # then the enqueue. A lost enqueue only logs; the janitor re-sends a job left queued.
        await invalidate_membership_cache(user_id)
        _dispatch_erasure(job_id)
    return None


def _dispatch_erasure(job_id: uuid.UUID) -> None:
    """Enqueue the erasure worker for a SCIM-started erasure (``routers/subject_erasure.py``'s ``_dispatch``)."""
    try:
        from app.worker.tasks import erase_subject_data

        erase_subject_data.apply_async(args=[str(job_id)])
    except Exception as exc:  # noqa: BLE001 - the job row is committed; the janitor re-sends it
        logger.warning("scim_erasure_dispatch_failed job_id=%s error_type=%s", job_id, type(exc).__name__)


# ── SCIM Group Endpoints (W20 ADM-09) ───────────────────────────────────────

_GROUP_CONFLICT = {"detail": "A group with that displayName exists", "scimType": "uniqueness"}
_GROUP_FILTER = re.compile(r'^\s*displayName\s+eq\s+"([^"]{1,255})"\s*$', re.IGNORECASE)
_MEMBER_PATH = re.compile(r'^members\[value eq "([^"]+)"\]$', re.IGNORECASE)


def _group_resource(group, members: list, base_url: str) -> dict:
    return {
        "schemas": [GROUP_SCHEMA],
        "id": str(group.id),
        "displayName": group.display_name,
        **({"externalId": group.external_id} if group.external_id else {}),
        "members": [{"value": str(u.id), "display": u.username} for u in members],
        "meta": {
            "resourceType": "Group",
            "location": f"{base_url}{router.prefix}/Groups/{group.id}",
            "version": f'W/"{group.version}"',
        },
    }


async def _load_group(db: AsyncSession, group_id: uuid.UUID, sso_config_id: uuid.UUID | None):
    from app.models.postgres import SCIMGroup
    from app.services.scim_group_service import group_authority_key

    group = (await db.execute(select(SCIMGroup).where(
        SCIMGroup.id == group_id,
        SCIMGroup.authority_key == group_authority_key(sso_config_id),
    ))).scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    return group


async def _group_members(db: AsyncSession, group_id: uuid.UUID, sso_config_id: uuid.UUID | None) -> list:
    """The group's members the token may see (the user routes' scope), by username."""
    from app.models.postgres import SCIMGroupMember

    query = (
        select(User).join(SCIMGroupMember, SCIMGroupMember.user_id == User.id)
        .where(SCIMGroupMember.group_id == group_id).order_by(User.username)
    )
    return list((await db.execute(_scope_user_query(query, sso_config_id))).scalars().all())


async def _with_unseen_members(
    db: AsyncSession, group_id: uuid.UUID, target: set[uuid.UUID], sso_config_id: uuid.UUID | None,
) -> set[uuid.UUID]:
    """``target`` plus the group's current members the token cannot see, so a member write (replace, remove,
    PUT) never drops a user who is outside the token's scope."""
    from app.services import scim_group_service as sgs

    current = set(await sgs.group_member_ids(db, group_id))
    return target | (current - await scim_visible_user_ids(db, current, sso_config_id))


async def _member_ids(db: AsyncSession, refs: object, sso_config_id: uuid.UUID | None) -> set[uuid.UUID]:
    """SCIM ``members`` → user ids; an unknown or malformed value is a 400 invalidValue. A user the token
    cannot see (the user routes' scope) is unknown here too, so a group never takes one as a member."""
    if refs in (None, ""):
        return set()
    if not isinstance(refs, list):
        raise HTTPException(status_code=400, detail={"detail": "members must be a list", "scimType": "invalidValue"})
    ids: set[uuid.UUID] = set()
    for ref in refs:
        raw = ref.get("value") if isinstance(ref, dict) else None
        try:
            ids.add(uuid.UUID(str(raw)))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"detail": f"Invalid member value {raw!r}", "scimType": "invalidValue"})
    if ids:
        found = await scim_visible_user_ids(db, ids, sso_config_id)
        if ids - found:
            raise HTTPException(status_code=400, detail={"detail": "Unknown member id(s)", "scimType": "invalidValue"})
    return ids


async def _commit_group_change(db: AsyncSession, group, changed_users) -> None:
    from app.services import scim_group_service as sgs

    await sgs.reconcile_users(db, changed_users)
    group.version = (group.version or 0) + 1
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail=_GROUP_CONFLICT)
    await sgs.invalidate(changed_users)


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("/Groups")
async def scim_list_groups(
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
    filter: str | None = None,
    startIndex: int = Query(1, ge=1),
    count: int = Query(100, ge=0, le=500),
):
    """SCIM 2.0: list groups (W20 ADM-09); ``filter=displayName eq "<name>"`` only."""
    from sqlalchemy import func as sa_func

    from app.models.postgres import SCIMGroup
    from app.services.scim_group_service import group_authority_key

    query = select(SCIMGroup).where(SCIMGroup.authority_key == group_authority_key(scim_token.sso_config_id))
    if filter:
        m = _GROUP_FILTER.match(filter)
        if not m:
            raise HTTPException(status_code=400, detail={"detail": 'Only displayName eq "<name>" is supported', "scimType": "invalidFilter"})
        query = query.where(sa_func.lower(SCIMGroup.display_name) == m.group(1).lower())
    groups = list((await db.execute(query.order_by(SCIMGroup.display_name))).scalars().all())
    page = groups[startIndex - 1:startIndex - 1 + count]
    resources = [_group_resource(g, await _group_members(db, g.id, scim_token.sso_config_id), _base(request)) for g in page]
    return {"schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"], "totalResults": len(groups),
            "startIndex": startIndex, "itemsPerPage": len(resources), "Resources": resources}


@router.get("/Groups/{group_id}")
async def scim_get_group(
    group_id: uuid.UUID,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
):
    """SCIM 2.0: one group with its members."""
    group = await _load_group(db, group_id, scim_token.sso_config_id)
    return _group_resource(group, await _group_members(db, group.id, scim_token.sso_config_id), _base(request))


@router.post("/Groups", status_code=201)
async def scim_create_group(
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
):
    """SCIM 2.0: create a group; its members' project memberships follow the group's mappings."""
    from app.models.postgres import SCIMGroup
    from app.services import scim_group_service as sgs

    body = await request.json()
    name = str(body.get("displayName") or "").strip()
    if not name or len(name) > 255:
        raise HTTPException(status_code=400, detail={"detail": "displayName is required", "scimType": "invalidValue"})
    ids = await _member_ids(db, body.get("members"), scim_token.sso_config_id)
    external = str(body.get("externalId"))[:255] if body.get("externalId") else None
    group = SCIMGroup(
        authority_key=sgs.group_authority_key(scim_token.sso_config_id),
        display_name=name,
        external_id=external,
        version=0,
    )
    db.add(group)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail=_GROUP_CONFLICT)
    changed = await sgs.set_members(db, group.id, ids)
    await _commit_group_change(db, group, changed)
    await db.refresh(group)
    return _group_resource(group, await _group_members(db, group.id, scim_token.sso_config_id), _base(request))


@router.put("/Groups/{group_id}")
async def scim_replace_group(
    group_id: uuid.UUID,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
):
    """SCIM 2.0: replace a group's name and members."""
    from app.services import scim_group_service as sgs

    group = await _load_group(db, group_id, scim_token.sso_config_id)
    body = await request.json()
    name = str(body.get("displayName") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"detail": "displayName is required", "scimType": "invalidValue"})
    group.display_name = name[:255]
    if "externalId" in body:
        group.external_id = str(body["externalId"])[:255] if body["externalId"] else None
    ids = await _member_ids(db, body.get("members"), scim_token.sso_config_id)
    changed = await sgs.set_members(db, group.id, await _with_unseen_members(db, group.id, ids, scim_token.sso_config_id))
    await _commit_group_change(db, group, changed)
    await db.refresh(group)
    return _group_resource(group, await _group_members(db, group.id, scim_token.sso_config_id), _base(request))


@router.patch("/Groups/{group_id}")
async def scim_patch_group(
    group_id: uuid.UUID,
    request: Request,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
):
    """SCIM 2.0 PatchOp on ``members`` (add / remove / replace, and ``members[value eq "<id>"]``) and ``displayName``."""
    from app.services import scim_group_service as sgs

    group = await _load_group(db, group_id, scim_token.sso_config_id)
    body = await request.json()
    ops = body.get("Operations") if isinstance(body, dict) else None
    if not isinstance(ops, list) or not ops:
        raise HTTPException(status_code=400, detail={"detail": "Operations are required", "scimType": "invalidSyntax"})
    target = set(await sgs.group_member_ids(db, group.id))
    for op_ in ops:
        kind = str(op_.get("op", "")).lower()
        path = str(op_.get("path") or "")
        value = op_.get("value")
        member_path = _MEMBER_PATH.match(path)
        if path.lower() == "members" or (not path and kind in ("add", "replace") and isinstance(value, dict) and "members" in value):
            refs = value.get("members") if isinstance(value, dict) else value
            ids = await _member_ids(db, refs, scim_token.sso_config_id)
            if kind == "add":
                target |= ids
            elif kind == "remove":
                target = target - ids if ids else set()
            elif kind == "replace":
                target = ids
            else:
                raise HTTPException(status_code=400, detail={"detail": f"Unsupported op {kind!r}", "scimType": "invalidSyntax"})
        elif member_path and kind == "remove":
            try:
                target.discard(uuid.UUID(member_path.group(1)))
            except ValueError:
                raise HTTPException(status_code=400, detail={"detail": "Invalid member value", "scimType": "invalidValue"})
        elif path.lower() == "displayname" and kind in ("add", "replace") and isinstance(value, str) and value.strip():
            group.display_name = value.strip()[:255]
        elif not path and kind == "replace" and isinstance(value, dict) and isinstance(value.get("displayName"), str):
            group.display_name = value["displayName"].strip()[:255]
        else:
            raise HTTPException(status_code=400, detail={"detail": f"Unsupported patch path {path!r}", "scimType": "invalidPath"})
    target = await _with_unseen_members(db, group.id, target, scim_token.sso_config_id)
    changed = await sgs.set_members(db, group.id, target)
    await _commit_group_change(db, group, changed)
    await db.refresh(group)
    return _group_resource(group, await _group_members(db, group.id, scim_token.sso_config_id), _base(request))


@router.delete("/Groups/{group_id}", status_code=204, response_class=Response)
async def scim_delete_group(
    group_id: uuid.UUID,
    scim_token: SCIMToken = Depends(verify_scim_bearer),
    db: AsyncSession = Depends(get_db),
):
    """SCIM 2.0: delete a group; memberships it alone granted are removed."""
    from app.services import scim_group_service as sgs

    group = await _load_group(db, group_id, scim_token.sso_config_id)
    changed = await sgs.delete_group(db, group)
    await db.commit()
    await sgs.invalidate(changed)
    return None


# ── SCIM Token Management (Admin-only) ──────────────────────────────────────


@token_router.get("", response_model=list[SCIMTokenResponse])
async def list_scim_tokens(
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """List all SCIM tokens (ADMIN only)."""
    result = await db.execute(
        select(SCIMToken).order_by(SCIMToken.created_at.desc())
    )
    return result.scalars().all()


@token_router.post("", response_model=SCIMTokenCreatedResponse, status_code=201)
async def create_token(
    payload: SCIMTokenCreate,
    request: Request,
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """Create a new SCIM bearer token (ADMIN only). The raw token is shown once."""
    token, raw_token = await create_scim_token(
        db=db,
        name=payload.name,
        created_by_id=current_user.id,
        sso_config_id=payload.sso_config_id,
        expires_days=payload.expires_days,
    )
    await log_identity_event(
        db,
        IdentityEventType.SCIM_TOKEN_CREATED,
        sso_config_id=token.sso_config_id,
        actor_id=current_user.id,
        actor_name=current_user.username,
        detail={
            "token_id": str(token.id),
            "name": token.name,
            "token_hint": token.token_hint,
            "expires_at": token.expires_at.isoformat() if token.expires_at else None,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(token)

    return SCIMTokenCreatedResponse(
        id=token.id,
        name=token.name,
        token_hint=token.token_hint,
        sso_config_id=token.sso_config_id,
        is_active=token.is_active,
        last_used_at=token.last_used_at,
        expires_at=token.expires_at,
        created_at=token.created_at,
        raw_token=raw_token,
    )


@token_router.delete("/{token_id}", status_code=204)
async def revoke_scim_token(
    token_id: uuid.UUID,
    request: Request,
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """Revoke a SCIM token (ADMIN only)."""
    result = await db.execute(
        select(SCIMToken).where(SCIMToken.id == token_id)
    )
    token = result.scalar_one_or_none()
    if not token:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SCIM token not found")

    token.is_active = False
    await log_identity_event(
        db,
        IdentityEventType.SCIM_TOKEN_REVOKED,
        sso_config_id=token.sso_config_id,
        actor_id=current_user.id,
        actor_name=current_user.username,
        detail={
            "token_id": str(token.id),
            "name": token.name,
            "token_hint": token.token_hint,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return None
