"""Every report in ``samples/`` lands on the right parser and gives the counts ``samples/README.md`` promises.

The samples are the first thing a new user uploads, and one has gone wrong before: the Playwright sample was once
auto-detected as Allure and parsed to nothing (``tests/routers/test_detect_format.py``). A new sample is registered in
``SAMPLE_CASES`` below; ``test_every_sample_has_a_case`` fails until it is.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from app.routers.ingest import _detect_format
from app.worker.tasks import _parse_file_to_results

SAMPLES = Path(__file__).resolve().parents[3] / "samples"
RUN = "00000000-0000-0000-0000-00000000a638"

# path under samples/, expected format, the README's "Tests" column, and its "Failures" column as counts:
# a status for each non-passing result, plus "flaky" for a test that passed on a retry.
SAMPLE_CASES = [
    ("junit/auth-suite.xml", "junit", 6, {"FAILED": 2, "SKIPPED": 1}),                 # 2 + 1 skipped
    ("junit/payment-suite.xml", "junit", 8, {"FAILED": 1, "BROKEN": 1}),               # 1 + 1 error
    ("allure/allure-results.json", "allure", 4, {"FAILED": 1, "BROKEN": 1}),           # 1 + 1 broken
    ("cypress/cypress-results.json", "cypress", 5, {"FAILED": 1, "SKIPPED": 1}),       # 1 + 1 pending
    ("playwright/playwright-results.json", "playwright", 4, {"FAILED": 1, "flaky": 1}),  # 1 + 1 flaky
]


def _readme_counts(results: list[dict]) -> dict[str, int]:
    """The non-passing statuses, and the tests that passed only on a retry, as the README's Failures column counts them."""
    counts = Counter(str(result["status"]).upper() for result in results)
    counts.pop("PASSED", None)
    flaky = sum(1 for result in results if result.get("is_flaky"))
    if flaky:
        counts["flaky"] = flaky
    return dict(counts)


@pytest.mark.parametrize(
    "path, fmt, tests, failures", SAMPLE_CASES, ids=[case[0] for case in SAMPLE_CASES],
)
def test_sample_is_detected_and_parsed_as_the_readme_says(path, fmt, tests, failures):
    sample = SAMPLES / path
    content = sample.read_bytes()

    assert _detect_format(sample.name, content) == fmt

    results = _parse_file_to_results(content.decode("utf-8"), fmt, sample.name, RUN)
    assert len(results) == tests
    assert _readme_counts(results) == failures


def test_every_sample_has_a_case():
    on_disk = {
        path.relative_to(SAMPLES).as_posix()
        for path in SAMPLES.rglob("*")
        if path.is_file() and path.name != "README.md"
    }
    assert on_disk == {case[0] for case in SAMPLE_CASES}


def test_every_case_is_in_the_readme_table():
    readme = (SAMPLES / "README.md").read_text(encoding="utf-8")
    for path, _fmt, tests, _failures in SAMPLE_CASES:
        assert f"| `{path}` |" in readme
        row = next(line for line in readme.splitlines() if line.startswith(f"| `{path}` |"))
        assert f"| {tests} |" in row
