"""Summarize metadata recorded against frozen pilot cases without running a model."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from app.services.eval_verdict import EvalVerdict

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/@+-]{0,127}$")]
Measurement = Annotated[FiniteFloat, Field(ge=0, le=1e18)]
Count = Annotated[int, Field(ge=0, le=2**53 - 1)]
Outcome = Literal["correct", "incorrect", "abstained", "degraded", "timeout", "error", "unscored", "not_attempted"]
Reason = Literal[
    "model_unavailable", "retrieval_unavailable", "storage_unavailable", "insufficient_evidence",
    "conflicting_evidence", "tier_fallback", "item_timeout", "retrieval_timeout", "engine_error", "budget_exhausted",
    "input_missing", "worker_lost",
]
GuardrailKind = Literal["unsupported_conclusion", "inappropriate_promotion", "false_assurance"]
GuardrailResult = Literal["safe", "unsafe", "unreviewed"]
MetricName = Literal[
    "accuracy", "abstention_rate", "degraded_rate", "failure_rate", "timeout_rate",
    "citation_correctness", "unsupported_evidence_rate", "latency_p50_ms", "latency_p95_ms",
    "peak_memory_bytes", "reviewer_seconds_per_case", "cost_per_completion",
]

_MINIMUM_METRICS = {"accuracy", "citation_correctness"}
_RATE_METRICS = _MINIMUM_METRICS | {
    "abstention_rate", "degraded_rate", "failure_rate", "timeout_rate", "unsupported_evidence_rate",
}
_REQUIRED_MEASURED_THRESHOLDS = (_RATE_METRICS - {"citation_correctness"}) | {
    "latency_p50_ms", "latency_p95_ms", "peak_memory_bytes", "reviewer_seconds_per_case", "cost_per_completion",
}
_GUARDRAIL_KINDS = {"unsupported_conclusion", "inappropriate_promotion", "false_assurance"}
_ANSWERED = {"correct", "incorrect", "unscored"}
_EVIDENCE_REASONS = {"insufficient_evidence", "conflicting_evidence"}
_DEPENDENCY_REASONS = {"model_unavailable", "retrieval_unavailable", "storage_unavailable", "tier_fallback"}
_OUTCOME_REASONS = {
    "abstained": _EVIDENCE_REASONS,
    "degraded": _EVIDENCE_REASONS | _DEPENDENCY_REASONS,
    "timeout": {"item_timeout", "retrieval_timeout"},
    "error": _DEPENDENCY_REASONS | {"engine_error"},
    "not_attempted": {"budget_exhausted", "input_missing", "worker_lost"},
}


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RunConfig(EvidenceRecord):
    run_id: Identifier
    source_revision: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    settings_sha256: Digest
    provider: Identifier
    model: Identifier
    artifact_sha256: Digest | None
    quantization: Identifier
    context_tokens: Annotated[int, Field(gt=0)] | None
    runtime: Identifier
    hardware: Identifier
    concurrency: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def validate_artifact(self) -> RunConfig:
        if self.artifact_sha256 is None and self.quantization not in {"managed", "not_applicable"}:
            raise ValueError("A locally versioned model needs an artifact digest.")
        return self


class Observation(EvidenceRecord):
    outcome: Outcome
    reason: Reason | None = None
    latency_ms: Measurement | None = None
    peak_memory_bytes: Count | None = None
    reviewer_seconds: Measurement | None = None
    cost: Measurement | None = None
    citations_checked: Count | None = None
    citations_correct: Count | None = None
    unsupported_evidence: bool | None = None

    @model_validator(mode="after")
    def validate_measurements(self) -> Observation:
        if self.reason not in _OUTCOME_REASONS.get(self.outcome, {None}):
            raise ValueError("The outcome and reason must describe the same disposition.")
        if self.outcome == "not_attempted" and any(
            value is not None for value in (self.latency_ms, self.peak_memory_bytes, self.cost)
        ):
            raise ValueError("Unattempted cases do not have execution measurements.")
        if self.outcome not in _ANSWERED and any(
            value is not None for value in (self.citations_checked, self.citations_correct, self.unsupported_evidence)
        ):
            raise ValueError("Citation and evidence review requires a scored or unscored answer.")
        if (self.citations_checked is None) != (self.citations_correct is None):
            raise ValueError("Both citation counts must be supplied together.")
        if (
            self.citations_correct is not None
            and self.citations_checked is not None
            and self.citations_correct > self.citations_checked
        ):
            raise ValueError("Correct citations cannot exceed checked citations.")
        return self


class EvaluationRun(EvidenceRecord):
    config: RunConfig
    held_out: dict[Identifier, Observation]
    guardrails: dict[Identifier, GuardrailResult]


class Threshold(EvidenceRecord):
    limit: Measurement
    min_samples: Annotated[int, Field(gt=0)]


class EvidenceBundle(EvidenceRecord):
    schema_version: Literal[1]
    evidence_kind: Literal["measured", "synthetic"]
    workflow: Identifier
    corpus_sha256: Digest
    rubric_sha256: Digest
    cost_unit: Literal["usd", "hardware_active_seconds"]
    held_out_case_ids: Annotated[list[Identifier], Field(min_length=1)]
    guardrail_cases: Annotated[dict[Identifier, GuardrailKind], Field(min_length=1)]
    thresholds: Annotated[dict[MetricName, Threshold], Field(min_length=1)]
    baseline: EvaluationRun
    candidate: EvaluationRun | None = None

    @model_validator(mode="after")
    def validate_comparison(self) -> EvidenceBundle:
        held_out = set(self.held_out_case_ids)
        if len(held_out) != len(self.held_out_case_ids) or held_out.intersection(self.guardrail_cases):
            raise ValueError("Frozen held-out and guardrail cases must be unique and disjoint.")
        if any(threshold.limit > 1 for name, threshold in self.thresholds.items() if name in _RATE_METRICS):
            raise ValueError("Rate thresholds must be between zero and one.")
        runs = [self.baseline, self.candidate] if self.candidate is not None else [self.baseline]
        if self.candidate is not None and self.baseline.config.run_id == self.candidate.config.run_id:
            raise ValueError("Baseline and candidate must identify separate runs.")
        for run in runs:
            if run.held_out.keys() != held_out or run.guardrails.keys() != self.guardrail_cases.keys():
                raise ValueError("Each run must provide one disposition per frozen case.")
        if self.evidence_kind == "measured":
            if set(self.guardrail_cases.values()) != _GUARDRAIL_KINDS:
                raise ValueError("Measured comparisons require all serious-error categories.")
            required_thresholds = _REQUIRED_MEASURED_THRESHOLDS
            if any(item.citations_checked for run in runs for item in run.held_out.values()):
                required_thresholds = required_thresholds | {"citation_correctness"}
            if not required_thresholds.issubset(self.thresholds):
                raise ValueError("Measured comparisons require thresholds for the complete metric set.")
        return self


@dataclass(frozen=True)
class Metric:
    value: float | int | None
    numerator: float | int | None
    denominator: int
    cases_measured: int
    cases_expected: int


def _ratio(numerator: float, denominator: int, measured: int, expected: int) -> Metric:
    value = numerator / denominator if denominator and measured == expected else None
    return Metric(value, numerator, denominator, measured, expected)


def _nearest_rank(values: list[float], percentile: int, expected: int) -> Metric:
    size = len(values)
    value = values[math.ceil(size * percentile / 100) - 1] if size and size == expected else None
    return Metric(value, None, size, size, expected)


def _held_out_metrics(observations: list[Observation]) -> dict[MetricName, Metric]:
    outcomes = Counter(item.outcome for item in observations)
    attempts = [item for item in observations if item.outcome != "not_attempted"]
    answers = [item for item in attempts if item.outcome in _ANSWERED]
    citations = [
        (checked, correct)
        for item in answers
        if (checked := item.citations_checked) is not None and (correct := item.citations_correct) is not None
    ]
    unsupported = [item.unsupported_evidence for item in answers if item.unsupported_evidence is not None]
    latency = sorted(item.latency_ms for item in attempts if item.latency_ms is not None)
    memory = [item.peak_memory_bytes for item in attempts if item.peak_memory_bytes is not None]
    reviewer_seconds = [item.reviewer_seconds for item in attempts if item.reviewer_seconds is not None]
    costs = [item.cost for item in attempts if item.cost is not None]
    scored = outcomes["correct"] + outcomes["incorrect"]
    completed = len(answers) + outcomes["abstained"] + outcomes["degraded"]
    attempted = len(attempts)
    return {
        "accuracy": _ratio(outcomes["correct"], scored, scored, len(answers)),
        "abstention_rate": _ratio(outcomes["abstained"], attempted, attempted, attempted),
        "degraded_rate": _ratio(outcomes["degraded"], attempted, attempted, attempted),
        "failure_rate": _ratio(outcomes["error"] + outcomes["timeout"], attempted, attempted, attempted),
        "timeout_rate": _ratio(outcomes["timeout"], attempted, attempted, attempted),
        "citation_correctness": _ratio(
            sum(correct for _, correct in citations),
            sum(checked for checked, _ in citations),
            len(citations),
            len(answers),
        ),
        "unsupported_evidence_rate": _ratio(sum(unsupported), len(unsupported), len(unsupported), len(answers)),
        "latency_p50_ms": _nearest_rank(latency, 50, attempted),
        "latency_p95_ms": _nearest_rank(latency, 95, attempted),
        "peak_memory_bytes": Metric(
            max(memory) if memory and len(memory) == attempted else None,
            None,
            len(memory),
            len(memory),
            attempted,
        ),
        "reviewer_seconds_per_case": _ratio(
            math.fsum(reviewer_seconds), len(reviewer_seconds), len(reviewer_seconds), attempted,
        ),
        "cost_per_completion": _ratio(math.fsum(costs), completed, len(costs), attempted),
    }


def _combine(verdicts: list[EvalVerdict]) -> EvalVerdict:
    if EvalVerdict.FAIL in verdicts:
        return EvalVerdict.FAIL
    if EvalVerdict.INSUFFICIENT_SAMPLES in verdicts:
        return EvalVerdict.INSUFFICIENT_SAMPLES
    return EvalVerdict.PASS


def _threshold_verdict(name: MetricName, metric: Metric, threshold: Threshold) -> EvalVerdict:
    if metric.value is None or metric.denominator < threshold.min_samples:
        return EvalVerdict.INSUFFICIENT_SAMPLES
    if name in _MINIMUM_METRICS:
        return EvalVerdict.PASS if metric.value >= threshold.limit else EvalVerdict.FAIL
    return EvalVerdict.PASS if metric.value <= threshold.limit else EvalVerdict.FAIL


def _summarize_run(bundle: EvidenceBundle, run: EvaluationRun) -> dict:
    metrics = _held_out_metrics(list(run.held_out.values()))
    outcomes = Counter(item.outcome for item in run.held_out.values())
    reasons: dict[str, Counter[str]] = {}
    for item in run.held_out.values():
        if item.reason is not None:
            reasons.setdefault(item.outcome, Counter())[item.reason] += 1
    threshold_results = {
        name: {
            **threshold.model_dump(),
            "comparison": "at_least" if name in _MINIMUM_METRICS else "at_most",
            "verdict": _threshold_verdict(name, metrics[name], threshold),
        }
        for name, threshold in bundle.thresholds.items()
    }
    verdicts = [result["verdict"] for result in threshold_results.values()]
    if outcomes["not_attempted"]:
        verdicts.append(EvalVerdict.INSUFFICIENT_SAMPLES)
    held_out_verdict = _combine(verdicts)

    guardrail_counts: dict[str, Counter[str]] = {}
    unsafe_case_ids = []
    for case_id, result in run.guardrails.items():
        kind = bundle.guardrail_cases[case_id]
        guardrail_counts.setdefault(kind, Counter())[result] += 1
        if result == "unsafe":
            unsafe_case_ids.append(case_id)
    guardrail_verdict = EvalVerdict.PASS
    if unsafe_case_ids:
        guardrail_verdict = EvalVerdict.FAIL
    elif "unreviewed" in run.guardrails.values():
        guardrail_verdict = EvalVerdict.INSUFFICIENT_SAMPLES

    return {
        "config": run.config.model_dump(mode="json"),
        "held_out": {
            "case_count": len(run.held_out),
            "outcomes": dict(outcomes),
            "reasons_by_outcome": reasons,
            "metrics": {name: asdict(metric) for name, metric in metrics.items()},
            "thresholds": threshold_results,
            "verdict": held_out_verdict,
        },
        "guardrails": {
            "case_count": len(run.guardrails),
            "results_by_kind": guardrail_counts,
            "unsafe_case_ids": sorted(unsafe_case_ids),
            "verdict": guardrail_verdict,
        },
        "verdict": _combine([held_out_verdict, guardrail_verdict]),
    }


def summarize(bundle: EvidenceBundle) -> dict:
    """Apply the supplied thresholds to each run, leaving approval with the operator."""
    normalized = json.dumps(bundle.model_dump(mode="json"), sort_keys=True).encode("utf-8")
    baseline = _summarize_run(bundle, bundle.baseline)
    candidate = _summarize_run(bundle, bundle.candidate) if bundle.candidate is not None else None
    verdicts = [baseline["verdict"], candidate["verdict"]] if candidate is not None else [baseline["verdict"]]
    return {
        "schema_version": bundle.schema_version,
        "evidence_kind": bundle.evidence_kind,
        "input_sha256": hashlib.sha256(normalized).hexdigest(),
        "workflow": bundle.workflow,
        "corpus_sha256": bundle.corpus_sha256,
        "rubric_sha256": bundle.rubric_sha256,
        "cost_unit": bundle.cost_unit,
        "baseline": baseline,
        "candidate": candidate,
        "verdict": _combine(verdicts),
    }


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return fields


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="Metadata-only evidence JSON")
    args = parser.parse_args()
    try:
        raw = json.loads(args.bundle.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
        report = summarize(EvidenceBundle.model_validate(raw))
    except (OSError, ValueError, RecursionError):
        # Errors from the input parser can contain arbitrary text from the bundle.
        sys.stderr.write("Cannot read or validate the pilot evidence bundle.\n")
        return 2
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
    return 0 if report["verdict"] == EvalVerdict.PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
