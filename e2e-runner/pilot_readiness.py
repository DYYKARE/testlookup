"""Check that pilot decision inputs refer to the same verified candidate and profile."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import sys

from policy import evaluate
from run import IDENTITIES, deployment_images_match, release_inventory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "release"))
from release_manifest import SCHEMA_VERSION, require_schema_version, validate_manifest  # noqa: E402

REQUIRED_JOURNEYS = (
    "TL-AI-002", "TL-CLI-004", "TL-CLI-005", "TL-DEPLOY-001",
    "TL-GATE-003", "TL-TCM-001", "TL-TCM-002", "TL-TCM-003",
)
OFFLINE_OUTCOMES = (
    "allowed_storage_succeeded",
    "denied_provider_contact_absent",
    "sanitized_degraded_outcome_observed",
)
RECOVERY_OUTCOMES = (
    "new_work_refused",
    "authorized_readback_preserved",
    "pending_work_reconciled",
    "manual_and_legacy_readback_preserved",
)
PENDING_AT_REVOCATION = "receipt_pending_at_revocation"
MODEL_GUARDRAILS = ("unsupported_conclusion", "inappropriate_promotion", "false_assurance")
# The measured evaluator reports limits for these metrics on every selected arm.
MODEL_THRESHOLDS = {
    "accuracy", "abstention_rate", "degraded_rate", "failure_rate", "timeout_rate",
    "unsupported_evidence_rate", "latency_p50_ms", "latency_p95_ms", "peak_memory_bytes",
    "reviewer_seconds_per_case", "cost_per_completion",
}
MODEL_MINIMUM_METRICS = {"accuracy", "citation_correctness"}
SHA = re.compile(r"[a-f0-9]{40}")
EXECUTION_BACKENDS = ("podman", "kubernetes")
DIGEST = re.compile(r"[a-f0-9]{64}")
FILENAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\.json")
MAX_BYTES = 16 * 1024 * 1024


class PilotEvidenceError(ValueError):
    """A public reason that does not contain the operator's input data."""


def require(condition, message):
    if not condition:
        raise PilotEvidenceError(message)


def read_bytes(path):
    with path.open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, "An evidence file exceeds the size limit.")
    return raw


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def unique_json_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON object key")
    return value


def reject_json_constant(_constant):
    raise ValueError("Non-finite JSON number")


def finite_json_float(number):
    value = float(number)
    if not math.isfinite(value):
        reject_json_constant(number)
    return value


def read_json(path):
    raw = read_bytes(path)
    value = json.loads(
        raw, object_pairs_hook=unique_json_object,
        parse_constant=reject_json_constant, parse_float=finite_json_float,
    )
    require(isinstance(value, dict), "Pilot evidence JSON must be an object.")
    return value, sha256(raw)


