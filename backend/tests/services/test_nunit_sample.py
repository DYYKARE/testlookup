"""``samples/nunit/nunit3-results.xml`` is detected as NUnit 3 XML and parses to its ``samples/README.md`` row."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from app.routers.ingest import _detect_format
from app.services.nunit_parser import parse_nunit_xml

SAMPLE = Path(__file__).resolve().parents[3] / "samples" / "nunit" / "nunit3-results.xml"
RUN = "00000000-0000-0000-0000-00000000a640"


def test_nunit_sample_is_detected_as_nunit():
    assert _detect_format(SAMPLE.name, SAMPLE.read_bytes()) == "nunit"


def test_nunit_sample_parses_to_its_readme_row():
    # README: 7 tests, "1 + 1 error + 1 skipped" (a Failed case labelled Error is stored as BROKEN).
    results = parse_nunit_xml(SAMPLE.read_text(encoding="utf-8"), RUN)

    assert len(results) == 7
    assert Counter(str(r["status"]).upper() for r in results) == {"PASSED": 4, "FAILED": 1, "BROKEN": 1, "SKIPPED": 1}
    assert {r["suite_name"] for r in results} == {"Weather.ForecastTests", "Weather.AlertTests"}


def test_nunit_sample_is_in_the_readme_table():
    readme = (SAMPLE.parents[1] / "README.md").read_text(encoding="utf-8")
    assert "| `nunit/nunit3-results.xml` | NUnit 3 XML | 7 | 1 + 1 error + 1 skipped |" in readme
    assert "NUnit 3 XML," not in readme.split("TestLookup also ingests", 1)[1]
