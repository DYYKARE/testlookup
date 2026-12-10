"""Upload real framework output using the installed TestLookup command."""

from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import httpx
import pytest

from conftest import connecting_transport

pytestmark = [pytest.mark.live, pytest.mark.ephemeral]
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PYTHON_CASES = {
    "test_report_pass": "PASSED",
    "test_report_failure": "FAILED",
    "test_report_skipped": "SKIPPED",
}
LOWER_CASES = {"passes": "PASSED", "fails": "FAILED", "skips": "SKIPPED"}
UPPER_CASES = {"Passes": "PASSED", "Fails": "FAILED", "Skips": "SKIPPED"}
ROBOT_CASES = {
    "Producer observed pass": "PASSED",
    "Producer observed failure": "FAILED",
    "Producer observed skip": "SKIPPED",
}
# Expected names and outcomes come from the test programs under fixtures/native/producers.
REPORTS = {
    "junit": ("pytest-junit.xml", PYTHON_CASES),
    "pytest": ("pytest-report.json", PYTHON_CASES),
    "robot": ("robot.xml", ROBOT_CASES),
    "testng": ("native/testng.xml", LOWER_CASES),
    "nunit": ("native/nunit.xml", UPPER_CASES),
    "trx": ("native/report.trx", UPPER_CASES),
    "xunit": ("native/xunit.xml", UPPER_CASES),
    "playwright": ("native/playwright.json", LOWER_CASES),
    "cypress": ("native/cypress.json", LOWER_CASES),
    "cucumber": ("native/cucumber.json", UPPER_CASES),
    "allure": (
        "native/allure-results",
        {"test_report_broken": "BROKEN"},
    ),
}


@pytest.fixture
def run_upload(project, role_client, tmp_path):
    executable = Path(sys.executable).with_name(
        "testlookup.exe" if os.name == "nt" else "testlookup"
    )
    if not executable.is_file():
        pytest.fail(
            "BLOCKED: install the release CLI in the runner environment", pytrace=False
        )
    owner, project_id, name = project
    admin, _ = role_client("ADMIN")
    identity = owner.get("auth/me")
    assert identity.status_code == 200
    created = admin.post(
        "keys",
        json={
            "name": name,
            "project_id": project_id,
            "target_user_id": identity.json()["id"],
            "expires_days": 1,
            "scopes": ["project:write"],
        },
    )
    assert created.status_code == 201, (
        f"Create disposable upload key: HTTP {created.status_code}"
    )
    key = created.json()

    def invoke(arguments, *, ci_environment=None, conflict=False):
        child_environment = {
            **os.environ,
            "TESTLOOKUP_URL": os.environ["TL_API"],
            "TESTLOOKUP_API_KEY": key["raw_key"],
            "XDG_CONFIG_HOME": str(tmp_path),
            "PYTHONUTF8": "1",
        }
        if ci_environment is not None:
            # The release runner may itself be in GitHub Actions.
            for name in ("GITHUB_ACTIONS", "GITLAB_CI"):
                child_environment.pop(name, None)
            for name in tuple(child_environment):
                if not name.startswith("TESTLOOKUP_CI_"):
                    continue
                child_environment.pop(name)
            child_environment.update(ci_environment)
        result = subprocess.run(
            [str(executable), "upload", "file", *arguments],
            env=child_environment,
            cwd=tmp_path,
            capture_output=True,
            timeout=180,
        )
        # Never include raw subprocess output or the API key in release evidence.
        exit_code = result.returncode
        if conflict:
            has_conflict = b"Server error (409)" in result.stderr
            assert exit_code == 1 and has_conflict, "Changed replay intent must return HTTP 409"
            return None
        assert exit_code == 0, f"CLI upload --wait exited {exit_code}"
        return json.loads(result.stdout)

    try:
        yield invoke
    finally:
        assert admin.delete("keys/" + key["id"]).status_code == 204


