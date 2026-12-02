"""Grounded generation pause and independent manual review on a disposable stack."""

import uuid

import pytest

from test_release_decisions import response

pytestmark = [pytest.mark.live, pytest.mark.ephemeral]

FLAG = "feature-flags/knowledge_rag"
CASES = "test-management/cases"


def test_grounded_draft_flag_pause_preserves_manual_case(project, role_client):
    reviewer, project_id, name = project
    author, author_user = role_client("QA_ENGINEER")
    admin, _ = role_client("ADMIN")
    reviewer_user = response(reviewer, "GET", "auth/me")
    assert author_user["id"] != reviewer_user["id"]
    response(
        reviewer,
        "POST",
        f"projects/{project_id}/members",
        201,
        json={"user_id": author_user["id"], "role": "QA_ENGINEER"},
    )
    response(
        reviewer,
        "PUT",
        f"projects/{project_id}",
        json={"require_case_review": True},
    )
    manual = response(
        author,
        "POST",
        CASES,
        201,
        json={"project_id": project_id, "title": name},
    )
    case_path = f"{CASES}/{manual['id']}"
    assert (manual["author_id"], manual["status"], manual["version"]) == (
        author_user["id"],
        "draft",
        1,
    )
    before = response(author, "GET", case_path + "/history")

    def flag_enabled():
        observed = response(
            author, "GET", FLAG + "/status", params={"project_id": project_id}
        )
        return observed["enabled"]

    flag = response(admin, "GET", FLAG)
    settings = {
        key: flag[key]
        for key in (
            "enabled_global",
            "enabled_projects",
            "enabled_roles",
            "rollout_percent",
        )
    }
    assert settings["enabled_global"] is False
    assert not flag_enabled()
    payload = {
        "project_id": project_id,
        "prompt_text": "Verify the scoped synthetic release requirement.",
        "source_ids": [str(uuid.uuid4())],
        "persist": True,
    }
    try:
        response(
            admin,
            "PATCH",
            FLAG,
            json={
                "enabled_global": True,
                "enabled_projects": [project_id],
                "enabled_roles": ["QA_ENGINEER"],
                "rollout_percent": 100,
                "reason": "Exercise scoped release generation validation",
            },
        )
        assert flag_enabled()
        invalid = response(author, "POST", CASES + "/rag-generate", 404, json=payload)
        assert "selected knowledge sources" in invalid["detail"]
    finally:
        response(
            admin,
            "PATCH",
            FLAG,
            json={
                **settings,
                "reason": "Restore scoped generation pause",
            },
        )

    assert not flag_enabled()
    paused = response(author, "POST", CASES + "/rag-generate", 503, json=payload)
    assert "Knowledge RAG feature is not enabled" in paused["detail"]
    assert response(author, "GET", case_path + "/history") == before
    assert response(author, "GET", case_path)["status"] == "draft"
    case_list = response(author, "GET", CASES, params={"project_id": project_id})
    assert case_list["total"] == 1
    assert [case["id"] for case in case_list["items"]] == [manual["id"]]

    for version, (actor, action, expected_state) in enumerate(
        (
            (author, "request_review", "review_requested"),
            (reviewer, "claim_review", "under_review"),
            (reviewer, "approve", "approved"),
        ),
        1,
    ):
        result = response(
            actor,
            "POST",
            case_path + "/transition",
            json={"action": action, "expected_version": version, "notes": name},
        )
        assert (result["status"], result["version"]) == (expected_state, version + 1)
    saved = response(author, "GET", case_path)
    assert (saved["id"], saved["status"], saved["version"]) == (
        manual["id"],
        "approved",
        4,
    )
    change = response(author, "GET", case_path + "/history")[0]
    assert (change["change_type"], change["changed_by_id"]) == (
        "approve",
        reviewer_user["id"],
    )
