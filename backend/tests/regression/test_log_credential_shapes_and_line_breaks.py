"""Logs: the product's own credential shapes are redacted, and one call is one line.

Log redaction recognised a credential by the word in front of it (``Bearer``,
``password=``). A token logged on its own -- an API key, a SCIM token, a GitHub
token inside an error from a provider -- passed unchanged. In text mode a line
break in a ``%s`` argument started a second, well-formed line.
"""

from __future__ import annotations

import pytest

from app.core.logging_config import _single_line_event
from app.services.redaction_service import redact_log_field, redact_log_message

# Built by concatenation so that no literal in this file reads as a credential.
SAMPLES = {
    "api key": "qai_" + "Ab3x" * 11,
    "scim token": "scim_" + "Zx9k" * 11,
    "github token": "ghp_" + "Sentinel" * 5,
    "github fine-grained token": "github_pat_" + "Sentinel_" * 5,
    "gitlab token": "glpat-" + "aB3dE5" * 4,
    "provider key": "sk-" + "proj1234" * 4,
    "fernet ciphertext": "gAAAAAB" + "mZ4x" * 20,
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_a_token_is_redacted_in_a_message_and_in_a_field(name: str) -> None:
    secret = SAMPLES[name]
    assert secret not in redact_log_message(f"provider said: {secret} is invalid")
    assert secret not in redact_log_field("detail", f"got {secret}", free_text=True)
    assert secret not in redact_log_field("value", secret)
    assert secret not in str(redact_log_field("extra", {"note": [f"x {secret}"]}))


def test_an_authenticator_uri_and_a_share_link_lose_their_secret() -> None:
    seed = "JBSWY3DP" + "EHPK3PXP"
    assert seed not in redact_log_message(f"otpauth://totp/TL:a?secret={seed}&issuer=TL")
    token = "tok3n" * 8
    out = redact_log_message(f"GET /api/v1/shared/reports/{token} 200")
    assert token not in out and "/shared/reports/" in out


@pytest.mark.parametrize(
    "text",
    [
        "relation scim_group_members_user_id_fkey violates a constraint",
        "pip install sk-learn-contrib",
        "task_id=qai_migration_step_2",
        "processed 1234567890 bytes at 10:15:30",
    ],
)
def test_ordinary_identifiers_are_kept(text: str) -> None:
    assert redact_log_message(text) == text


def test_a_line_break_in_a_message_does_not_start_a_new_line() -> None:
    forged = "AI analysis for: test_a\n2026-12-09 [warning] Sign-in refused (user_id=FORGED)\r\x1b[2K"
    event = _single_line_event(None, "info", {"event": forged, "count": 1})["event"]
    assert "\n" not in event and "\r" not in event and "\x1b" not in event
    assert "\\n" in event and "FORGED" in event


def test_a_message_without_control_characters_is_unchanged() -> None:
    record = {"event": "run 12 finished: 3 failed", "exception": "Traceback\n  File x"}
    assert _single_line_event(None, "info", dict(record)) == record


def test_text_mode_installs_the_single_line_processor() -> None:
    import inspect

    from app.core import logging_config

    source = inspect.getsource(logging_config)
    assert source.count("append(_single_line_event)") == 2
    assert "if not use_json:" in source
