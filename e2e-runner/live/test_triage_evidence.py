"""Disposable proof of the read-only triage evidence journey."""

import pytest
from test_integrated_journeys import account, data, fixture_label, upload

pytestmark = [pytest.mark.live, pytest.mark.ephemeral]


def test_triage_evidence_scoped_without_inference(project, role_client):
    engineer, _ = account(project, role_client, "QA_ENGINEER")
    viewer, _ = account(project, role_client, "VIEWER")
    label = fixture_label(project)
    run_id, rows = upload(project, label)
    failure_id = rows[label + "_failure_a"]["id"]
    analysis = f"analyze/{failure_id}"
    path = f"{analysis}/triage-evidence"

    data(engineer.get(analysis), 404)
    response = engineer.get(path)
    observation = data(response)
    assert response.headers["cache-control"] == "private, no-store"
    assert observation["run_id"] == run_id
    assert observation["test_case_id"] == failure_id
    assert observation["build_number"] == label + "-one"
    assert observation["status"] == "FAILED"
    assert observation["history_status"] == "insufficient"
    assert observation["sources"] == []
    assert data(engineer.get(path)) == observation
    data(engineer.get(analysis), 404)

    passing_id = rows[label + "_passing"]["id"]
    data(engineer.get(f"analyze/{passing_id}/triage-evidence"), 422)
    data(viewer.get(path), 403)
    owner, _, project_name = project
    other_name = project_name + "-triage"
    other_id = data(owner.post("projects", json={"name": other_name, "slug": other_name}), 201)["id"]
    try:
        _, other_rows = upload((owner, other_id, other_name), label)
        same_name_id = other_rows[label + "_failure_a"]["id"]
        refusal = data(engineer.get(f"analyze/{same_name_id}/triage-evidence"), 403)
        assert "sources" not in refusal
        assert data(engineer.get(path)) == observation
    finally:
        cleanup = owner.delete(f"projects/{other_id}")
        assert cleanup.status_code == 204
