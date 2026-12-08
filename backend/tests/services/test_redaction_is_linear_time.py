"""Redaction runs over uploader-controlled text, so its patterns must not be quadratic.

Any project API key can put up to 1M characters into one live event, and the redactor runs on it inline. Three
patterns used to scan from every candidate start to the end of a long unbroken run (the e-mail local part, the
connection-string password, the Power Automate ``sig=`` gap): 100 KB cost 12 s of event-loop time. This file pins
both halves of the fix: hostile input is fast, and what is redacted has not changed.
"""
import re
import time

import pytest

from app.services import rag_redaction_service, redaction_service, token_shape_pass
from app.services.redaction_service import redact_log_message, redact_text

#: Seeds that made (or would make) a pattern rescan a run: character-class runs with no terminator, and
#: repeated candidate starts for every marker the patterns key on.
SEEDS = [
    "A", "1.", "1-", "a.", "a@", "a@a.", "@", "://", "://a:", "://a:bbbb", ".logic.azure.com", ".powerplatform.com?",
    "Bearer ", "Authorization: ", "token=", "password=", "api_key=", "Cookie: ", "eyJ" + "a" * 20 + ".", "AKIA",
    "hooks.slack.com/services/", " ", "\t", "0", "1 ", "(", "+1-", "a b",
]
SIZE = 200_000
BUDGET_SECONDS = 4.0  # measured worst case is about 0.7 s; quadratic behaviour is tens of seconds at this size


def _fill(seed: str, size: int = SIZE) -> str:
    return (seed * (size // len(seed) + 1))[:size]


@pytest.mark.parametrize("seed", SEEDS)
def test_redact_text_is_fast_on_hostile_runs(seed):
    text = _fill(seed)
    started = time.perf_counter()
    redact_text(text)
    redact_log_message(text)
    assert time.perf_counter() - started < BUDGET_SECONDS, f"redaction is superlinear on a run of {seed!r}"


def _module_patterns(module):
    found = []

    def walk(value):
        if isinstance(value, re.Pattern):
            found.append(value)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    for name in dir(module):
        walk(getattr(module, name))
    return list({id(p): p for p in found}.values())


@pytest.mark.parametrize("module", [redaction_service, rag_redaction_service, token_shape_pass], ids=lambda m: m.__name__)
def test_no_pattern_in_a_redaction_module_doubles_badly(module):
    """Every compiled pattern, every seed: doubling the input must not quadruple the time."""
    patterns = _module_patterns(module)
    assert patterns, "no compiled patterns found; the scan needs updating"
    for pattern in patterns:
        for seed in SEEDS:
            small, large = _fill(seed, 20_000), _fill(seed, 40_000)
            t0 = time.perf_counter()
            pattern.sub("", small)
            t_small = time.perf_counter() - t0
            t0 = time.perf_counter()
            pattern.sub("", large)
            t_large = time.perf_counter() - t0
            # 0.5 s at 40 KB is two orders of magnitude above a linear pattern and well below a quadratic one.
            assert t_large < 0.5, f"{module.__name__}: {pattern.pattern[:60]!r} took {t_large:.2f}s on {seed!r} (20 KB: {t_small:.2f}s)"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("mail jane.doe+ci@example.co.uk now", "mail [REDACTED_EMAIL] now"),
        ("x%y_z-1@sub.example.org", "[REDACTED_EMAIL]"),
        ("<a@b.io>,<c@d.io>", "<[REDACTED_EMAIL]>,<[REDACTED_EMAIL]>"),
        ("no at sign here.example.com", "no at sign here.example.com"),
        ("postgresql://app:s3cretpw@db.internal:5432/x", "postgresql://app:[REDACTED]@db.internal:5432/x"),
        ("amqp://guest:p%40ss/word@mq/", "amqp://guest:[REDACTED]@mq/"),
        ("redis://:hunter2222@cache:6379/0", "redis://:[REDACTED]@cache:6379/0"),
        ("see https://example.com/a:b and later mail me @home", "see https://example.com/a:b and later mail me @home"),
        (
            "https://prod-1.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?api-version=1&sig=SIGVALUE123",
            "https://prod-1.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?api-version=1&sig=[REDACTED]",
        ),
    ],
)
def test_what_is_redacted_is_unchanged(text, expected):
    assert redact_text(text) == expected


def test_rag_email_pattern_still_matches_addresses():
    pattern = next(p for p in _module_patterns(rag_redaction_service) if "@" in p.pattern)
    assert pattern.sub("[E]", "contact jane.doe@example.com, or .odd@example.org") == "contact [E], or [E]"
