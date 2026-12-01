"""Disposable stack proof of the advisory run comparison contract."""
import xml.etree.ElementTree as ET

import pytest
from test_integrated_journeys import account, data, fixture_label, until

pytestmark = [pytest.mark.live, pytest.mark.ephemeral]


def _upload(project, suite, suffix, environment, *, commit_hash, skip=False):
    owner, project_id, _ = project
    report = ET.Element("testsuite", name=suite, tests="2", skipped="1" if skip else "0")
    ET.SubElement(report, "testcase", classname=suite, name="passing", time="0.01")
    second = ET.SubElement(report, "testcase", classname=suite, name="check", time="0.01")
    if skip:
        ET.SubElement(second, "skipped")
    receipt = data(
        owner.post(
            "ingest/file",
            data={
                "project_id": project_id,
                "build_number": f"{suite}-{suffix}",
                "format": "junit",
                "run_ai": "false",
                "branch": "main",
                "commit_hash": commit_hash,
                "environment": environment,
                "jenkins_job": suite,
                "ci_provider": "jenkins",
            },
            files={"file": ("advisory-junit.xml", ET.tostring(report), "application/xml")},
        ),
        202,
    )

    def receipt_state():
        state = data(owner.get(f"ingest/uploads/{receipt['task_id']}"))["state"]
        assert state != "failed", "Owned JUnit fixture failed ingestion"
        return state

    until(receipt_state, lambda state: state == "succeeded", "advisory upload")
    run_id = receipt["run_id"]
    results = data(owner.get(f"runs/{run_id}/tests"))["items"]
    return run_id, {row["test_name"]: row for row in results}


def test_run_compare_advisory_keeps_scope_and_evidence(project, role_client):
    owner, project_id, project_name = project
    viewer, _ = account(project, role_client, "VIEWER")
    suite = fixture_label(project)
    baseline_sha, target_sha = "a" * 40, "b" * 40
    baseline, baseline_results = _upload(project, suite, "baseline", "qa", commit_hash=baseline_sha)
    target, target_results = _upload(project, suite, "target", "qa", commit_hash=target_sha, skip=True)
    incompatible, _ = _upload(project, suite, "different-env", "prod", commit_hash=target_sha, skip=True)
    route = "runs/compare/advisory"

    missing = data(viewer.get(route, params={"right": target}))
    assert (missing["state"], missing["reason"]) == ("insufficient", "baseline_required")
    assert missing["signals"] == []
    params = {"left": baseline, "right": target, "suite_name": suite.upper()}
    response = viewer.get(route, params=params)
    observed = data(response)
    assert response.headers["cache-control"] == "private, no-store"
    assert observed["state"] == "ready"
    assert observed["scope"]["project_id"] == project_id
    assert observed["scope"]["baseline_run_id"] == baseline
    assert observed["scope"]["target_run_id"] == target
    assert observed["scope"]["environment"] == "qa"
    assert observed["scope"]["baseline_commit_sha"] == baseline_sha
    assert observed["scope"]["target_commit_sha"] == target_sha
    assert observed["denominators"] == {"baseline_tests": 2, "target_tests": 2, "matched_tests": 2}
    assert observed["total_signals"] == 1
    signal = observed["signals"][0]
    assert signal["kind"] == "new_skip"
    assert signal["baseline_test_id"] == baseline_results["check"]["id"]
    assert signal["target_test_id"] == signal["source_id"] == target_results["check"]["id"]
    assert (signal["baseline_status"], signal["target_status"]) == ("PASSED", "SKIPPED")

    different_environment = data(viewer.get(route, params={**params, "right": incompatible}))
    assert different_environment["reason"] == "environment_mismatch"
    assert different_environment["signals"] == []

    other_name = project_name + "-advisory"
    other_id = data(owner.post("projects", json={"name": other_name, "slug": other_name}), 201)["id"]
    try:
        other_run, _ = _upload(
            (owner, other_id, other_name), suite, "other", "qa", commit_hash=target_sha, skip=True
        )
        denial = data(viewer.get(route, params={**params, "right": other_run}), 403)
        assert "signals" not in denial
        authorized = data(owner.get(route, params={**params, "right": other_run}))
        assert (authorized["state"], authorized["reason"]) == ("insufficient", "different_projects")
        assert authorized["signals"] == []
        assert data(viewer.get(route, params=params)) == observed
    finally:
        cleanup = owner.delete(f"projects/{other_id}")
        assert cleanup.status_code == 204
