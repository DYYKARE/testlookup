"""Card numbers, IBANs and international phone numbers are recognised by validation.

Was: personal-data detection was US-shaped. A card had to be four groups of
four digits (an Amex number, or one written without separators in another
grouping, passed), an IBAN was not recognised at all, and a phone number had
to be North American.

Now three detectors accept a candidate only when it validates: a 13-19 digit
number with a card prefix that passes the Luhn check, an IBAN that passes the
mod-97 check, and a "+" number of 9 to 15 digits. Validation is what keeps
timestamps, build numbers, hashes and ids out.
"""
from __future__ import annotations

import pytest

from app.services.privacy_service import sanitize_for_llm, sanitize_for_persistence
from app.services.redaction_service import redact_text

CARDS = [
    "378282246310005",            # Amex, 15 digits
    "3782 822463 10005",          # Amex 4-6-5
    "4222222222222",              # Visa, 13 digits
    "4111111111111111",           # Visa, 16 digits, no separators
    "5555555555554444",           # Mastercard
    "2223003122003222",           # Mastercard 2-series
    "6011000990139424",           # Discover
    "4111-1111-1111-1111",
]
IBANS = [
    "DE89370400440532013000", "GB82WEST12345698765432", "GB82 WEST 1234 5698 7654 32",
    "FR1420041010050500013M02606", "NL91ABNA0417164300", "BR1800360305000010009795493C1",
]
PHONES = [
    "+44 20 7946 0958", "+919876543210", "+55 (11) 91234-5678", "+49 30 901820", "+33 1 42 68 53 00",
    "+1-415-555-0100",
]
KEPT = [
    "epoch ns 1733566530123456789 and ms 1733566530123",
    "build 20261209.12345678 finished",
    "sha 9fceb02d0ae598e95dc970b74767f19372d61af8",
    "uuid 05982379-5519-4289-a773-123456789012",
    "order AB12CDEF34567890 shipped",                 # IBAN-shaped, fails mod 97
    "DE89370400440532013001 is not an IBAN",          # one digit off
    "378282246310006 fails the card check digit",     # Amex-shaped, Luhn fails
    "tz +0530, version 1.2.3+20261209, diff +1234567 -12",
    "ratio 4:3, 1000000000000 bytes, id 9999999999999999999999",
]


@pytest.mark.parametrize("card", CARDS)
def test_a_valid_card_number_is_masked_in_any_grouping(card: str) -> None:
    for redact in (redact_text, sanitize_for_persistence, sanitize_for_llm):
        stored = redact(f"paid with {card} today")
        assert card not in stored and "[REDACTED_CC]" in stored


@pytest.mark.parametrize("iban", IBANS)
def test_a_valid_iban_is_masked(iban: str) -> None:
    stored = redact_text(f"refund to {iban} pending")
    assert iban not in stored and "[REDACTED]" in stored


@pytest.mark.parametrize("phone", PHONES)
def test_an_international_phone_number_is_masked(phone: str) -> None:
    stored = redact_text(f"call {phone} now")
    assert phone not in stored and "[REDACTED_PHONE]" in stored


@pytest.mark.parametrize("text", KEPT)
def test_numbers_that_do_not_validate_are_kept(text: str) -> None:
    assert redact_text(text) == text


def test_a_long_digit_run_costs_linear_time() -> None:
    """The candidates are bounded, so a megabyte of digits and separators is scanned once."""
    import time

    hostile = ("4111 " * 200_000) + "x"
    started = time.perf_counter()
    redact_text(hostile)
    assert time.perf_counter() - started < 5.0
