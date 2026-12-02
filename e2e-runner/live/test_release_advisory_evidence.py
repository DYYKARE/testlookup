"""Stored release evidence over a disposable Jenkins-style ingestion."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from test_release_decisions import NAMES, SUITE, create_release, evaluate, response, upload

pytestmark = [pytest.mark.live, pytest.mark.ephemeral]

COMMIT = "1234567890abcdef" * 2 + "12345678"


def test_jenkins_release_advisory_evidence(project, role_client):
    owner, project_id, name = project
    release = create_release(owner, project_id, name)
    route = f"releases/{release['id']}/gate/evidence"
    scope = {
        "project_id": project_id, "commit": COMMIT, "environment": "ci",
        "suite": [SUITE], "max_age_hours": 24,
    }
    never = response(owner, "GET", route, params=scope)
    assert never["status"] == "never_evaluated" and never["decision"] is None

    empty = evaluate(owner, release, "NOT_EVALUATED")
    insufficient = response(owner, "GET", route, params=scope)
    assert insufficient["status"] == "insufficient"
    assert insufficient["decision"]["id"] == empty["decision_id"]

    run_id, _ = upload(
        owner, project_id, name + "-jenkins", ["PASSED"] * len(NAMES),
        release_name=name, commit_hash=COMMIT, environment="ci",
        jenkins_job=name, ci_provider="jenkins",
        executed_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
    )
    decision = evaluate(owner, release, "GO")
    complete = response(owner, "GET", route, params=scope)
    assert complete["status"] == "observed_match"
    assert complete["matching_run_ids"] == [run_id]
    assert complete["decision"]["id"] == decision["decision_id"]
    assert complete["suites"][0]["observations"] == len(NAMES)

    wrong_commit = response(owner, "GET", route, params={**scope, "commit": "f" * 40})
    assert "commit_mismatch" in wrong_commit["issues"]
    wrong_environment = response(owner, "GET", route, params={**scope, "environment": "prod"})
    assert "environment_mismatch" in wrong_environment["issues"]
    stale = response(owner, "GET", route, params={**scope, "max_age_hours": 1})
    assert "stale_run" in stale["issues"]
    missing = response(owner, "GET", route, params={**scope, "suite": [SUITE, "missing"]})
    assert missing["suites"][1]["status"] == "missing"
    response(owner, "GET", route, 409, params={**scope, "project_id": str(uuid.uuid4())})
    viewer, _ = role_client("VIEWER")
    response(viewer, "GET", route, 403, params=scope)
    assert response(owner, "GET", route, params=scope) == complete
    standing = response(owner, "GET", f"releases/{release['id']}/gate")
    assert standing["verdict"] == complete["decision"]["verdict"]
    assert standing["decided_at"] == complete["decision"]["decided_at"]

    failed_name = name + "-blocked"
    blocked = create_release(owner, project_id, failed_name)
    failed_id, _ = upload(
        owner, project_id, name + "-jenkins-failed", ["FAILED", *["PASSED"] * (len(NAMES) - 1)],
        release_name=failed_name, commit_hash=COMMIT, environment="ci",
        jenkins_job=name, ci_provider="jenkins",
        executed_at=datetime.now(timezone.utc).isoformat(),
    )
    blocked_decision = evaluate(owner, blocked, "NO_GO")
    blocked_evidence = response(owner, "GET", f"releases/{blocked['id']}/gate/evidence", params=scope)
    assert blocked_evidence["matching_run_ids"] == [failed_id]
    assert blocked_evidence["decision"]["id"] == blocked_decision["decision_id"]
    assert blocked_evidence["decision"]["verdict"] == "NO_GO"