def check_release(results, manifest, manifest_hash):
    source_sha = manifest["source_sha"]
    build = results.get("observed_build")
    require(
        results.get("target") == "ephemeral"
        and results.get("tier") in ("regression", "full")
        and results.get("execution_backend") in EXECUTION_BACKENDS
        and results.get("manifest_hash") == manifest_hash
        and isinstance(build, dict)
        and build.get("revision") == source_sha
        and results.get("images") == manifest["images"],
        "Release suite evidence does not match the verified candidate and disposable tier.",
    )
    require(
        results.get("verdict") == "GO"
        and results.get("errors") == []
        and type(results.get("suite_exit")) is int
        and results["suite_exit"] == 0,
        "The existing release campaign has not recorded a successful GO.",
    )
    if (
        results["execution_backend"] == "kubernetes"
        or "image_verification" in results
        or "deployed_images" in results
    ):
        require(
            results.get("image_verification") == "matched"
            and deployment_images_match(results.get("deployed_images"), manifest),
            "Observed application image digests do not match the verified candidate.",
        )
    upgrade = results.get("upgrade_proof")
    require(isinstance(upgrade, dict), "Verified upgrade and rollback proof is missing.")
    previous = upgrade.get("previous_source_sha")
    previous_hash = upgrade.get("previous_manifest_hash")
    require(
        upgrade.get("id") == "TL-DEPLOY-001"
        and upgrade.get("status") == "PASSED"
        and upgrade.get("candidate_source_sha") == source_sha
        and upgrade.get("manifest_hash") == manifest_hash
        and upgrade.get("target") == results.get("execution_backend")
        and upgrade.get("cleanup_verified") is True
        and isinstance(previous, str)
        and SHA.fullmatch(previous)
        and previous != source_sha
        and isinstance(previous_hash, str)
        and DIGEST.fullmatch(previous_hash)
        and previous_hash != manifest_hash,
        "Upgrade proof has a different build, platform or missing previous-build evidence.",
    )
    cases = results.get("cases")
    require(isinstance(cases, list), "The release journey inventory is missing.")
    require(
        all(isinstance(case, dict) and isinstance(case.get("id"), str) for case in cases),
        "A release journey record is malformed.",
    )
    by_id = {case["id"]: case.get("status") for case in cases}
    require(len(by_id) == len(cases), "The release journey inventory contains duplicates.")
    require(
        all(by_id.get(case_id) == "PASSED" for case_id in REQUIRED_JOURNEYS),
        "A required pilot journey lacks a recorded first-attempt pass.",
    )
    inventory, browser_cases, _ = release_inventory(results["tier"], results["target"])
    require(
        {case["id"]: case.get("priority") for case in cases} == inventory
        and all(case.get("status") in ("PASSED", "FAILED", "FLAKY", "SKIPPED", "BLOCKED") for case in cases),
        "The release journey inventory differs from the candidate's required cases.",
    )
    require(
        evaluate(cases, results["errors"], results["tier"])[0] == results["verdict"],
        "Recorded journey outcomes do not support the release verdict.",
    )
    require(
        all(
            case.get("attempts") == ["passed"]
            for case in cases
            if case["id"] in browser_cases and case["status"] == "PASSED"
        ),
        "A passing browser journey does not have first-attempt evidence.",
    )
    controls = results.get("controls")
    detected = controls.get("detected_by_oracle") if isinstance(controls, dict) else None
    require(
        isinstance(detected, dict)
        and controls.get("status") == "PASSED"
        and set(detected) == {"TL-DEPLOY-002", *IDENTITIES}
        and all(outcome is True for outcome in detected.values()),
        "Disposable build and role negative controls lack recorded proof.",
    )
    return previous, previous_hash


def check_profile(profile):
    model_mode = profile.get("model_mode")
    flags = profile.get("flags")
    require(
        all(
            isinstance(profile.get(field), str) and profile[field].strip()
            for field in ("name", "migration_head", "fixture_version", "dependency_mode")
        )
        and isinstance(flags, dict)
        and all(key.strip() and isinstance(value, bool) for key, value in flags.items())
        and profile.get("egress_mode") in ("sealed", "allowed")
        and model_mode in ("disabled", "local", "hosted")
        and (profile["egress_mode"] != "sealed" or model_mode != "hosted"),
        "The deployment profile must identify its fixtures, migration, flags and dependency modes.",
    )
    if model_mode != "disabled":
        require(
            profile.get("model_arm") in ("baseline", "candidate")
            and isinstance(profile.get("model_workflow"), str)
            and profile["model_workflow"].strip()
            and all(
                isinstance(profile.get(key), str) and DIGEST.fullmatch(profile[key])
                for key in (
                    "model_config_sha256", "model_corpus_sha256", "model_rubric_sha256",
                )
            )
            and (
                model_mode != "local"
                or (isinstance(profile.get("model_artifact_sha256"), str)
                    and DIGEST.fullmatch(profile["model_artifact_sha256"]))
            ),
            "An enabled model requires its selected arm, workflow, configuration, corpus and rubric.",
        )
    return model_mode


def check_operator_observations(evidence, candidate, kind, expected_outcomes):
    outcomes = evidence.get("outcomes")
    require(
        type(evidence.get("schema_version")) is int
        and evidence["schema_version"] == 1
        and evidence.get("evidence_kind") == f"operator_{kind}"
        and evidence.get("status") == "PASSED"
        and all(evidence.get(key) == value for key, value in candidate.items())
        and isinstance(outcomes, dict)
        and all(outcomes.get(key) is True for key in expected_outcomes),
        f"The operator's {kind} outcomes are missing, mismatched or unresolved.",
    )
    if kind == "disable_recovery":
        # A receipt that had already settled is weaker evidence of recovery.
        # Either answer is accepted, but the operator must have recorded one.
        require(
            type(evidence.get(PENDING_AT_REVOCATION)) is bool,
            "The disable_recovery record does not say whether the receipt was pending at revocation.",
        )


