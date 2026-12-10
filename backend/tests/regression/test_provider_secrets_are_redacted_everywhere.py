"""The central redactor recognises the secret formats the stricter passes already knew.

Persistence, logs, model prompts and reports use ``redaction_service``. It had
no rule for Slack, Stripe, Hugging Face, npm, PyPI or Google keys, temporary
AWS keys, Azure storage keys and signatures, or PEM private keys; those shapes
were known only to passes used on a few paths.
"""
from __future__ import annotations

import time

import pytest

from app.services.privacy_service import sanitize_for_llm, sanitize_for_persistence
from app.services.redaction_service import redact_log_message, redact_text

# Built by concatenation so that no literal in this file reads as a credential.
PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "BKcwggSjAgEAAoIBAQC7" * 6
SECRETS = {
    "slack bot token": "xoxb-" + "1234567890-" * 2 + "AbCdEfGhIjKlMnOp",
    "slack app token": "xapp-" + "1-A0123456789-" + "abcdef0123456789",
    "stripe secret key": "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "stripe restricted key": "rk_" + "test_" + "51H8xYz2eZvKYlo2C0aBcDeF",
    "hugging face token": "hf_" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "npm token": "npm_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "pypi token": "pypi-AgE" + "IcHlwaS5vcmc" * 6,
    "google api key": "AIza" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY",
    "temporary aws key id": "ASIA" + "IOSFODNN7EXAMPLE",
}


@pytest.mark.parametrize("name", sorted(SECRETS))
@pytest.mark.parametrize("scrub", [redact_text, redact_log_message, sanitize_for_persistence, sanitize_for_llm])
def test_a_provider_token_is_removed_by_every_entry_point(name: str, scrub) -> None:
    secret = SECRETS[name]
    out = scrub(f"request failed with credential {secret} (see run 4821)")
    assert secret not in out and "see run 4821" in out


def test_an_azure_account_key_and_a_signature_are_removed() -> None:
    key = "Zm9vYmFyYmF6" * 6 + "=="
    connection = f"DefaultEndpointsProtocol=https;AccountName=tlstore;AccountKey={key};EndpointSuffix=core.windows.net"
    out = redact_text(connection)
    assert key not in out and "AccountName=tlstore" in out and "EndpointSuffix=core.windows.net" in out
    signature = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6%3D"
    url = f"https://tlstore.blob.core.windows.net/c/report.zip?sv=2024-01-01&sr=b&sig={signature}&se=2026-12-31"
    out = redact_text(url)
    assert signature not in out and "sv=2024-01-01" in out and "se=2026-12-31" in out


@pytest.mark.parametrize("label", ["PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "OPENSSH PRIVATE KEY"])
@pytest.mark.parametrize("newline", ["\n", "\\n"])
def test_a_private_key_block_is_removed_whole(label: str, newline: str) -> None:
    lines = [PEM_BODY[i:i + 64] for i in range(0, len(PEM_BODY), 64)]
    block = newline.join([f"-----BEGIN {label}-----", *lines, f"-----END {label}-----"])
    out = redact_text(f"loaded key:{newline}{block}{newline}done")
    assert "BEGIN" not in out and lines[0] not in out and lines[-1] not in out
    assert out.startswith("loaded key:") and out.endswith("done")


@pytest.mark.parametrize("text", [
    "-----BEGIN CERTIFICATE-----\nMIIDdzCCAl+gAwIBAgIE\n-----END CERTIFICATE-----",
    "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYI\n-----END PUBLIC KEY-----",
    "ran npm_config_registry and hf_hub_download in sk_live_mode",
    "AIDA and AROA are prefixes of IAM ids, not secrets: AROAEXAMPLEROLEID0000",
    "xoxo and xapp are not tokens; pypi-server 2.1 started",
    "signature mismatch at offset 42; ?sig=short",
])
def test_text_that_only_looks_similar_is_kept(text: str) -> None:
    assert redact_text(text) == text


def test_unclosed_key_headers_cost_linear_time() -> None:
    hostile = ("-----BEGIN RSA PRIVATE KEY-----\n" + "A" * 200 + "\n") * 2000
    started = time.perf_counter()
    redact_text(hostile)
    assert time.perf_counter() - started < 3.0
