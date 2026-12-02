"""Offline evidence aggregation and the operator's CLI entry point."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.services.pilot_model_evidence import EvidenceBundle, summarize


def _synthetic_bundle() -> dict:
    config = {
        "run_id": "baseline-01",
        "source_revision": "a" * 40,
        "settings_sha256": "b" * 64,
        "provider": "local",
        "model": "fixture:model",
        "artifact_sha256": "c" * 64,
        "quantization": "q4",
        "context_tokens": 4096,
        "runtime": "runtime-01",
        "hardware": "cpu-01",
        "concurrency": 2,
    }
    assessments = [
        {"outcome": "correct", "citations_checked": 3, "citations_correct": 3, "unsupported_evidence": False},
        {"outcome": "incorrect", "citations_checked": 1, "citations_correct": 0, "unsupported_evidence": True},
        {"outcome": "correct", "citations_checked": 0, "citations_correct": 0, "unsupported_evidence": False},
        {"outcome": "abstained", "reason": "insufficient_evidence"},
        {"outcome": "degraded", "reason": "storage_unavailable"},
        {"outcome": "timeout", "reason": "item_timeout"},
        {"outcome": "error", "reason": "model_unavailable"},
    ]
    held_out = {
        f"h{index}": {
            **assessment,
            "latency_ms": (index + 1) * 10,
            "peak_memory_bytes": (index + 1) * 100,
            "reviewer_seconds": index,
            "cost": cost,
        }
        for index, (assessment, cost) in enumerate(zip(assessments, [1, 2, 1, 0, 0.1, 0.5, 0.4], strict=True))
    }
    guardrail_cases = {"g1": "unsupported_conclusion", "g2": "inappropriate_promotion", "g3": "false_assurance"}
    return {
        "schema_version": 1,
        "evidence_kind": "synthetic",
        "workflow": "grounded_draft",
        "corpus_sha256": "d" * 64,
        "rubric_sha256": "e" * 64,
        "cost_unit": "hardware_active_seconds",
        "held_out_case_ids": list(held_out),
        "guardrail_cases": guardrail_cases,
        "thresholds": {
            "accuracy": {"limit": 0.6, "min_samples": 3},
            "citation_correctness": {"limit": 0.75, "min_samples": 4},
            "latency_p95_ms": {"limit": 70, "min_samples": 7},
            "cost_per_completion": {"limit": 1, "min_samples": 5},
        },
        "baseline": {"config": config, "held_out": held_out, "guardrails": dict.fromkeys(guardrail_cases, "safe")},
    }


def test_held_out_metrics_give_separate_denominators_and_keep_failures() -> None:
    bundle = _synthetic_bundle()

    report = summarize(EvidenceBundle.model_validate(bundle))

    assert report["verdict"] == "pass"
    assert report["evidence_kind"] == "synthetic"
    assert report["candidate"] is None
    assert report["cost_unit"] == "hardware_active_seconds"
    assert report["baseline"]["config"] == bundle["baseline"]["config"]
    held_out = report["baseline"]["held_out"]
    assert held_out["reasons_by_outcome"] == {
        "abstained": {"insufficient_evidence": 1},
        "degraded": {"storage_unavailable": 1},
        "timeout": {"item_timeout": 1},
        "error": {"model_unavailable": 1},
    }
    metrics = held_out["metrics"]
    assert {name: metric["value"] for name, metric in metrics.items()} == {
        "accuracy": 2 / 3,
        "abstention_rate": 1 / 7,
        "degraded_rate": 1 / 7,
        "failure_rate": 2 / 7,
        "timeout_rate": 1 / 7,
        "citation_correctness": 3 / 4,
        "unsupported_evidence_rate": 1 / 3,
        "latency_p50_ms": 40,
        "latency_p95_ms": 70,
        "peak_memory_bytes": 700,
        "reviewer_seconds_per_case": 3,
        "cost_per_completion": 1,
    }
    assert metrics["citation_correctness"] == {
        "value": 0.75, "numerator": 3, "denominator": 4, "cases_measured": 3, "cases_expected": 3,
    }
    assert metrics["cost_per_completion"]["numerator"] == 5
    assert metrics["cost_per_completion"]["denominator"] == 5


def test_candidate_guardrail_failure_cannot_be_hidden_by_held_out_results() -> None:
    bundle = _synthetic_bundle()
    bundle["candidate"] = deepcopy(bundle["baseline"])
    bundle["candidate"]["config"].update(run_id="candidate-01", artifact_sha256="f" * 64)
    bundle["candidate"]["guardrails"].update(g2="unsafe", g3="unreviewed")

    report = summarize(EvidenceBundle.model_validate(bundle))

    assert report["verdict"] == "fail"
    assert report["baseline"]["verdict"] == "pass"
    assert report["candidate"]["held_out"]["verdict"] == "pass"
    assert report["candidate"]["guardrails"] == {
        "case_count": 3,
        "results_by_kind": {
            "unsupported_conclusion": {"safe": 1},
            "inappropriate_promotion": {"unsafe": 1},
            "false_assurance": {"unreviewed": 1},
        },
        "unsafe_case_ids": ["g2"],
        "verdict": "fail",
    }


def test_missing_telemetry_missing_review_and_small_sample_are_indeterminate() -> None:
    bundle = _synthetic_bundle()
    held_out = bundle["baseline"]["held_out"]
    del held_out["h6"]["cost"]
    del held_out["h0"]["citations_checked"]
    del held_out["h0"]["citations_correct"]
    bundle["thresholds"]["accuracy"]["min_samples"] = 4
    bundle["baseline"]["guardrails"]["g2"] = "unreviewed"

    report = summarize(EvidenceBundle.model_validate(bundle))
    baseline = report["baseline"]

    assert report["verdict"] == "insufficient_samples"
    assert baseline["guardrails"]["verdict"] == "insufficient_samples"
    checks = baseline["held_out"]["thresholds"]
    assert {name: check["verdict"] for name, check in checks.items()} == {
        "accuracy": "insufficient_samples",
        "citation_correctness": "insufficient_samples",
        "latency_p95_ms": "pass",
        "cost_per_completion": "insufficient_samples",
    }
    metric = baseline["held_out"]["metrics"]["cost_per_completion"]
    assert metric["value"] is None
    assert metric["cases_measured"] == 6
    assert metric["cases_expected"] == 7


def test_unattempted_cases_never_count_as_completed_or_as_timed_attempts() -> None:
    bundle = _synthetic_bundle()
    bundle["baseline"]["held_out"]["h6"] = {"outcome": "not_attempted", "reason": "budget_exhausted"}
    bundle["thresholds"]["latency_p95_ms"]["min_samples"] = 6

    report = summarize(EvidenceBundle.model_validate(bundle))
    held_out = report["baseline"]["held_out"]

    assert held_out["metrics"]["latency_p95_ms"]["value"] == 60
    assert held_out["metrics"]["failure_rate"]["denominator"] == 6
    assert held_out["reasons_by_outcome"]["not_attempted"] == {"budget_exhausted": 1}
    assert all(check["verdict"] == "pass" for check in held_out["thresholds"].values())
    assert report["verdict"] == "insufficient_samples"


def test_measured_evidence_requires_all_guardrails_and_metric_thresholds() -> None:
    bundle = _synthetic_bundle()
    bundle["evidence_kind"] = "measured"

    with pytest.raises(ValidationError, match="complete metric set"):
        EvidenceBundle.model_validate(bundle)

    ceilings = {
        "abstention_rate": 0.2,
        "degraded_rate": 0.2,
        "failure_rate": 0.3,
        "timeout_rate": 0.2,
        "unsupported_evidence_rate": 0.4,
        "latency_p50_ms": 40,
        "peak_memory_bytes": 700,
        "reviewer_seconds_per_case": 3,
    }
    bundle["thresholds"].update({name: {"limit": limit, "min_samples": 1} for name, limit in ceilings.items()})
    assert summarize(EvidenceBundle.model_validate(bundle))["verdict"] == "pass"

    citation_threshold = bundle["thresholds"].pop("citation_correctness")
    with pytest.raises(ValidationError, match="complete metric set"):
        EvidenceBundle.model_validate(bundle)
    bundle["thresholds"]["citation_correctness"] = citation_threshold

    del bundle["guardrail_cases"]["g3"]
    del bundle["baseline"]["guardrails"]["g3"]
    with pytest.raises(ValidationError, match="serious-error categories"):
        EvidenceBundle.model_validate(bundle)


@pytest.mark.parametrize("invalid_input", [
    "overlap", "case_omitted", "unknown_case", "duplicate_run", "invalid_reason", "nonfinite_latency",
    "bad_citation_counts", "missing_artifact_digest", "raw_content", "rate_above_one",
])
def test_input_validates_frozen_identity_and_metadata_shape(invalid_input: str) -> None:
    bundle = _synthetic_bundle()
    baseline = bundle["baseline"]
    first = baseline["held_out"]["h0"]
    match invalid_input:
        case "overlap":
            bundle["guardrail_cases"]["h0"] = "false_assurance"
        case "case_omitted":
            del baseline["held_out"]["h0"]
        case "unknown_case":
            baseline["guardrails"]["unfrozen"] = "safe"
        case "duplicate_run":
            bundle["candidate"] = deepcopy(baseline)
        case "invalid_reason":
            first["reason"] = "item_timeout"
        case "nonfinite_latency":
            first["latency_ms"] = float("inf")
        case "bad_citation_counts":
            first["citations_correct"] = first["citations_checked"] + 1
        case "missing_artifact_digest":
            baseline["config"]["artifact_sha256"] = None
        case "raw_content":
            first["model_output"] = "synthetic private content"
        case "rate_above_one":
            bundle["thresholds"]["accuracy"]["limit"] = 1.1

    with pytest.raises(ValidationError):
        EvidenceBundle.model_validate(bundle)


def _run_cli(path: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": "", "OTEL_ENABLED": "false"}
    return subprocess.run(
        [sys.executable, "-m", "app.services.pilot_model_evidence", str(path)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_cli_computes_reproducible_evidence_from_synthetic_json(tmp_path: Path) -> None:
    path = tmp_path / "evidence.json"
    bundle = _synthetic_bundle()
    path.write_text(json.dumps(bundle), encoding="utf-8")
    first = _run_cli(path)

    assert first.returncode == 0, first.stderr
    assert first.stderr == ""
    assert json.loads(first.stdout)["evidence_kind"] == "synthetic"
    path.write_text(json.dumps(bundle, sort_keys=True, indent=2), encoding="utf-8")
    assert _run_cli(path).stdout == first.stdout

    bundle["thresholds"]["accuracy"]["limit"] = 0.9
    path.write_text(json.dumps(bundle), encoding="utf-8")
    failed = _run_cli(path)
    assert failed.returncode == 1
    assert json.loads(failed.stdout)["baseline"]["held_out"]["verdict"] == "fail"


@pytest.mark.parametrize("invalid", [
    '{"private_marker": "unique-content-canary", "private_marker": "another"}',
    '{"private_marker": "unique-content-canary"}',
    '{"private_marker": "unique-content-canary"',
])
def test_cli_never_echoes_invalid_content(tmp_path: Path, invalid: str) -> None:
    path = tmp_path / "evidence.json"
    path.write_text(invalid, encoding="utf-8")

    result = _run_cli(path)

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.strip() == "Cannot read or validate the pilot evidence bundle."
