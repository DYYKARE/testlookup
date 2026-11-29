"""The SPA's role and permission vocabulary equals the backend's (enterprise roles E00-S04).

``frontend/src/types/permissions.ts`` spells out the ``Permission`` union and the role lists the SPA uses for
``can()`` and the role pickers. ``GET /api/v1/me/permissions`` answers with plain strings, so the OpenAPI
document cannot catch a drift: a permission added on one side only would make ``can()`` silently false.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.core.permissions import EXTRA_ROLE_CHOICES, LADDER, Permission
from app.models.postgres import UserRole

SPA_TYPES = Path(__file__).resolve().parents[2] / "frontend" / "src" / "types" / "permissions.ts"


def _source() -> str:
    return SPA_TYPES.read_text(encoding="utf-8")


def _union(name: str) -> list[str]:
    match = re.search(rf"export type {name} =(.*?)(?:\n\n|\nexport )", _source(), re.S)
    assert match, f"{name} not found in {SPA_TYPES}"
    return re.findall(r"'([^']+)'", match.group(1))


def _array(name: str) -> list[str]:
    match = re.search(rf"export const {name}: [^=]+= \[([^\]]*)\]", _source())
    assert match, f"{name} not found in {SPA_TYPES}"
    return re.findall(r"'([^']+)'", match.group(1))


def test_the_spa_permission_union_is_the_backend_catalogue_in_order():
    assert _union("Permission") == [p.value for p in Permission]


def test_the_spa_rank_and_job_role_lists_match():
    assert _union("RankRole") == [r.value for r in LADDER]
    assert _array("RANK_ROLES") == [r.value for r in LADDER]
    assert _union("JobRole") == [r.value for r in EXTRA_ROLE_CHOICES]
    assert _array("JOB_ROLES") == [r.value for r in EXTRA_ROLE_CHOICES]


def test_the_spa_admin_only_grants_match_the_backend():
    """D-17: the SPA leaves out of a QA lead's pickers exactly the roles the server refuses them."""
    from app.core.permissions import ADMIN_ONLY_GRANTS

    assert set(_array("ADMIN_ONLY_GRANTS")) == {r.value for r in ADMIN_ONLY_GRANTS}


def test_every_backend_role_is_an_spa_role():
    spa = set(_union("RankRole")) | set(_union("JobRole")) | {"AGENT"}
    assert spa == {r.value for r in UserRole}


def test_the_spa_agent_forbidden_list_matches_the_backend():
    """E01 (SoD-1): the register-agent form disables exactly what the server refuses, in catalogue order."""
    from app.core.permissions import AGENT_FORBIDDEN

    content = (SPA_TYPES.parents[1] / "content" / "agentPermissions.ts").read_text(encoding="utf-8")
    spa = re.search(r"export const AGENT_FORBIDDEN: [^=]+= \[(.*?)\]", content, re.S)
    assert spa, "AGENT_FORBIDDEN not found"
    assert re.findall(r"'([^']+)'", spa.group(1)) == [p.value for p in Permission if p in AGENT_FORBIDDEN]


def test_the_spa_agent_checklist_offers_only_grantable_permissions_and_all_of_them():
    """E01-S02: every permission an agent may hold (beyond the reads its role brings) is offered once."""
    from app.core.permissions import AGENT_FORBIDDEN, ROLE_PERMISSIONS

    content = (SPA_TYPES.parents[1] / "content" / "agentPermissions.ts").read_text(encoding="utf-8")
    offered = re.findall(r"permission: '([^']+)'", content)
    grantable = [p.value for p in Permission
                 if p not in AGENT_FORBIDDEN and p not in ROLE_PERMISSIONS[UserRole.AGENT]]
    assert sorted(offered) == sorted(grantable) and len(offered) == len(set(offered))


def test_the_spa_agent_key_scopes_match_the_backend():
    from app.services.agent_principal_service import AGENT_KEY_SCOPES

    types = (SPA_TYPES.parent / "agentPrincipals.ts").read_text(encoding="utf-8")
    spa = re.search(r"export const AGENT_KEY_SCOPES = \[(.*?)\]", types, re.S)
    assert spa and tuple(re.findall(r"'([^']+)'", spa.group(1))) == AGENT_KEY_SCOPES


def test_the_spa_key_scope_picker_offers_exactly_the_server_vocabulary():
    """``POST /api/v1/keys`` refuses any other scope name, and a missing one cannot be minted from the UI."""
    from app.core.deps import API_KEY_SCOPES

    options = (SPA_TYPES.parents[1] / "pages" / "keyScopeOptions.ts").read_text(encoding="utf-8")
    spa = re.search(r"export const AVAILABLE_SCOPES = \[(.*?)\]", options, re.S)
    assert spa and re.findall(r"'([^']+)'", spa.group(1)) == list(API_KEY_SCOPES)
