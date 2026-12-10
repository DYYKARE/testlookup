"""Advisory signal review summary (AI-S25.T03): rates per kind, unreviewed counted apart."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.services.pilot_signal_review import SignalReviewBundle, summarize


def _signal(signal_id: str, kind: str, disposition: str, seconds: float | None = None) -> dict:
    record = {"signal_id": signal_id, "kind": kind, "disposition": disposition}
    if seconds is not None:
        record["response_seconds"] = seconds
    return record


def _synthetic_bundle() -> dict:
    return {
        "schema_version": 1,
        "evidence_kind": "advisory_signal_review",
        "rubric_sha256": "a" * 64,
        "pairs": [
            {
                "pair_id": "pair-b",
                "signals": [
                    _signal("s1", "new_skip", "investigate", 30.0),
                    _signal("s2", "new_skip", "false_positive", 90.0),
                    _signal("s3", "new_skip", "expected", 60.0),
                    _signal("s4", "new_skip", "unreviewed"),
                    _signal("s5", "retry_to_pass", "unreviewed"),
                ],
            },
            {"pair_id": "pair-a", "signals": [_signal("s1", "missing_test", "false_positive", 10.0)]},
            {"pair_id": "pair-c", "signals": []},
        ],
    }


def test_rate_is_confirmed_actionable_over_adjudicated_per_kind():
    report = summarize(SignalReviewBundle.model_validate(_synthetic_bundle()))

    skips = report["by_kind"]["new_skip"]
    assert (skips["signals"], skips["adjudicated"], skips["unreviewed"]) == (4, 3, 1)
    assert (skips["confirmed_actionable"], skips["expected"], skips["false_positive"]) == (1, 1, 1)
    # The unreviewed signal is outside the denominator.
    assert skips["actionable_rate"] == {
        "measured": True, "numerator": 1, "denominator": 3, "value": pytest.approx(1 / 3),
    }
    assert skips["response_seconds"] == {"measured": 3, "p50": 60.0, "max": 90.0}

    overall = report["overall"]
    assert (overall["signals"], overall["adjudicated"], overall["unreviewed"]) == (6, 4, 2)
    assert overall["actionable_rate"]["value"] == pytest.approx(1 / 4)
    assert (report["run_pairs"], report["run_pairs_without_signals"]) == (3, 1)
    assert report["false_positives"] == [
        {"pair_id": "pair-a", "signal_id": "s1", "kind": "missing_test"},
        {"pair_id": "pair-b", "signal_id": "s2", "kind": "new_skip"},
    ]


def test_a_kind_with_no_adjudication_is_unmeasured_not_zero():
    report = summarize(SignalReviewBundle.model_validate(_synthetic_bundle()))

    retries = report["by_kind"]["retry_to_pass"]
    assert (retries["signals"], retries["unreviewed"]) == (1, 1)
    assert retries["actionable_rate"] == {
        "measured": False, "numerator": 0, "denominator": 0, "value": None,
    }
    assert retries["response_seconds"] == {"measured": 0, "p50": None, "max": None}
    # A kind that never appeared is reported the same way, not left out.
    assert report["by_kind"]["inventory_retired"]["actionable_rate"]["measured"] is False


def test_summary_carries_no_verdict_and_binds_its_input():
    bundle = _synthetic_bundle()
    report = summarize(SignalReviewBundle.model_validate(bundle))
    assert "verdict" not in report and len(report["input_sha256"]) == 64
    changed = deepcopy(bundle)
    changed["pairs"][0]["signals"][0]["disposition"] = "expected"
    assert summarize(SignalReviewBundle.model_validate(changed))["input_sha256"] != report["input_sha256"]


@pytest.mark.parametrize("mutate", [
    lambda b: b["pairs"].append(deepcopy(b["pairs"][0])),
    lambda b: b["pairs"][0]["signals"].append(deepcopy(b["pairs"][0]["signals"][0])),
    lambda b: b["pairs"][0]["signals"][3].update(response_seconds=5.0),
    lambda b: b["pairs"][0]["signals"][0].update(kind="made_up_kind"),
    lambda b: b["pairs"][0]["signals"][0].update(disposition="approved"),
    lambda b: b["pairs"][0]["signals"][0].update(test_name="checkout suite"),
    lambda b: b.update(pairs=[]),
], ids=["duplicate-pair", "duplicate-signal", "timed-unreviewed", "unknown-kind", "unknown-disposition",
        "content-field", "no-pairs"])
def test_invalid_bundles_are_refused(mutate):
    bundle = _synthetic_bundle()
    mutate(bundle)
    with pytest.raises(ValidationError):
        SignalReviewBundle.model_validate(bundle)


def test_cli_prints_the_summary_and_hides_parser_text(tmp_path: Path):
    backend = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(backend)}
    good = tmp_path / "review.json"
    good.write_text(json.dumps(_synthetic_bundle()), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "app.services.pilot_signal_review", str(good)],
        cwd=backend, env=env, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["overall"]["adjudicated"] == 4

    bad = tmp_path / "bad.json"
    bad.write_text('{"schema_version": 1, "private-detail": "do not echo"}', encoding="utf-8")
    refused = subprocess.run(
        [sys.executable, "-m", "app.services.pilot_signal_review", str(bad)],
        cwd=backend, env=env, capture_output=True, text=True, timeout=120,
    )
    assert refused.returncode == 2 and refused.stdout == ""
    assert "private-detail" not in refused.stderr and "do not echo" not in refused.stderr