@pytest.mark.parametrize("fmt", REPORTS)
def test_cli_upload_native(project, run_upload, fmt):
    client, project_id, build = project
    filename, expected = REPORTS[fmt]
    source = FIXTURES / filename
    if fmt == "allure":
        # allure-pytest generates a new UUID filename each time fixtures are regenerated.
        [source] = [
            record
            for record in sorted(source.glob("*-result.json"))
            if json.loads(record.read_bytes())["name"] == "test_report_broken"
        ]
    if fmt == "junit":
        from testlookup_cli.commands.upload import SUPPORTED_UPLOAD_FORMATS

        assert set(SUPPORTED_UPLOAD_FORMATS) - {"auto"} == set(REPORTS)
    receipt = run_upload(
        [
            str(source),
            "--project",
            project_id,
            "--build",
            build,
            "--format",
            fmt,
            "--wait",
            "--wait-timeout",
            "90",
            "--no-ai",
            "--no-run-context",
            "--no-commit-range",
            "--profile",
            build,
            "--output",
            "json",
        ],
    )
    assert receipt["state"] == "succeeded" and receipt["task_id"] and receipt["run_id"]
    run_id = receipt["run_id"]
    persisted = client.get("runs/" + run_id)
    assert persisted.status_code == 200
    run = persisted.json()
    assert (run["id"], run["project_id"], run["build_number"], run["total_tests"]) == (
        run_id,
        project_id,
        build,
        len(expected),
    )
    counts = Counter(expected.values())
    for status in ("PASSED", "FAILED", "BROKEN", "SKIPPED"):
        assert run[status.lower() + "_tests"] == counts[status]
    cases = client.get(f"runs/{run_id}/tests")
    assert cases.status_code == 200
    rows = cases.json()
    assert rows["total"] == len(expected)
    assert sorted(
        (row["test_name"], row["status"], row["test_run_id"]) for row in rows["items"]
    ) == sorted((name, status, run_id) for name, status in expected.items())



def test_jenkins_upload_receipt_replay(project, run_upload, tmp_path):
    """A failed upstream suite can ingest successfully and replay to one run."""
    client, project_id, build = project
    report = tmp_path / "jenkins-results.xml"
    upstream = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", str(FIXTURES / "producer.py"),
            f"--junitxml={report}",
        ],
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        cwd=tmp_path,
        capture_output=True,
        timeout=60,
    )
    assert upstream.returncode == 1 and report.is_file()

    environment = {
        "JENKINS_URL": "https://jenkins.example.test/",
        "BUILD_URL": f"https://jenkins.example.test/job/pilot/{build}/",
        "GIT_URL": "https://git.example.test/pilot/checkout.git",
    }
    arguments = [
        str(report), "--project", project_id, "--build", build,
        "--commit", "a" * 40, "--environment", "pilot",
        "--format", "junit", "--no-ai", "--no-commit-range", "--no-run-context",
        "--wait", "--wait-timeout", "90", "--profile", build, "--output", "json",
        "--idempotency-key", f"jenkins:{project_id}:{build}",
    ]
    original = run_upload(arguments, ci_environment=environment)
    replay = run_upload(arguments, ci_environment=environment)
    assert original["state"] == replay["state"] == "succeeded"
    assert replay["task_id"] == original["task_id"]
    assert replay["run_id"] == original["run_id"]
    changed = arguments.copy()
    changed[changed.index("--commit") + 1] = "b" * 40
    run_upload(changed, ci_environment=environment, conflict=True)

    run_response = client.get(f'runs/{original["run_id"]}')
    assert run_response.status_code == 200
    run = run_response.json()
    assert run["project_id"] == project_id and run["build_number"] == build
    assert run["commit_hash"] == "a" * 40 and run["environment"] == "pilot"
    assert run["ci_provider"] == "jenkins" and run["ci_repo"] == "pilot/checkout"
    assert run["ci_run_url"] == environment["BUILD_URL"]
    assert (
        run["total_tests"], run["passed_tests"], run["failed_tests"], run["skipped_tests"],
    ) == (3, 1, 1, 1)
    listed = client.get("runs", params={"project_id": project_id})
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["items"]] == [original["run_id"]]

