"""``parse_report_time`` must stay linear in the attribute length.

A report timestamp is attacker-controlled (any project API key can upload a report). The previous
``\\s+([A-Za-z]{1,5})$`` search backtracked quadratically on a long run of whitespace, so a 40 KB attribute cost
about 16 s and a few hundred KB held an ingestion worker until its task limit.
"""
import time
from datetime import datetime, timezone

import pytest

from app.services.report_timings import MAX_REPORT_TIME_CHARS, parse_report_time

CLOCK = datetime(2026, 10, 14, 10, 0, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "text, assumed",
    [
        ("2026-10-14T10:00:01 UTC", False),
        ("2026-10-14T10:00:01  gmt", False),
        ("2026-10-14T10:00:01\tZ", False),
        ("2026-10-14T10:00:01 IST", True),
        ("2026-10-14T10:00:01 AEDT", True),
        ("2026-10-14T10:00:01Z", False),
        ("2026-10-14T10:00:01+00:00", False),
        ("2026-10-14T10:00:01", True),
    ],
)
def test_zone_words_parse_as_before(text, assumed):
    assert parse_report_time(text) == (CLOCK, assumed)


@pytest.mark.parametrize("text", ["2026-10-14T10:00:01 TOOLONG", "2026-10-14T10:00:01 U7C", "UTC", " UTC"])
def test_non_zone_tails_are_not_stripped(text):
    assert parse_report_time(text) == (None, False)


@pytest.mark.parametrize(
    "hostile",
    [
        "2026-10-14T10:00:01" + " " * 400_000 + "1",
        "2026-10-14T10:00:01" + " " * 400_000 + "UTC",
        " \t" * 200_000 + "x",
        "A" * 400_000,
    ],
)
def test_oversized_timestamp_is_refused_quickly(hostile):
    started = time.perf_counter()
    assert parse_report_time(hostile) == (None, False)
    assert time.perf_counter() - started < 0.5


def test_length_cap_admits_every_real_clock():
    longest = "2026-10-14T10:00:01.123456789+05:30 AEDT"
    assert len(longest) <= MAX_REPORT_TIME_CHARS
    assert parse_report_time(longest)[0] is not None
