"""The two timing helpers the JSON / Robot report parsers share (app.services.parser_timing), tested directly."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.parser_timing import epoch_ms, set_case_timing
from app.services.report_timings import (
    CASE_TIMING_SOURCE_KEY,
    TIMING_SOURCE_DERIVED,
    TIMING_SOURCE_REPORT,
)

START = datetime(2026, 10, 14, 10, 0, 0, tzinfo=timezone.utc)
START_MS = 1_791_972_000_000  # START as epoch milliseconds


# ── set_case_timing ────────────────────────────────────────────────────────


def test_set_case_timing_leaves_out_a_key_whose_value_is_none():
    case = set_case_timing({}, started_at=START, setup_ms=None, call_ms=0)
    assert case == {"started_at": START, "call_ms": 0, CASE_TIMING_SOURCE_KEY: TIMING_SOURCE_REPORT}
    assert "setup_ms" not in case


def test_set_case_timing_adds_no_source_when_nothing_was_added():
    case = {"duration_ms": 5}
    set_case_timing(case, started_at=None, worker_id=None)
    assert case == {"duration_ms": 5}


def test_set_case_timing_stamps_the_given_source():
    case = set_case_timing({}, finished_at=START, source=TIMING_SOURCE_DERIVED)
    assert case[CASE_TIMING_SOURCE_KEY] == TIMING_SOURCE_DERIVED


@pytest.mark.parametrize("worker_id", [True, False, "   ", ""])
def test_set_case_timing_ignores_a_boolean_or_blank_worker_id(worker_id):
    assert set_case_timing({}, worker_id=worker_id) == {}


def test_set_case_timing_cuts_a_worker_id_longer_than_64_characters():
    case = set_case_timing({}, worker_id="w" * 70)
    assert case["worker_id"] == "w" * 64


def test_set_case_timing_keeps_a_zero_worker_id_as_text():
    case = set_case_timing({}, worker_id=0)
    assert case == {"worker_id": "0", CASE_TIMING_SOURCE_KEY: TIMING_SOURCE_REPORT}


def test_set_case_timing_returns_the_dict_it_was_given():
    case = {"name": "t"}
    assert set_case_timing(case, call_ms=3) is case


# ── epoch_ms ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "not a time"])
def test_epoch_ms_gives_none_for_nothing_or_unreadable_text(value):
    assert epoch_ms(value) is None


@pytest.mark.parametrize("value", [
    "2026-10-14T10:00:00Z",                  # ISO text in UTC
    datetime(2026, 10, 14, 10, 0, 0),        # naive datetime, read as UTC
    1_791_972_000,                           # 10-digit second epoch, scaled to milliseconds
    START_MS,                                # millisecond epoch
])
def test_epoch_ms_reads_each_timestamp_form(value):
    assert epoch_ms(value) == START_MS


def test_epoch_ms_refuses_a_numeric_epoch_before_2000():
    assert epoch_ms(1000) is None