def test_revoked_jenkins_writer_preserves_accepted_receipt(project, role_client):
    """Revoking one project writer stops new work while a held, pending upload settles later."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from worker_barrier import WorkerBarrier

    barrier = WorkerBarrier.from_environment()
    if barrier is None:
        pytest.fail("BLOCKED: the orchestrator's worker barrier is unavailable", pytrace=False)
    owner, project_id, build = project
    admin, _ = role_client("ADMIN")
    identity = owner.get("auth/me")
    assert identity.status_code == 200
    created = admin.post(
        "keys",
        json={
            "name": build,
            "project_id": project_id,
            "target_user_id": identity.json()["id"],
            "expires_days": 1,
            "scopes": ["project:write"],
        },
    )
    assert created.status_code == 201
    credentials = created.json()
    key_path = "keys/" + credentials["id"]
    revoked = False
    # The acknowledged hold freezes this run's ingestion worker, so the accepted
    # upload cannot leave ``pending`` until the acknowledged release.
    barrier.hold()
    try:
        with httpx.Client(
            base_url=owner.base_url, timeout=30, transport=connecting_transport()
        ) as writer:
            writer.headers["X-API-Key"] = credentials["raw_key"]
            report = ("pytest-junit.xml", (FIXTURES / "pytest-junit.xml").read_bytes())
            data = {
                "project_id": project_id, "build_number": build,
                "format": "junit", "run_ai": "false", "ci_provider": "jenkins",
            }
            # The private network's name service can be slow for a while after
            # any container joins or leaves it. The API then answers 503 with
            # the reserved task ID because it could not confirm the queue write
            # in time. The supported recovery is the same keyed request, which
            # never reserves a second upload.
            keyed = {"Idempotency-Key": uuid.uuid4().hex}
            unconfirmed = set()
            deadline = time.monotonic() + 30
            while True:
                accepted = writer.post("ingest/file", data=data, files={"file": report}, headers=keyed)
                if accepted.status_code == 202:
                    break
                assert accepted.status_code == 503, (accepted.status_code, accepted.text[:200])
                assert "queue confirmation is unavailable" in accepted.json()["detail"]
                unconfirmed.add(accepted.headers["X-Upload-Task-ID"])
                assert time.monotonic() < deadline, "The held upload was never accepted"
                time.sleep(1)
            task = accepted.json()
            assert unconfirmed <= {task["task_id"]}
            receipt_path = f'ingest/uploads/{task["task_id"]}'
            before = owner.get(receipt_path)
            assert before.status_code == 200
            pending = before.json()
            assert (pending["state"], pending["payload_state"]) == ("pending", "ready")
            assert (pending["task_id"], pending["run_id"]) == (task["task_id"], task["run_id"])

            revocation = admin.delete(key_path)
            assert revocation.status_code == 204
            revoked = True
            refused = writer.post(
                "ingest/file", data={**data, "build_number": build + "-paused"},
                files={"file": report},
            )
            assert refused.status_code == 401
            assert writer.get(receipt_path).status_code == 401
            # Still pending after the revocation: the pause interrupted real work.
            after = owner.get(receipt_path)
            assert after.status_code == 200 and after.json() == pending
    finally:
        barrier.release()
        if not revoked:
            cleanup = admin.delete(key_path)
            assert cleanup.status_code in (204, 404)

    deadline = time.monotonic() + 90
    while True:
        status = owner.get(receipt_path)
        assert status.status_code == 200
        receipt = status.json()
        if receipt["state"] == "succeeded":
            break
        assert receipt["state"] in {"pending", "parsing", "ingesting"}
        assert time.monotonic() < deadline, "Accepted upload did not settle within 90 seconds"
        time.sleep(1)
    assert (receipt["task_id"], receipt["run_id"]) == (task["task_id"], task["run_id"])
    assert receipt["accepted_at"] == pending["accepted_at"]
    runs = owner.get("runs", params={"project_id": project_id})
    assert runs.status_code == 200
    assert [(run["id"], run["total_tests"]) for run in runs.json()["items"]] == [
        (task["run_id"], 3)
    ]
    # A second look at the settled receipt starts nothing and names the same run.
    assert owner.get(receipt_path).json()["run_id"] == task["run_id"]
