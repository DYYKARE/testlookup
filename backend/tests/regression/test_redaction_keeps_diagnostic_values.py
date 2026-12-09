"""Redaction keeps the values an engineer needs to read a failure.

Was: three shape heuristics masked ordinary diagnostic text in everything
stored from a result upload.

* The IPv6 shape (hex groups and colons) matched every time of day, so
  ``started 10:15:30`` became ``started [REDACTED]`` and each timestamp inside
  a stored error message or stack trace was lost.
* The phone rule matched any ten-digit run: epoch seconds, byte counts, line
  numbers and build ids became ``[REDACTED_PHONE]``.
* ``token: '}'`` in a ``SyntaxError`` was read as a credential assignment.

Now a colon run is masked only when it parses as an IPv6 address, a phone
number needs a separator, a bracket or a ``+``, and an assignment whose value
has no letter or digit is left alone. Real addresses, phone numbers and
credentials are still masked.
"""
from __future__ import annotations

import pytest

from app.services.ingestion_sanitization import _redact_free_text, sanitize_test_result_payload
from app.services.privacy_service import sanitize_for_llm, sanitize_for_persistence
from app.services.redaction_service import REDACTED, redact_text

KEPT = [
    "started 10:15:30 at 2026-12-07T10:15:30Z",
    "pool-1-thread-2 12:00:01.123 ERROR timeout after 00:00:30",
    "elapsed 1:02:03 ratio 16:9:1 slice [1:2:3]",
    "epoch 1733566530 wrote 4155551234 bytes at line 1234567890",
    "build 2026120701 finished",
    "SyntaxError: unexpected token: '}'",
    "Unexpected token: ; near line 3",
    "std::vector<int> v; Foo::bar(); a::b",
    "commit 9fceb02d0ae598e95dc970b74767f19372d61af8",
]

MASKED = [
    ("peer fe80::1ff:fe23:4567:890a refused", "fe80::1ff:fe23:4567:890a"),
    ("addr 2001:db8:85a3:0:0:8a2e:370:7334 down", "2001:db8:85a3:0:0:8a2e:370:7334"),
    ("listening on [::1]:8080", "::1"),
    ("host fd00::5 unreachable", "fd00::5"),
    ("call 415-555-1234 now", "415-555-1234"),
    ("call (415) 555-1234 now", "555-1234"),
    ("call +14155551234 now", "14155551234"),
    ("call 415.555.1234 now", "415.555.1234"),
    ("token: abc123secret", "abc123secret"),
    ('password = "hunter2"', "hunter2"),
    ("api_key=sk_live_zqxw", "sk_live_zqxw"),
]


@pytest.mark.parametrize("text", KEPT)
def test_diagnostic_text_is_stored_as_written(text: str) -> None:
    assert _redact_free_text(text) == text
    assert sanitize_for_persistence(text) == text
    assert sanitize_for_llm(text) == text


@pytest.mark.parametrize(("text", "secret"), MASKED)
def test_addresses_phone_numbers_and_credentials_are_still_masked(text: str, secret: str) -> None:
    stored = _redact_free_text(text)
    assert secret not in stored and "[REDACTED" in stored


def test_a_result_upload_keeps_its_timestamps_and_loses_its_address() -> None:
    payload = sanitize_test_result_payload({
        "test_name": "t", "status": "failed",
        "error_message": "12:00:01.123 connect to fe80::1ff:fe23:4567:890a failed at 1733566530",
    })
    assert payload["error_message"] == f"12:00:01.123 connect to {REDACTED} failed at 1733566530"


def test_ten_bare_digits_are_a_number() -> None:
    assert redact_text("1733566530") == "1733566530"
    assert redact_text("555-123-4567") == "[REDACTED_PHONE]"
