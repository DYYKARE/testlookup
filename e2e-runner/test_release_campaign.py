"""Exercise campaign sequencing without starting containers or downloading builds."""

import hashlib
import json
import subprocess
import sys

import pytest

import release_campaign
from release_manifest import COMPONENTS, EXPECTED_SOURCE_NAMES


@pytest.mark.parametrize(
    "resolver, operator, suite", [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)]
)
def test_ordinary_suite_and_evidence_merge_always_run(
    tmp_path, monkeypatch, resolver, operator, suite
):
    calls = []
    merged = []
    monkeypatch.setenv("GH_TOKEN", "synthetic")

    def tool(name, *args, env):
        calls.append(name)
        if name == "launch.py":
            assert "--defer-upgrade" in args and "GH_TOKEN" not in env
            return suite
        assert env["GH_TOKEN"] == "synthetic"
        return resolver if name == "upgrade_baseline.py" else operator

    def merge(out, upgrade, candidate, baseline, platform, suite_exit, upgrade_exit):
        assert platform == "podman" and upgrade.parent.parent == baseline.parent
        merged.append((suite_exit, upgrade_exit, baseline.parent))
        return int(bool(suite_exit or upgrade_exit))

    monkeypatch.setattr(release_campaign, "run_tool", tool)
    monkeypatch.setattr(release_campaign, "merge", merge)
    code = release_campaign.campaign(
        tmp_path / "manifest", "regression", tmp_path / "out", "example/project"
    )
    expected = (
        ["upgrade_baseline.py"] + ([] if resolver else ["upgrade.py"]) + ["launch.py"]
    )
    assert calls == expected
    assert code == int(bool(resolver or operator or suite))
    assert merged[0][:2] == (suite, resolver or operator)
    assert not merged[0][2].exists()


def test_smoke_uses_existing_suite_without_operator_or_github_credentials(
    tmp_path, monkeypatch
):
    def smoke(name, *args, env):
        assert name == "launch.py" and "--defer-upgrade" not in args
        assert "GH_TOKEN" not in env
        return 1

    monkeypatch.setattr(release_campaign, "run_tool", smoke)
    assert (
        release_campaign.campaign(
            tmp_path / "manifest", "smoke", tmp_path / "out", "example/project"
        )
        == 1
    )


def test_prior_report_directory_is_preserved(tmp_path):
    with pytest.raises(ValueError, match="fresh directory"):
        release_campaign.campaign(
            tmp_path / "manifest", "full", tmp_path, "example/project"
        )


@pytest.fixture
def manifest(tmp_path):
    path = tmp_path / "release-manifest.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "version": "v1.2.3",
                "source_sha": "a" * 40,
                "images": {
                    name: {
                        "source_ref": f"{EXPECTED_SOURCE_NAMES[name]}@sha256:{index:064x}"
                    }
                    for index, name in enumerate(COMPONENTS, 1)
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def write_report(manifest, requested_tier, directory, **changes):
    directory.mkdir(parents=True)
    body = manifest.read_bytes()
    candidate = json.loads(body)
    report = {
        "target": "ephemeral",
        "execution_backend": "podman",
        "verdict": "GO",
        "tier": requested_tier,
        "manifest_hash": hashlib.sha256(body).hexdigest(),
        "observed_build": {"revision": candidate["source_sha"]},
        "images": candidate["images"],
        "cases": [{"id": "TL-DEPLOY-001", "priority": "P0", "status": "PASSED"}],
        "errors": [],
    }
    report.update(changes)
    (directory / "results.json").write_text(json.dumps(report), encoding="utf-8")


def read_iterations(out):
    return json.loads((out / "iterations.json").read_bytes())


def test_repeat_uses_separate_campaigns_with_pinned_manifest(
    tmp_path, monkeypatch, manifest
):
    out = tmp_path / "reports"
    expected = manifest.read_bytes()
    calls = []

    def campaign(pinned, tier, directory, repository):
        prior = read_iterations(out)
        assert prior["verdict"] == "IN_PROGRESS"
        assert len(prior["iterations"]) == len(calls)
        assert pinned.read_bytes() == expected and pinned != manifest
        assert repository == "example/project"
        write_report(pinned, tier, directory)
        manifest.write_text("modified after the campaign began", encoding="utf-8")
        calls.append(directory)
        return 0

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    assert (
        release_campaign.repeated_campaign(
            manifest, "regression", out, "example/project", 2
        )
        == 0
    )
    assert calls == [out / "iterations" / name for name in ("run-01", "run-02")]
    report = read_iterations(out)
    assert report["manifest_hash"] == hashlib.sha256(expected).hexdigest()
    assert report["requested_iterations"] == 2
    assert report["verdict"] == "GO"
    assert [row["status"] for row in report["iterations"]] == ["PASSED", "PASSED"]
    assert all((directory / "results.json").is_file() for directory in calls)
    assert not (out / "results.json").exists()
    assert "**GO**" in (out / "summary.md").read_text(encoding="utf-8")


def test_repeat_keeps_first_failed_result_and_continues(
    tmp_path, monkeypatch, manifest
):
    out = tmp_path / "reports"

    def campaign(pinned, tier, directory, _):
        if directory.name == "run-01":
            write_report(pinned, tier, directory, verdict="NO_GO")
            return 1
        if directory.name == "run-02":
            return 0
        write_report(pinned, tier, directory)
        return 0

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    assert (
        release_campaign.repeated_campaign(
            manifest, "regression", out, "example/project", 3
        )
        == 1
    )
    report = read_iterations(out)
    assert report["verdict"] == "NO_GO"
    assert [
        (row["exit_code"], row["verdict"], row["status"])
        for row in report["iterations"]
    ] == [
        (1, "NO_GO", "FAILED"),
        (0, None, "BLOCKED"),
        (0, "GO", "PASSED"),
    ]
    assert (out / "iterations" / "run-01" / "results.json").is_file()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"tier": "regression"}, "target or tier"),
        ({"execution_backend": "docker"}, "target or tier"),
        ({"manifest_hash": "wrong"}, "different manifest"),
        ({"observed_build": {"revision": "b" * 40}}, "build revision"),
        ({"images": {}}, "image identities"),
        ({"cases": []}, "outcome fields"),
    ],
)
def test_repeat_rejects_mismatched_evidence(
    tmp_path, monkeypatch, manifest, changes, reason
):
    out = tmp_path / "reports"

    def campaign(pinned, tier, directory, _):
        write_report(
            pinned, tier, directory, **(changes if directory.name == "run-01" else {})
        )
        return 0

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    assert (
        release_campaign.repeated_campaign(manifest, "full", out, "example/project", 2)
        == 1
    )
    first, second = read_iterations(out)["iterations"]
    assert first["verdict"] == "GO" and first["status"] == "BLOCKED"
    assert reason in first["reason"]
    assert second["status"] == "PASSED"


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (OSError("private detail"), None),
        (subprocess.CalledProcessError(9, "private command"), 9),
    ],
)
def test_repeat_retains_sanitized_operational_failure(
    tmp_path, monkeypatch, manifest, error, exit_code
):
    out = tmp_path / "reports"

    def campaign(pinned, tier, directory, _):
        if directory.name == "run-01":
            raise error
        write_report(pinned, tier, directory)
        return 0

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    assert (
        release_campaign.repeated_campaign(manifest, "full", out, "example/project", 2)
        == 1
    )
    first, second = read_iterations(out)["iterations"]
    assert first["exit_code"] == exit_code and first["status"] == "BLOCKED"
    assert second["status"] == "PASSED"
    assert "private" not in (out / "iterations.json").read_text(encoding="utf-8")
    assert "private" not in (out / "summary.md").read_text(encoding="utf-8")