def threshold_passes(metric, threshold, *, minimum, case_count):
    if not isinstance(metric, dict) or not isinstance(threshold, dict):
        return False
    value, limit = metric.get("value"), threshold.get("limit")
    denominator, min_samples = metric.get("denominator"), threshold.get("min_samples")
    measured, expected = metric.get("cases_measured"), metric.get("cases_expected")
    return (
        type(value) in (int, float)
        and type(limit) in (int, float)
        and value >= 0
        and limit >= 0
        and type(denominator) is int
        and type(min_samples) is int
        and denominator >= min_samples > 0
        and type(measured) is int
        and type(expected) is int
        and 0 < measured == expected <= case_count
        and threshold.get("verdict") == "pass"
        and threshold.get("comparison") == ("at_least" if minimum else "at_most")
        and (value >= limit if minimum else value <= limit)
    )


def check_held_out(held_out):
    case_count = held_out.get("case_count")
    outcomes = held_out.get("outcomes")
    require(
        type(case_count) is int
        and case_count > 0
        and isinstance(outcomes, dict)
        and all(type(count) is int and count > 0 for count in outcomes.values())
        and sum(outcomes.values()) == case_count
        and "not_attempted" not in outcomes,
        "The held-out outcomes do not cover the recorded cases.",
    )

    metrics = held_out.get("metrics")
    thresholds = held_out.get("thresholds")
    require(
        isinstance(metrics, dict)
        and isinstance(thresholds, dict)
        and MODEL_THRESHOLDS <= thresholds.keys(),
        "The measured held-out report is missing required thresholds.",
    )
    citation_metric = metrics.get("citation_correctness")
    if isinstance(citation_metric, dict) and (
        citation_metric.get("value") is not None or citation_metric.get("denominator", 0) != 0
    ):
        require("citation_correctness" in thresholds, "Measured citations lack a held-out threshold.")
    require(
        all(
            threshold_passes(
                metrics.get(name), threshold, minimum=name in MODEL_MINIMUM_METRICS,
                case_count=case_count,
            )
            for name, threshold in thresholds.items()
        ),
        "The recorded held-out measurements do not support their passing thresholds.",
    )


def check_model(evidence, candidate, profile):
    arm = evidence.get(profile["model_arm"])
    require(
        type(evidence.get("schema_version")) is int
        and evidence["schema_version"] == 1
        and evidence.get("evidence_kind") == "measured"
        and isinstance(evidence.get("input_sha256"), str)
        and DIGEST.fullmatch(evidence["input_sha256"])
        and evidence.get("workflow") == profile["model_workflow"]
        and evidence.get("corpus_sha256") == profile["model_corpus_sha256"]
        and evidence.get("rubric_sha256") == profile["model_rubric_sha256"]
        and isinstance(arm, dict),
        "The model evaluation was not measured for this workflow, corpus and rubric.",
    )
    config = arm.get("config")
    require(
        isinstance(config, dict)
        and config.get("source_revision") == candidate["source_sha"]
        and config.get("settings_sha256") == profile["model_config_sha256"]
        and (
            profile["model_mode"] != "local"
            or config.get("artifact_sha256") == profile["model_artifact_sha256"]
        ),
        "The selected model settings or source revision differ from the candidate profile.",
    )
    held_out = arm.get("held_out")
    guards = arm.get("guardrails")
    require(
        arm.get("verdict") == "pass"
        and isinstance(held_out, dict)
        and held_out.get("verdict") == "pass"
        and isinstance(guards, dict)
        and guards.get("verdict") == "pass",
        "The selected model did not pass held-out and serious-error checks.",
    )
    check_held_out(held_out)
    counts = guards.get("results_by_kind")
    require(
        isinstance(counts, dict)
        and set(counts) == set(MODEL_GUARDRAILS)
        and all(
            isinstance(rows, dict)
            and rows.keys() <= {"safe", "unsafe", "unreviewed"}
            and all(type(value) is int for value in rows.values())
            and rows.get("safe", 0) > 0
            and rows.get("unsafe", 0) == rows.get("unreviewed", 0) == 0
            for rows in counts.values()
        )
        and type(guards.get("case_count")) is int
        and guards["case_count"] == sum(rows["safe"] for rows in counts.values())
        and guards.get("unsafe_case_ids") == [],
        "The selected model lacks a recorded safe result for each serious-error check.",
    )


