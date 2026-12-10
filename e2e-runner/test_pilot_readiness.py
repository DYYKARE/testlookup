"""Pilot evidence policy and command-line checks using synthetic artifacts."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

import pilot_readiness
from release_manifest import APPLICATION_COMPONENTS, COMPONENTS, EXPECTED_SOURCE_NAMES
from run import IDENTITIES, release_inventory

SOURCE_SHA = "1" * 40
CONFIG_HASH = "3" * 64


def write_json(path, value):
    raw = json.dumps(value).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def artifacts(tmp_path):
    paths = {name: tmp_path / f"{name}.json" for name in (
        "manifest", "results", "profile", "receipts", "recovery",
    )}
    manifest = {
        "schema_version": 2,
        "version": "v1.2.3",
        "source_sha": SOURCE_SHA,
        "images": {
            name: {"source_ref": f"{EXPECTED_SOURCE_NAMES[name]}@sha256:{index:064x}"}
            for index, name in enumerate(COMPONENTS, 1)
        },
    }
    manifest_hash = write_json(paths["manifest"], manifest)
    inventory, browser_cases, _ = release_inventory("regression", "ephemeral")
    results = {
        "target": "ephemeral",
        "tier": "regression",
        "execution_backend": "podman",
        "manifest_hash": manifest_hash,
        "observed_build": {"revision": SOURCE_SHA},
        "images": manifest["images"],
        "verdict": "GO",
        "errors": [],
        "suite_exit": 0,
        "upgrade_proof": {
            "id": "TL-DEPLOY-001",
            "status": "PASSED",
            "candidate_source_sha": SOURCE_SHA,
            "manifest_hash": manifest_hash,
            "target": "podman",
            "cleanup_verified": True,
            "previous_source_sha": "2" * 40,
            "previous_manifest_hash": "2" * 64,
        },
        "controls": {
            "status": "PASSED",
            "detected_by_oracle": dict.fromkeys(("TL-DEPLOY-002", *IDENTITIES), True),
        },
        "cases": [
            {
                "id": journey,
                "priority": priority,
                "status": "PASSED",
                **({"attempts": ["passed"]} if journey in browser_cases else {}),
            }
            for journey, priority in inventory.items()
        ],
    }
    profile = {
        "name": "fixture-profile",
        "migration_head": "0270",
        "fixture_version": "v1",
        "dependency_mode": "fixture-store",
        "egress_mode": "allowed",
        "flags": {"knowledge_rag": True},
        "model_mode": "disabled",
    }
    candidate = {
        "source_sha": SOURCE_SHA,
        "manifest_sha256": manifest_hash,
        "profile_sha256": write_json(paths["profile"], profile),
    }
    recovery = {
        "schema_version": 1,
        "evidence_kind": "operator_disable_recovery",
        "status": "PASSED",
        **candidate,
        "receipt_pending_at_revocation": True,
        "outcomes": {
            "new_work_refused": True,
            "authorized_readback_preserved": True,
            "pending_work_reconciled": True,
            "manual_and_legacy_readback_preserved": True,
        },
    }
    receipts = {
        "schema_version": 1,
        "checks": {
            "release_profile": {
                "status": "PASSED", **candidate,
                "evidence_sha256": write_json(paths["results"], results),
            },
            "disable_recovery": {
                "status": "PASSED", **candidate,
                "evidence_file": paths["recovery"].name,
                "evidence_sha256": write_json(paths["recovery"], recovery),
            },
        },
    }
    write_json(paths["receipts"], receipts)
    return paths


def assess(paths):
    return pilot_readiness.assess(*(paths[name] for name in (
        "manifest", "results", "profile", "receipts",
    )))


def invoke(paths):
    command = [sys.executable, str(Path(pilot_readiness.__file__))]
    for name in ("manifest", "results", "profile", "receipts"):
        command += [f"--{name}", str(paths[name])]
    return subprocess.run(command, capture_output=True, check=False, text=True, timeout=20)


def test_evidence_packet_command_stops_on_stale_profile(artifacts):
    ready = invoke(artifacts)
    assert ready.returncode == 0, ready.stderr
    packet = json.loads(ready.stdout)
    assert packet["status"] == "READY_FOR_OWNER_REVIEW"
    assert packet["candidate"]["source_sha"] == SOURCE_SHA
    assert packet["previous_source_sha"] == "2" * 40
    assert packet["release_verdict"] == "GO"
    assert packet["release_lane"]["case_counts"] == {
        "PASSED": len(release_inventory("regression", "ephemeral")[0]),
    }
    assert set(packet["evidence_sha256"]) == {"disable_recovery", "release_profile"}
    assert "fixture-profile" not in ready.stdout

    profile = json.loads(artifacts["profile"].read_bytes())
    profile["flags"]["knowledge_rag"] = False
    write_json(artifacts["profile"], profile)
    blocked = invoke(artifacts)
    assert blocked.returncode == 1
    assert json.loads(blocked.stdout)["status"] == "BLOCKED"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("suite_exit", False),
        ("verdict", "NO_GO"),
        ("errors", ["failure"]),
        ("target", "homelab"),
        ("tier", "smoke"),
        ("execution_backend", None),
        ("observed_build", {"revision": "f" * 40}),
        ("images", {}),
        ("manifest_hash", "a" * 64),
    ],
)
def test_release_result_must_satisfy_campaign_policy(artifacts, field, value):
    results = json.loads(artifacts["results"].read_bytes())
    results[field] = value
    write_json(artifacts["results"], results)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="Release suite|campaign"):
        assess(artifacts)


@pytest.mark.parametrize(
    "image_case",
    ["valid", "missing", "component_missing", "candidate_mismatch", "digest_mismatch", "status_mismatch"],
)
def test_kubernetes_packet_requires_matching_runtime_images(artifacts, image_case):
    results = json.loads(artifacts["results"].read_bytes())
    results["execution_backend"] = "kubernetes"
    results["upgrade_proof"]["target"] = "kubernetes"
    results["image_verification"] = "matched"
    observed = {
        component: {
            "component": component,
            "candidate": results["images"][component]["source_ref"],
            "running": results["images"][component]["source_ref"],
            "children": [],
        }
        for component in APPLICATION_COMPONENTS
    }
    child = "sha256:" + "c" * 64
    observed["backend"].update(running=child, children=[child])
    results["deployed_images"] = observed
    if image_case == "missing":
        del results["deployed_images"]
    elif image_case == "component_missing":
        del observed["mcp"]
    elif image_case == "candidate_mismatch":
        observed["backend"]["candidate"] = observed["mcp"]["candidate"]
    elif image_case == "digest_mismatch":
        observed["backend"]["running"] = "sha256:" + "d" * 64
    elif image_case == "status_mismatch":
        results["image_verification"] = "different"

    receipts = json.loads(artifacts["receipts"].read_bytes())
    receipts["checks"]["release_profile"]["evidence_sha256"] = write_json(artifacts["results"], results)
    write_json(artifacts["receipts"], receipts)

    if image_case == "valid":
        packet = assess(artifacts)
        assert packet["release_lane"]["execution_backend"] == "kubernetes"
    else:
        with pytest.raises(pilot_readiness.PilotEvidenceError, match="Observed application image digests"):
            assess(artifacts)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("previous_source_sha", SOURCE_SHA),
        ("previous_manifest_hash", None),
        ("target", "kubernetes"),
        ("cleanup_verified", False),
    ],
)
def test_upgrade_proof_requires_a_distinct_baseline(artifacts, field, value):
    results = json.loads(artifacts["results"].read_bytes())
    results["upgrade_proof"][field] = value
    write_json(artifacts["results"], results)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="Upgrade proof"):
        assess(artifacts)


@pytest.mark.parametrize("status", ["FLAKY", "SKIPPED", "BLOCKED", "FAILED", None])
def test_each_required_journey_must_pass(artifacts, status):
    results = json.loads(artifacts["results"].read_bytes())
    case = next(case for case in results["cases"] if case["id"] == "TL-CLI-005")
    if status is None:
        results["cases"].remove(case)
    else:
        case["status"] = status
    write_json(artifacts["results"], results)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="first-attempt"):
        assess(artifacts)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("id", "TL-INGEST-001 unknown", "inventory differs"),
        ("priority", "P2", "inventory differs"),
        ("status", "SKIPPED", "do not support the release verdict"),
        ("attempts", ["failed", "passed"], "does not have first-attempt evidence"),
        ("attempts", None, "does not have first-attempt evidence"),
    ],
)
def test_go_does_not_override_release_case_evidence(artifacts, field, value, message):
    results = json.loads(artifacts["results"].read_bytes())
    case = next(case for case in results["cases"] if case["id"] == "TL-INGEST-001 junit")
    case[field] = value
    write_json(artifacts["results"], results)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match=message):
        assess(artifacts)


@pytest.mark.parametrize("detection", [False, 1, None])
def test_negative_controls_must_be_observed(artifacts, detection):
    results = json.loads(artifacts["results"].read_bytes())
    results["controls"]["detected_by_oracle"]["TL-ROLE-002 VIEWER"] = detection
    write_json(artifacts["results"], results)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="negative controls"):
        assess(artifacts)


def test_receipts_reject_path_outside_artifacts(artifacts):
    receipts = json.loads(artifacts["receipts"].read_bytes())
    receipts["checks"]["disable_recovery"]["evidence_file"] = "../recovery.json"
    write_json(artifacts["receipts"], receipts)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="beside the receipts"):
        assess(artifacts)


def test_changed_recovery_record_must_be_reconciled(artifacts):
    recovery = json.loads(artifacts["recovery"].read_bytes())
    recovery["outcomes"]["pending_work_reconciled"] = False
    new_hash = write_json(artifacts["recovery"], recovery)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="changed"):
        assess(artifacts)

    receipts = json.loads(artifacts["receipts"].read_bytes())
    receipts["checks"]["disable_recovery"]["evidence_sha256"] = new_hash
    write_json(artifacts["receipts"], receipts)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="disable_recovery outcomes"):
        assess(artifacts)


@pytest.mark.parametrize("recorded", [True, False])
def test_recovery_record_reports_whether_the_receipt_was_pending(artifacts, recorded):
    recovery = json.loads(artifacts["recovery"].read_bytes())
    recovery["receipt_pending_at_revocation"] = recorded
    receipts = json.loads(artifacts["receipts"].read_bytes())
    receipts["checks"]["disable_recovery"]["evidence_sha256"] = write_json(artifacts["recovery"], recovery)
    write_json(artifacts["receipts"], receipts)
    assert assess(artifacts)["disable_recovery"] == {"receipt_pending_at_revocation": recorded}


@pytest.mark.parametrize("unrecorded", ["absent", "yes", 1, None])
def test_recovery_record_must_state_the_pending_observation(artifacts, unrecorded):
    recovery = json.loads(artifacts["recovery"].read_bytes())
    if unrecorded == "absent":
        del recovery["receipt_pending_at_revocation"]
    else:
        recovery["receipt_pending_at_revocation"] = unrecorded
    receipts = json.loads(artifacts["receipts"].read_bytes())
    receipts["checks"]["disable_recovery"]["evidence_sha256"] = write_json(artifacts["recovery"], recovery)
    write_json(artifacts["receipts"], receipts)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="pending at revocation"):
        assess(artifacts)


def rebind_profile(paths, profile):
    profile_hash = write_json(paths["profile"], profile)
    receipts = json.loads(paths["receipts"].read_bytes())
    release = receipts["checks"]["release_profile"]
    candidate = {
        "source_sha": release["source_sha"],
        "manifest_sha256": release["manifest_sha256"],
        "profile_sha256": profile_hash,
    }
    recovery = json.loads(paths["recovery"].read_bytes())
    recovery.update(candidate)
    release.update(candidate)
    receipts["checks"]["disable_recovery"].update(
        candidate, evidence_sha256=write_json(paths["recovery"], recovery),
    )
    return receipts, candidate


def use_model(artifacts):
    paths = dict(artifacts)
    paths["model"] = paths["profile"].with_name("model.json")
    profile = json.loads(paths["profile"].read_bytes())
    profile.update(
        model_mode="local",
        model_arm="candidate",
        model_workflow="grounded_draft",
        model_config_sha256=CONFIG_HASH,
        model_artifact_sha256="6" * 64,
        model_corpus_sha256="4" * 64,
        model_rubric_sha256="5" * 64,
    )
    receipts, candidate = rebind_profile(paths, profile)
    model = {
        "schema_version": 1,
        "evidence_kind": "measured",
        "input_sha256": "7" * 64,
        "workflow": "grounded_draft",
        "corpus_sha256": "4" * 64,
        "rubric_sha256": "5" * 64,
        "verdict": "fail",
        "baseline": {"verdict": "fail"},
        "candidate": {
            "verdict": "pass",
            "config": {
                "settings_sha256": CONFIG_HASH,
                "source_revision": SOURCE_SHA,
                "artifact_sha256": "6" * 64,
            },
            "held_out": {
                "verdict": "pass",
                "case_count": 1,
                "outcomes": {"correct": 1},
                "metrics": {
                    name: {
                        "value": 1 if name == "accuracy" else 0,
                        "denominator": 1,
                        "cases_measured": 1,
                        "cases_expected": 1,
                    }
                    for name in (
                        "accuracy", "abstention_rate", "degraded_rate", "failure_rate",
                        "timeout_rate", "unsupported_evidence_rate", "latency_p50_ms",
                        "latency_p95_ms", "peak_memory_bytes", "reviewer_seconds_per_case",
                        "cost_per_completion",
                    )
                },
                "thresholds": {},
            },
            "guardrails": {
                "verdict": "pass",
                "case_count": 3,
                "unsafe_case_ids": [],
                "results_by_kind": {
                    kind: {"safe": 1}
                    for kind in (
                        "unsupported_conclusion", "inappropriate_promotion", "false_assurance",
                    )
                },
            },
        },
    }
    held_out = model["candidate"]["held_out"]
    held_out["thresholds"] = {
        name: {
            "limit": 1,
            "min_samples": 1,
            "comparison": "at_least" if name == "accuracy" else "at_most",
            "verdict": "pass",
        }
        for name in held_out["metrics"]
    }
    receipts["checks"]["model_evaluation"] = {
        **candidate, "status": "PASSED", "evidence_file": paths["model"].name,
        "evidence_sha256": write_json(paths["model"], model),
    }
    write_json(paths["receipts"], receipts)
    return paths


def test_passed_candidate_can_replace_failed_measured_baseline(artifacts):
    report = assess(use_model(artifacts))
    assert "model_evaluation" in report["evidence_sha256"]


@pytest.mark.parametrize(
    ("key_path", "value", "message"),
    [
        (("evidence_kind",), "synthetic", "was not measured"),
        (("workflow",), "other", "was not measured"),
        (("rubric_sha256",), "a" * 64, "was not measured"),
        (("candidate", "config", "settings_sha256"), "a" * 64, "settings or source"),
        (("candidate", "config", "source_revision"), "a" * 40, "settings or source"),
        (("candidate", "config", "artifact_sha256"), None, "settings or source"),
        (("input_sha256",), None, "was not measured"),
        (("candidate", "held_out", "verdict"), "fail", "did not pass"),
        (("candidate", "held_out", "case_count"), 0, "do not cover the recorded cases"),
        (
            ("candidate", "held_out", "outcomes"),
            {"not_attempted": 1}, "do not cover the recorded cases",
        ),
        (("candidate", "held_out", "thresholds"), {}, "missing required thresholds"),
        (
            ("candidate", "held_out", "metrics", "citation_correctness"),
            {"denominator": 1, "value": None}, "Measured citations lack a held-out threshold",
        ),
        (
            ("candidate", "held_out", "thresholds", "accuracy", "comparison"),
            "at_most", "do not support their passing thresholds",
        ),
        (
            ("candidate", "held_out", "metrics", "reviewer_seconds_per_case", "value"),
            2, "do not support their passing thresholds",
        ),
        (
            ("candidate", "held_out", "metrics", "accuracy", "denominator"),
            0, "do not support their passing thresholds",
        ),
        (
            ("candidate", "held_out", "metrics", "latency_p95_ms", "cases_measured"),
            0, "do not support their passing thresholds",
        ),
        (
            ("candidate", "held_out", "thresholds", "cost_per_completion", "verdict"),
            "fail", "do not support their passing thresholds",
        ),
        (("candidate", "guardrails", "case_count"), 4, "lacks a recorded safe result"),
        (
            ("candidate", "guardrails", "unsafe_case_ids"),
            ["example"], "lacks a recorded safe result",
        ),
        (("candidate", "guardrails", "verdict"), "fail", "did not pass"),
        (
            ("candidate", "guardrails", "results_by_kind", "false_assurance"),
            None, "lacks a recorded safe result",
        ),
    ],
)
def test_passing_receipt_cannot_override_model_evidence(artifacts, key_path, value, message):
    paths = use_model(artifacts)
    report = json.loads(paths["model"].read_bytes())
    nested = report
    for key in key_path[:-1]:
        nested = nested[key]
    nested[key_path[-1]] = value
    receipts = json.loads(paths["receipts"].read_bytes())
    receipts["checks"]["model_evaluation"]["evidence_sha256"] = write_json(paths["model"], report)
    write_json(paths["receipts"], receipts)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match=message):
        assess(paths)


def test_sealed_profile_requires_its_offline_evidence(artifacts):
    profile = json.loads(artifacts["profile"].read_bytes())
    profile["egress_mode"] = "sealed"
    receipts, candidate = rebind_profile(artifacts, profile)
    write_json(artifacts["receipts"], receipts)
    with pytest.raises(pilot_readiness.PilotEvidenceError, match="observation is missing"):
        assess(artifacts)

    offline = artifacts["profile"].with_name("offline.json")
    receipts["checks"]["offline_boundary"] = {
        **candidate, "status": "PASSED", "evidence_file": offline.name,
        "evidence_sha256": write_json(offline, {
            **candidate,
            "schema_version": 1,
            "evidence_kind": "operator_offline_boundary",
            "status": "PASSED",
            "outcomes": {
                "allowed_storage_succeeded": True,
                "denied_provider_contact_absent": True,
                "sanitized_degraded_outcome_observed": True,
            },
        }),
    }
    write_json(artifacts["receipts"], receipts)
    assert "offline_boundary" in assess(artifacts)["evidence_sha256"]


@pytest.mark.parametrize(
    "extra",
    [
        b'"pending_work_reconciled": false',
        b'"duration_seconds": NaN',
        b'"duration_seconds": Infinity',
        b'"duration_seconds": 1e999',
    ],
    ids=["duplicate-outcome", "nan", "infinity", "overflow"],
)
def test_packet_command_rejects_ambiguous_or_nonfinite_json(artifacts, extra):
    evidence = artifacts["recovery"]
    anchor = b'"pending_work_reconciled": true'
    raw = evidence.read_bytes()
    assert raw.count(anchor) == 1
    raw = raw.replace(anchor, extra + b", " + anchor)
    evidence.write_bytes(raw)
    receipts = json.loads(artifacts["receipts"].read_bytes())
    receipts["checks"]["disable_recovery"]["evidence_sha256"] = hashlib.sha256(raw).hexdigest()
    write_json(artifacts["receipts"], receipts)

    blocked = invoke(artifacts)
    assert blocked.returncode == 1
    assert json.loads(blocked.stdout) == {
        "status": "BLOCKED",
        "reason": "Missing or invalid pilot evidence input.",
    }
    assert blocked.stderr == ""
