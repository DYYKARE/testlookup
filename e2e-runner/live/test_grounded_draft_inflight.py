"""A grounded Draft admitted before a pause is saved, cited and reviewable after it."""

import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fakes_config import APP_SETTINGS  # the runner folder is not a package
from test_integrated_journeys import receiver, until  # noqa: F401 - receiver is a fixture

pytestmark = [pytest.mark.live, pytest.mark.ephemeral]

FLAG = "feature-flags/knowledge_rag"
CASES = "test-management/cases"
INDEX = "settings/ai/embedding-index"
FIXTURE_EMBEDDER = {"embedding_provider": "ollama", "embedding_model": "release-fixture"}
REQUIREMENT = "REQ-1"
STATEMENT = f"{REQUIREMENT}: The checkout page shows the order total before payment."


def call(client, method, path, code=200, **kwargs):
    result = client.request(method, path, **kwargs)
    detail = ""
    if result.status_code != code:
        try:
            detail = str(result.json().get("detail"))[:300]
        except Exception:  # noqa: BLE001 - the status alone is reported
            detail = result.text[:120]
    assert result.status_code == code, (
        f"{method} {path}: HTTP {result.status_code} (expected {code}), "
        f"request {result.headers.get('x-request-id')}: {detail}"
    )
    return result.json() if result.content else None


def use_embedder(admin, embedder):
    """Make ``embedder`` the active one and wait for the index to settle on it.

    The disposable stack has no model file for the built-in embedder, so a
    requirement can only be indexed through the fixture's model route.
    """
    wanted = f"{embedder['embedding_provider']}:{embedder['embedding_model']}"
    if call(admin, "GET", INDEX)["active"]["key"] != wanted:
        call(admin, "PUT", "settings/ai", json=embedder)
    state = until(
        lambda: call(admin, "GET", INDEX),
        lambda body: body["status"] != "building",
        "the embedding index to settle",
        seconds=120,
    )
    assert (state["status"], state["active"]["key"]) == ("idle", wanted), (
        state["status"], state["active"]["key"], state.get("last_error"),
    )


