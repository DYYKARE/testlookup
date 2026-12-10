"""Summarize reviewer adjudications of advisory run-comparison signals (AI-S25.T03).

Metadata only: opaque pair and signal IDs, the signal kind, the reviewer's
disposition and the time the reviewer took. It reads nothing from the
application, runs no comparison and applies no threshold. The pass mark, the
minimum sample and the choice of run pairs belong to the pilot owners.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from app.models.run_advisory_schemas import SignalKind

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/@+-]{0,127}$")]
#: The three dispositions the comparison panel offers, plus "not reviewed yet".
Disposition = Literal["investigate", "expected", "false_positive", "unreviewed"]
ADJUDICATED = ("investigate", "expected", "false_positive")
#: The reviewer confirmed the signal needs action.
CONFIRMED_ACTIONABLE = "investigate"


class ReviewRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SignalReview(ReviewRecord):
    signal_id: Identifier
    kind: SignalKind
    disposition: Disposition
    response_seconds: Annotated[FiniteFloat, Field(ge=0, le=7 * 24 * 3600)] | None = None

    @model_validator(mode="after")
    def _time_belongs_to_a_decision(self) -> "SignalReview":
        if self.disposition == "unreviewed" and self.response_seconds is not None:
            raise ValueError("An unreviewed signal has no response time.")
        return self


class RunPair(ReviewRecord):
    pair_id: Identifier
    signals: Annotated[list[SignalReview], Field(max_length=50)]


class SignalReviewBundle(ReviewRecord):
    schema_version: Literal[1]
    evidence_kind: Literal["advisory_signal_review"]
    rubric_sha256: Digest
    pairs: Annotated[list[RunPair], Field(min_length=1, max_length=10_000)]

    @model_validator(mode="after")
    def _identities_are_unique(self) -> "SignalReviewBundle":
        pair_ids = [pair.pair_id for pair in self.pairs]
        if len(set(pair_ids)) != len(pair_ids):
            raise ValueError("Duplicate run pair.")
        for pair in self.pairs:
            signal_ids = [signal.signal_id for signal in pair.signals]
            if len(set(signal_ids)) != len(signal_ids):
                raise ValueError("Duplicate signal in a run pair.")
        return self


def _nearest_rank(values: list[float], percentile: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percentile / 100 * len(ordered)) - 1)]


def _summarize(signals: list[SignalReview]) -> dict:
    counts = {name: sum(signal.disposition == name for signal in signals) for name in get_args(Disposition)}
    adjudicated = sum(counts[name] for name in ADJUDICATED)
    times = [signal.response_seconds for signal in signals if signal.response_seconds is not None]
    confirmed = counts[CONFIRMED_ACTIONABLE]
    return {
        "signals": len(signals),
        "adjudicated": adjudicated,
        "unreviewed": counts["unreviewed"],
        "confirmed_actionable": confirmed,
        "expected": counts["expected"],
        "false_positive": counts["false_positive"],
        # No adjudication is "not measured", never a rate of zero.
        "actionable_rate": {
            "measured": adjudicated > 0,
            "numerator": confirmed,
            "denominator": adjudicated,
            "value": confirmed / adjudicated if adjudicated else None,
        },
        "response_seconds": {
            "measured": len(times),
            "p50": _nearest_rank(times, 50),
            "max": max(times) if times else None,
        },
    }


def summarize(bundle: SignalReviewBundle) -> dict:
    """Per signal kind: confirmed actionable adjudications over all adjudicated signals."""
    normalized = json.dumps(bundle.model_dump(mode="json"), sort_keys=True).encode("utf-8")
    signals = [signal for pair in bundle.pairs for signal in pair.signals]
    return {
        "schema_version": bundle.schema_version,
        "evidence_kind": "advisory_signal_review_summary",
        "input_sha256": hashlib.sha256(normalized).hexdigest(),
        "rubric_sha256": bundle.rubric_sha256,
        "run_pairs": len(bundle.pairs),
        "run_pairs_without_signals": sum(not pair.signals for pair in bundle.pairs),
        "overall": _summarize(signals),
        "by_kind": {
            kind: _summarize([signal for signal in signals if signal.kind == kind])
            for kind in get_args(SignalKind)
        },
        # Listed for follow-up: each one is a signal the reviewer rejected.
        "false_positives": [
            {"pair_id": pair.pair_id, "signal_id": signal.signal_id, "kind": signal.kind}
            for pair in sorted(bundle.pairs, key=lambda item: item.pair_id)
            for signal in sorted(pair.signals, key=lambda item: item.signal_id)
            if signal.disposition == "false_positive"
        ],
    }


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return fields


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="Metadata-only signal review JSON")
    args = parser.parse_args()
    try:
        raw = json.loads(args.bundle.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
        report = summarize(SignalReviewBundle.model_validate(raw))
    except (OSError, ValueError, RecursionError):
        # Errors from the input parser can contain arbitrary text from the bundle.
        sys.stderr.write("Cannot read or validate the signal review bundle.\n")
        return 2
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
