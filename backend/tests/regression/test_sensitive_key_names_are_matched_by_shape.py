"""Structured redactors recognise a secret's key however it is spelled.

Was: ``redact_dict``, ``redact_tree``, the evidence sanitizer, the live-event
sanitizer and the training exporter tested ``name in SENSITIVE_KEYS`` — an
exact match after lower-casing. ``clientSecret``, ``accessToken``,
``db_password``, ``AWS_SECRET_ACCESS_KEY``, ``x-api-key`` and ``pwd`` kept their
values, although the log and HTTP-exchange redactors (suffix and camelCase
rules) already caught them.

Now every walker asks ``redaction_service.is_sensitive_key``.
"""
from __future__ import annotations

import pytest

from app.services import ingestion_sanitization
from app.services.evidence_sanitizer import sanitize_persistence_payload
from app.services.redaction_service import REDACTED, is_sensitive_key, redact_dict, redact_value
from app.services.retention_export_content import redact_tree

SECRET_NAMES = [
    "clientSecret", "client_secret", "accessToken", "access-token", "refreshToken", "idToken",
    "pwd", "db_password", "DB_PASSWORD", "dbPassword", "AWS_SECRET_ACCESS_KEY", "awsSecretAccessKey",
    "x-api-key", "X-Api-Key", "apiKey", "API_KEY", "openai_api_key", "githubToken", "jira_api_token",
    "slackWebhookUrl", "privateKey", "ssh_private_key", "connectionString", "connection_string", "dsn",
    "Passwort", "contraseña", "mot_de_passe", "senha", "пароль", "パスワード", "密码", "passphrase", "cvv",
    "password", "token", "secret", "authorization", "Set-Cookie",
]
#: Names that contain a secret word but hold a count, a flag, an id or a cursor.
PLAIN_NAMES = [
    "prompt_tokens", "completion_tokens", "token_count", "tokenCount", "password_changed", "passwordChangedAt",
    "api_key_id", "apiKeyId", "next_page_token", "nextPageToken", "page_token", "pagination_token",
    "seed", "pass", "passed", "pin", "key", "primary_key", "sort_key", "cache_key", "keyboard", "name",
    "duration_ms", "status", "author", "secretary", "tokens", "is_secret", "has_password",
    "hasPassword", "isSecret", "requires_token", "use_api_key", "mask_password", "num_secret",
]


@pytest.mark.parametrize("name", SECRET_NAMES)
def test_a_secret_name_is_recognised(name: str) -> None:
    assert is_sensitive_key(name) is True


@pytest.mark.parametrize("name", PLAIN_NAMES)
def test_a_name_that_only_contains_the_word_is_not(name: str) -> None:
    assert is_sensitive_key(name) is False


@pytest.mark.parametrize("name", [None, 7, "", b"password", ("password",)])
def test_a_key_that_is_not_a_name_is_not_sensitive(name: object) -> None:
    assert is_sensitive_key(name) is False


@pytest.mark.parametrize("name", SECRET_NAMES)
def test_every_structured_walker_redacts_it(name: str) -> None:
    value = "zqxw-not-a-shape-any-pattern-knows"
    assert redact_value(name, value) == REDACTED
    assert redact_dict({"outer": {name: value}, "list": [{name: value}]}) == {
        "outer": {name: REDACTED}, "list": [{name: REDACTED}],
    }
    assert redact_tree({"outer": {name: value}}) == {"outer": {name: REDACTED}}
    sanitized, _stats = sanitize_persistence_payload({"outer": {name: value}})
    assert sanitized == {"outer": {name: REDACTED}}
    assert ingestion_sanitization.sanitize_test_result_payload(
        {"test_name": "t", "status": "passed", "parameters": {name: value}, name: value},
    ) | {"parameters": {name: REDACTED}, name: REDACTED} == ingestion_sanitization.sanitize_test_result_payload(
        {"test_name": "t", "status": "passed", "parameters": {name: value}, name: value},
    )


@pytest.mark.parametrize("name", PLAIN_NAMES)
def test_plain_names_keep_their_values(name: str) -> None:
    assert redact_dict({name: 12, "nested": {name: True}}) == {name: 12, "nested": {name: True}}
    assert redact_tree({name: 12}) == {name: 12}