def test_paused_grounded_generation_keeps_admitted_draft(project, role_client, receiver):  # noqa: F811
    reviewer, project_id, name = project
    author, author_user = role_client("QA_ENGINEER")
    admin, _ = role_client("ADMIN")
    reviewer_user = call(reviewer, "GET", "auth/me")
    assert author_user["id"] != reviewer_user["id"]
    call(reviewer, "POST", f"projects/{project_id}/members", 201,
         json={"user_id": author_user["id"], "role": "QA_ENGINEER"})
    call(reviewer, "PUT", f"projects/{project_id}", json={"require_case_review": True})

    flag = call(admin, "GET", FLAG)
    flag_before = {
        key: flag[key]
        for key in ("enabled_global", "enabled_projects", "enabled_roles", "rollout_percent")
    }
    assert flag_before["enabled_global"] is False
    hold = "/_release/generation-hold"
    pool = ThreadPoolExecutor(max_workers=1)

    def flag_enabled():
        return call(author, "GET", FLAG + "/status", params={"project_id": project_id})["enabled"]

    def pause():
        call(admin, "PATCH", FLAG, json={**flag_before, "reason": "Restore scoped generation pause"})

    try:
        # A requirement the stack can index: one issue on the private Jira
        # fixture, embedded through the fixture's model route into its index.
        receiver.post("/_release/semantic-index").raise_for_status()
        use_embedder(admin, FIXTURE_EMBEDDER)
        credentials = f"{APP_SETTINGS['JIRA_EMAIL']}:{APP_SETTINGS['JIRA_API_TOKEN']}"
        issue = receiver.post(
            "/rest/api/3/issue",
            headers={"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()},
            json={"fields": {
                "project": {"key": APP_SETTINGS["JIRA_DEFAULT_PROJECT_KEY"]},
                "issuetype": {"name": "Story"},
                "summary": f"Checkout total {name}",
                "description": {"type": "doc", "version": 1, "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": STATEMENT}]},
                ]},
            }},
        )
        assert issue.status_code == 201, issue.status_code
        issue_key = issue.json()["key"]

        call(admin, "PATCH", FLAG, json={
            "enabled_global": True,
            "enabled_projects": [project_id],
            "enabled_roles": ["QA_ENGINEER"],
            "rollout_percent": 100,
            "reason": "Admit one scoped grounded generation",
        })
        assert flag_enabled()
        source = call(
            author, "POST", "knowledge-sources", 201, params={"project_id": project_id},
            json={
                "source_type": "jira_issue",
                "title": f"Checkout requirement {name}",
                "canonical_url": f"https://{APP_SETTINGS['JIRA_DOMAIN']}/browse/{issue_key}",
                "external_id": issue_key,
            },
        )
        source_id = source["id"]
        call(author, "POST", f"knowledge-sources/{source_id}/sync")
        synced = until(
            lambda: call(author, "GET", f"knowledge-sources/{source_id}"),
            lambda body: body["sync_status"] in ("synced", "failed"),
            "the requirement source to sync",
        )
        assert synced["sync_status"] == "synced", synced.get("sync_error")
        found = call(author, "POST", CASES + "/rag-retrieve", json={
            "project_id": project_id, "query_text": STATEMENT, "source_ids": [source_id],
        })
        assert found["total"] >= 1 and {row["source_id"] for row in found["chunks"]} == {source_id}

        # Admit one generation and hold it at the model.
        payload = {
            "project_id": project_id,
            "prompt_text": "Verify the checkout total requirement.",
            "source_ids": [source_id],
            "persist": True,
        }
        assert receiver.post(hold).json() == {"armed": True, "entered": False}
        admitted = pool.submit(author.request, "POST", CASES + "/rag-generate", json=payload, timeout=120)
        until(
            lambda: receiver.get(hold).json(),
            lambda body: body["entered"] or admitted.done(),
            "the admitted generation to reach the model",
            seconds=60,
        )
        assert not admitted.done(), "The generation finished without reaching the held model"

        # Pause. Fresh work is refused while the admitted request is still held.
        pause()
        assert not flag_enabled()
        refused = call(author, "POST", CASES + "/rag-generate", 503, json=payload)
        assert "Knowledge RAG feature is not enabled" in refused["detail"]
        held = receiver.get(hold).json()
        assert held == {"armed": True, "entered": True} and not admitted.done()
        assert call(author, "GET", CASES, params={"project_id": project_id})["total"] == 0

        # Release. The admitted request saves its one cited Draft.
        receiver.delete(hold).raise_for_status()
        answer = admitted.result(timeout=120)
        assert answer.status_code == 200, (
            answer.status_code, answer.headers.get("x-request-id"), answer.text[:300],
        )
        generated = answer.json()
        (case_id,) = generated["created_ids"]
        assert {row["source_id"] for row in generated["citations"]} == {source_id}
        assert all(row["case_index"] == 0 for row in generated["citations"])
    finally:
        receiver.delete(hold)
        pool.shutdown(wait=True)
        pause()
        # The disposable stack keeps the fixture embedder: its built-in one has
        # no model file there, so switching back could not finish.
        receiver.delete("/_release/semantic-index")

    # Paused: an independent reviewer reads the same Draft, batch and coverage.
    case_path = f"{CASES}/{case_id}"
    saved = call(reviewer, "GET", case_path)
    assert (saved["id"], saved["status"], saved["version"], saved["author_id"]) == (
        case_id, "draft", 1, author_user["id"],
    )
    batch = call(reviewer, "GET", f"test-management/batches/{generated['batch_id']}")
    assert batch["id"] == generated["batch_id"] and batch["project_id"] == project_id
    coverage = call(reviewer, "GET", f"test-management/batches/{generated['batch_id']}/coverage")
    assert [
        (row["requirement_id"], row["coverage_status"], row["covered_by_case_ids"]) for row in coverage
    ] == [(REQUIREMENT, "covered", [case_id])]
    listed = call(author, "GET", CASES, params={"project_id": project_id})
    assert [row["id"] for row in listed["items"]] == [case_id]
    still_refused = call(author, "POST", CASES + "/rag-generate", 503, json=payload)
    assert "Knowledge RAG feature is not enabled" in still_refused["detail"]

    # The supported separate review lifecycle still applies to that Draft.
    for version, (actor, action, state) in enumerate(
        (
            (author, "request_review", "review_requested"),
            (reviewer, "claim_review", "under_review"),
            (reviewer, "approve", "approved"),
        ),
        1,
    ):
        result = call(actor, "POST", case_path + "/transition",
                      json={"action": action, "expected_version": version, "notes": name})
        assert (result["status"], result["version"]) == (state, version + 1)
    change = call(author, "GET", case_path + "/history")[0]
    assert (change["change_type"], change["changed_by_id"]) == ("approve", reviewer_user["id"])