def check_receipts(path, candidate, results_hash, profile, model_mode):
    receipts, _ = read_json(path)
    required = {"release_profile", "disable_recovery"}
    if model_mode != "disabled":
        required.add("model_evaluation")
    if profile["egress_mode"] == "sealed":
        required.add("offline_boundary")
    require(
        type(receipts.get("schema_version")) is int
        and receipts["schema_version"] == 1
        and isinstance(receipts.get("checks"), dict),
        "Pilot receipts must use schema version 1.",
    )
    checks = receipts["checks"]
    require(required <= checks.keys(), "A required pilot observation is missing.")
    directory = path.resolve().parent
    hashes, observed = {}, {}
    for kind in sorted(required):
        receipt = checks[kind]
        require(
            isinstance(receipt, dict)
            and receipt.get("status") == "PASSED"
            and all(receipt.get(key) == value for key, value in candidate.items()),
            f"The {kind} observation did not pass on the exact candidate and profile.",
        )
        expected = receipt.get("evidence_sha256")
        require(
            isinstance(expected, str) and DIGEST.fullmatch(expected),
            f"The {kind} observation has no usable evidence digest.",
        )
        if kind == "release_profile":
            require(expected == results_hash, "The measured release profile names different suite results.")
        else:
            filename = receipt.get("evidence_file")
            require(
                isinstance(filename, str) and FILENAME.fullmatch(filename),
                f"The {kind} evidence must be a JSON file beside the receipts.",
            )
            evidence = (directory / filename).resolve()
            require(
                evidence.parent == directory and evidence != path.resolve(),
                f"The {kind} evidence must be inside the evidence directory.",
            )
            document, evidence_hash = read_json(evidence)
            require(
                evidence_hash == expected,
                f"The {kind} evidence changed since its observation was recorded.",
            )
            if kind == "model_evaluation":
                check_model(document, candidate, profile)
            else:
                outcomes = RECOVERY_OUTCOMES if kind == "disable_recovery" else OFFLINE_OUTCOMES
                check_operator_observations(document, candidate, kind, outcomes)
                if kind == "disable_recovery":
                    observed[PENDING_AT_REVOCATION] = document[PENDING_AT_REVOCATION]
        hashes[kind] = expected
    return hashes, observed


def assess(manifest_file, results_file, profile_file, receipts_file):
    manifest, manifest_hash = read_json(manifest_file)
    manifest = validate_manifest(manifest)
    require_schema_version(manifest, SCHEMA_VERSION)
    results, results_hash = read_json(results_file)
    profile, profile_hash = read_json(profile_file)
    model_mode = check_profile(profile)
    previous, previous_hash = check_release(results, manifest, manifest_hash)
    candidate = {
        "source_sha": manifest["source_sha"],
        "manifest_sha256": manifest_hash,
        "profile_sha256": profile_hash,
    }
    evidence, observed = check_receipts(receipts_file, candidate, results_hash, profile, model_mode)
    return {
        "status": "READY_FOR_OWNER_REVIEW",
        "candidate": candidate,
        "previous_source_sha": previous,
        "previous_manifest_sha256": previous_hash,
        "release_verdict": results["verdict"],
        "release_lane": {
            "execution_backend": results["execution_backend"],
            "tier": results["tier"],
            "case_counts": dict(Counter(case["status"] for case in results["cases"])),
        },
        "evidence_sha256": evidence,
        "disable_recovery": observed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "results", "profile", "receipts"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = assess(args.manifest, args.results, args.profile, args.receipts)
    except PilotEvidenceError as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}))
        return 1
    except (OSError, RuntimeError, ValueError, TypeError):
        print(json.dumps({"status": "BLOCKED", "reason": "Missing or invalid pilot evidence input."}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