def test_repeat_continues_after_malformed_runner_output(
    tmp_path, monkeypatch, manifest
):
    out = tmp_path / "reports"

    def campaign(pinned, tier, directory, _):
        if directory.name == "run-01":
            directory.mkdir(parents=True)
            report_file = directory / "results.json"
            report_file.write_bytes(b"{unfinished")
            json.loads(report_file.read_bytes())
        write_report(pinned, tier, directory)
        return 0

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    assert (
        release_campaign.repeated_campaign(
            manifest, "regression", out, "example/project", 2
        )
        == 1
    )
    first, second = read_iterations(out)["iterations"]
    assert first["status"] == "BLOCKED" and "could not be read" in first["reason"]
    assert second["status"] == "PASSED"
    assert (
        out / "iterations" / "run-01" / "results.json"
    ).read_bytes() == b"{unfinished"


def test_repeat_preserves_partial_summary_on_interrupt(tmp_path, monkeypatch, manifest):
    out = tmp_path / "reports"

    def campaign(pinned, tier, directory, _):
        if directory.name == "run-02":
            raise KeyboardInterrupt
        write_report(pinned, tier, directory)
        return 0

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    with pytest.raises(KeyboardInterrupt):
        release_campaign.repeated_campaign(manifest, "full", out, "example/project", 3)
    report = read_iterations(out)
    assert report["verdict"] == "IN_PROGRESS"
    assert report["requested_iterations"] == 3
    assert [row["status"] for row in report["iterations"]] == ["PASSED"]


def test_repeat_keeps_smoke_ineligible_for_go(tmp_path, monkeypatch, manifest):
    out = tmp_path / "reports"

    def campaign(pinned, tier, directory, _):
        write_report(
            pinned, tier, directory, verdict="NO_GO", selected_cases_passed=True
        )
        return 1

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    assert (
        release_campaign.repeated_campaign(manifest, "smoke", out, "example/project", 2)
        == 1
    )
    report = read_iterations(out)
    assert report["tier"] == "smoke" and report["verdict"] == "NO_GO"
    assert all(
        row["exit_code"] == 1 and row["verdict"] == "NO_GO"
        for row in report["iterations"]
    )


@pytest.mark.parametrize("repeat", [[], ["--repeat", "1"]])
def test_cli_default_still_runs_single_campaign(
    tmp_path, monkeypatch, manifest, repeat
):
    out = tmp_path / "reports"

    def campaign(source, tier, destination, repository):
        assert (source, tier, destination) == (manifest, "regression", out)
        return 3

    monkeypatch.setattr(release_campaign, "campaign", campaign)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release_campaign.py",
            "--manifest",
            str(manifest),
            "--out",
            str(out),
            *repeat,
        ],
    )
    assert release_campaign.main() == 3
