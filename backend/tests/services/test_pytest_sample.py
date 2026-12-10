"""``samples/pytest/pytest-results.json`` is detected as pytest-json-report and parses to its ``samples/README.md`` row."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from app.routers.ingest import _detect_format
from app.services.pytest_parser import parse_pytest_json

SAMPLE = Path(__file__).resolve().parents[3] / "samples" / "pytest" / "pytest-results.json"
RUN = "00000000-0000-0000-0000-00000000a639"


def test_pytest_sample_is_detected_as_pytest():
    assert _detect_format(SAMPLE.name, SAMPLE.read_bytes()) == "pytest"


def test_pytest_sample_parses_to_its_readme_row():
    # README: 7 tests, "1 + 1 error + 1 skipped" (an error is a setup failure, stored as BROKEN).
    results = parse_pytest_json(SAMPLE.read_text(encoding="utf-8"), RUN)

    assert len(results) == 7
    assert Counter(r["status"] for r in results) == {"PASSED": 4, "FAILED": 1, "BROKEN": 1, "SKIPPED": 1}


def test_pytest_sample_is_in_the_readme_table():
    readme = (SAMPLE.parents[1] / "README.md").read_text(encoding="utf-8")
    assert "| `pytest/pytest-results.json` | pytest-json-report JSON | 7 | 1 + 1 error + 1 skipped |" in readme
    assert "pytest-json-report, " not in readme.split("TestLookup also ingests", 1)[1]
