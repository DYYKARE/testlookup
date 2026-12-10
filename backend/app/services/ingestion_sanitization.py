"""Shared privacy normalization for persisted test-result failure evidence."""
from __future__ import annotations

import json
import math
import ipaddress
import re
from collections.abc import Mapping
from typing import Any

from app.services.privacy_service import sanitize_for_persistence
from app.services.redaction_service import REDACTED, SENSITIVE_KEYS, is_sensitive_key


_FAILURE_TEXT_FIELDS = ("error_message", "stack_trace")
_STRUCTURED_JSON_FIELDS = frozenset({"original_data", "payload"})
_IDENTITY_STRING_LIMITS = {
    "build_number": 100,
    "class_name": 500,
    "event_type": 50,
    "project_id": 255,
    "run_id": 255,
    "session_id": 255,
    "status": 50,
    "suite_name": 500,
    "test_case_id": 255,
    "test_name": 1_000,
    "type": 50,
}
_IDENTITY_INTEGER_LIMITS = {
    "duration_ms": (0, 2_147_483_647),
    "timestamp_ms": (0, 9_007_199_254_740_991),
    "total_tests": (0, 2_147_483_647),
}
_SENSITIVE_EVENT_KEYS = SENSITIVE_KEYS | frozenset({
    "proxy_authorization",
    "x_api_key",
    "x_api_token",
    "x_auth_token",
    "x_webhook_secret",
})
_MAX_NESTING_DEPTH = 10
_MAX_COLLECTION_ITEMS = 1_000
_MAX_KEY_LENGTH = 255
_MAX_TOTAL_NODES = 10_000
_MAX_TOTAL_TEXT_CHARS = 1_000_000
_MAX_TEXT_LENGTH = 100_000
LIVE_SANITIZATION_VERSION = 1
LIVE_SANITIZATION_VERSION_FIELD = "_m11_sanitization_version"

_SECRET_ASSIGNMENT_RE = re.compile(
    r'''(?i)\b(password|passwd|pwd|token|api[_-]?key|secret(?:[_-]?key)?|'''
    r'''credentials?)\s*([:=])\s*'''
    r'''(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)'''
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(proxy-authorization|authorization)(\s*:\s*)"
    r"(basic|bearer)(\s+)[^\s,;]+"
)
_AUTH_ASSIGNMENT_RE = re.compile(
    r'''(?i)\b(proxy[_-]?authorization|authorization)\s*([:=])\s*'''
    r'''(?!(?:basic|bearer)\b)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)'''
)
_IPV6_RE = re.compile(
    r"(?<![0-9a-f:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![0-9a-f:])",
    re.IGNORECASE,
)
_REDACTION_PLACEHOLDERS = frozenset({
    REDACTED,
    "[REDACTED_AWS_KEY]",
    "[REDACTED_CC]",
    "[REDACTED_EMAIL]",
    "[REDACTED_IP]",
    "[REDACTED_JWT]",
    "[REDACTED_PHONE]",
    "[REDACTED_SSN]",
})


def strip_nul_bytes(value: Any, _depth: int = 0) -> Any:
    """Return ``value`` with every NUL character removed from its strings.

    PostgreSQL text and JSONB cannot hold U+0000 (SQLSTATE 22021), so one NUL
    anywhere in a result -- typically captured binary output in a stack
    trace -- rejected the whole row. The row was then missing from the run:
    a FAILED test with a NUL in its message vanished and the run read 100%
    passed (E2E 2026-10-10). Dict keys are cleaned too; nesting deeper than
    the sanitizer's own limit is left as is for it to bound.
    """
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if _depth > _MAX_NESTING_DEPTH:
        return value
    if isinstance(value, Mapping):
        return {
            strip_nul_bytes(k, _depth + 1): strip_nul_bytes(v, _depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [strip_nul_bytes(v, _depth + 1) for v in value]
    return value


def _normalized_key(key: object) -> str:
    return str(key).strip().lower().replace("-", "_")


def validate_live_identifier(field: str, value: object) -> str:
    """Return an identifier safe for Redis keys/envelopes or reject it."""
    limit = _IDENTITY_STRING_LIMITS[field]
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"invalid {field}")
    if not value.isprintable():
        raise ValueError(f"invalid {field}")
    return value


def _sanitize_text(
    value: str,
    *,
    depth: int,
    budget: list[int],
    require_json: bool = False,
) -> str:
    if len(value) > _MAX_TEXT_LENGTH:
        return REDACTED

    stripped = value.strip()
    if stripped.startswith("[REDACTED"):
        if stripped in _REDACTION_PLACEHOLDERS:
            return _take_text_budget(value, budget)
        return REDACTED
    if stripped.startswith(("{", "[")):
        try:
            structured = json.loads(value)
        except (TypeError, ValueError):
            # JSON-looking evidence that cannot be parsed cannot be proven safe;
            # quoted secret keys also bypass free-text key/value regexes.
            return REDACTED
        else:
            if isinstance(structured, (dict, list)):
                serialized = json.dumps(
                    _sanitize_nested(
                        structured,
                        depth=depth + 1,
                        budget=budget,
                    ),
                    separators=(",", ":"),
                    sort_keys=True,
                )
                return _take_text_budget(serialized, budget)
    elif require_json:
        return REDACTED
    safe = _redact_free_text(value)
    return _take_text_budget(safe, budget)


def _redact_free_text(value: str) -> str:
    safe = _AUTH_HEADER_RE.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2)}{match.group(3)}"
            f"{match.group(4)}{REDACTED}"
        ),
        value,
    )
    safe = _AUTH_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}",
        safe,
    )
    safe = _SECRET_ASSIGNMENT_RE.sub(_redact_secret_assignment, safe)
    safe = sanitize_for_persistence(safe)
    safe = _IPV6_RE.sub(_redact_ipv6_candidate, safe)
    return safe


def _redact_secret_assignment(match: re.Match[str]) -> str:
    """``password=…`` loses its value, unless the "value" holds no letter or digit at all.

    ``SyntaxError: unexpected token: '}'`` and ``token: ;`` are a parser naming a
    punctuation mark, not a credential; masking them left the error unreadable.
    """
    text = match.group(0)
    value = text[match.end(2) - match.start():]
    if not any(char.isalnum() for char in value):
        return text
    return f"{match.group(1)}{match.group(2)}{REDACTED}"


def _redact_ipv6_candidate(match: re.Match[str]) -> str:
    """Mask a colon-separated hex run only when it IS an IPv6 address.

    The shape alone also matches every time of day (``10:15:30``), so each
    timestamp inside a stored error message or stack trace was masked. A
    candidate is an address when ``ipaddress`` parses it as one and it is not
    part of a longer word or a C++-style scope (``std::vector``, ``a::b``).
    """
    text = match.group(0)
    source, start, end = match.string, match.start(), match.end()
    before = source[start - 1] if start > 0 else ""
    after = source[end] if end < len(source) else ""
    if before.isalnum() or before == "_" or after.isalnum() or after == "_":
        return text  # part of a longer word: ``std::vector``, ``Foo::bar``
    groups = [group for group in text.split(":") if group]
    if not groups or (len(groups) <= 2 and not any(char.isdigit() for char in text)):
        return text  # ``::`` alone, or a two-name scope such as ``a::b``
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return text
    return REDACTED


def _take_text_budget(value: str, budget: list[int]) -> str:
    if len(value) > budget[1]:
        return REDACTED
    budget[1] -= len(value)
    return value


def _sanitize_nested(value: Any, *, depth: int, budget: list[int]) -> Any:
    """Recursively sanitize JSON-like values within strict depth/size budgets."""
    if budget[0] <= 0:
        return REDACTED
    budget[0] -= 1
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if -(2**63) <= value <= (2**63 - 1) else REDACTED
    if isinstance(value, float):
        return value if math.isfinite(value) else REDACTED
    if depth >= _MAX_NESTING_DEPTH:
        return REDACTED
    if isinstance(value, str):
        return _sanitize_text(value, depth=depth, budget=budget)
    if isinstance(value, Mapping):
        if len(value) > min(_MAX_COLLECTION_ITEMS, budget[0]):
            return {"_redacted": REDACTED}
        result: dict[str, Any] = {}
        for key, nested in value.items():
            key_text = _sanitize_key(key, depth=depth, budget=budget)
            if key_text in result:
                return {"_redacted": REDACTED}
            if _normalized_key(key) in _SENSITIVE_EVENT_KEYS or is_sensitive_key(key):
                result[key_text] = REDACTED
            else:
                result[key_text] = _sanitize_nested(
                    nested,
                    depth=depth + 1,
                    budget=budget,
                )
        return result
    if isinstance(value, (list, tuple)):
        if len(value) > min(_MAX_COLLECTION_ITEMS, budget[0]):
            return [REDACTED]
        return [
            _sanitize_nested(item, depth=depth + 1, budget=budget)
            for item in value
        ]
    return REDACTED


def _sanitize_key(key: object, *, depth: int, budget: list[int]) -> str:
    key_text = str(key)
    if len(key_text) > _MAX_KEY_LENGTH:
        return "_redacted"
    return _sanitize_text(key_text, depth=depth, budget=budget)


def _sanitize_identity(field: str, value: Any, budget: list[int]) -> Any:
    if value is None:
        return None
    if field in _IDENTITY_INTEGER_LIMITS:
        minimum, maximum = _IDENTITY_INTEGER_LIMITS[field]
        return (
            value
            if isinstance(value, int)
            and not isinstance(value, bool)
            and minimum <= value <= maximum
            else None
        )
    limit = _IDENTITY_STRING_LIMITS[field]
    return _take_text_budget(value[:limit], budget) if isinstance(value, str) else REDACTED


#: Tags only the server may put on a stored result. ``quarantined`` is the marker the release gate and the run
#: verdict read to set a failure aside (``release_rollup_service._is_quarantined``); it is written by
#: ``ingestion_pipeline._apply_quarantine_tags`` for tests under an approved quarantine and by nothing else. A
#: client that could supply it would exempt its own failures from the gate, so it is removed from every uploaded
#: payload, whatever the transport.
SERVER_ONLY_RESULT_TAGS: frozenset[str] = frozenset({"quarantined"})


def _is_server_only_tag(tag: object) -> bool:
    return isinstance(tag, str) and "".join(tag.split()).casefold() in SERVER_ONLY_RESULT_TAGS


def strip_server_only_tags(tags: Any) -> Any:
    """``tags`` without the server-only markers. Anything that is not a list or tuple is returned unchanged."""
    if not isinstance(tags, (list, tuple)):
        return tags
    return [tag for tag in tags if not _is_server_only_tag(tag)]


def scrub_label_text(value: str, *, emails: bool = True) -> str:
    """A short uploaded label (a step name) without the credentials it may carry.

    Labels are shown, searched and grouped on, so they get the high-precision rules only: provider token shapes
    (:func:`token_shape_pass.token_pass`) and credentials recognisable by their own shape
    (:func:`redaction_service.redact_credential_shapes`). The failure-text heuristics are not applied: they would
    rewrite ordinary names. Deterministic, so the same upload always stores the same label.
    """
    if not isinstance(value, str) or not value:
        return value
    from app.services.redaction_service import redact_credential_shapes  # noqa: PLC0415
    from app.services.token_shape_pass import token_pass  # noqa: PLC0415

    return redact_credential_shapes(token_pass(value), emails=emails)


#: The name-like fields of an uploaded result. They are shown, searched, grouped on and sent to notifications,
#: Jira and reports, and a test framework fills them from whatever the test was parametrised with.
DISPLAY_NAME_FIELDS: tuple[str, ...] = (
    "test_name", "full_name", "suite_name", "class_name", "package_name", "feature", "story", "epic",
)


def display_names(case_data: Mapping[str, Any]) -> dict[str, Any]:
    """The name-like fields of ``case_data`` as they may be stored and shown.

    A parametrised test can carry a credential in its name (``test_login[https://user:token@host]``,
    ``test_api[sk-...]``). Failure text was redacted before it was stored; the names were not. Each present
    string field goes through :func:`scrub_label_text` with e-mail addresses left alone: the high-precision
    credential shapes only, so ordinary names are not rewritten and two tests that differ by an address stay
    distinguishable.

    The test's fingerprint is NOT computed from these: it is a hash of the name as uploaded, so history,
    flaky detection and re-ingest matching are unaffected by what the display name hides.
    """
    return {
        field: scrub_label_text(value, emails=False) if isinstance(value, str) else value
        for field, value in ((name, case_data.get(name)) for name in DISPLAY_NAME_FIELDS)
    }


#: Run-level CI labels an uploader chooses freely. They are shown in the run list, searched, e-mailed and sent to
#: Jira and webhooks, and a CI system can interpolate a credential into any of them.
RUN_LABEL_FIELDS: tuple[str, ...] = ("build_number", "branch", "jenkins_job", "ci_repo", "ci_actor", "environment")


def scrub_run_label(value: Any) -> Any:
    """One run-level CI label without the credentials it may carry; a non-string is returned as it is.

    The same high-precision rules as test names (:func:`display_names`), e-mail addresses left alone. It is
    applied before the run is looked up or created, so the stored label and the key that matches a re-upload
    to its run are the same scrubbed value: a build that is uploaded twice still lands on one run.
    """
    return scrub_label_text(value, emails=False) if isinstance(value, str) else value


def sanitize_test_result_payload(payload: object, *, keep_server_tags: bool = False) -> dict[str, Any]:
    """Return a sanitized copy suitable for Redis, Mongo, or SQL persistence.

    ``keep_server_tags`` is for re-sanitizing a row the server already stored (its tags are server state, not an
    upload). Every path that handles an uploaded payload leaves it False, so a client-supplied ``quarantined``
    tag never reaches a stored result.

    Failure evidence crosses several ingestion transports and is often applied
    at more than one boundary so pre-deployment buffers and archive replays are
    safe too. The shared redactor is idempotent, making those repeated checks
    intentional and harmless.
    """
    # Before the type check, so the check narrows the stripped value (a
    # non-mapping comes back as it was and is refused below).
    payload = strip_nul_bytes(payload)
    if not isinstance(payload, Mapping):
        return {"_redacted": REDACTED}
    if len(payload) > _MAX_COLLECTION_ITEMS:
        compact: dict[str, Any] = {"_redacted": REDACTED}
        budget = [_MAX_TOTAL_NODES, _MAX_TOTAL_TEXT_CHARS]
        for field in _IDENTITY_STRING_LIMITS:
            if field in payload:
                compact[field] = _sanitize_identity(field, payload[field], budget)
        for field in _IDENTITY_INTEGER_LIMITS:
            if field in payload:
                compact[field] = _sanitize_identity(field, payload[field], budget)
        for field in _FAILURE_TEXT_FIELDS:
            if field in payload:
                compact[field] = REDACTED if payload[field] is not None else None
        return compact

    safe: dict[str, Any] = {}
    budget = [_MAX_TOTAL_NODES, _MAX_TOTAL_TEXT_CHARS]
    for raw_field, value in payload.items():
        field = _sanitize_key(raw_field, depth=0, budget=budget)
        if field in safe:
            return {"_redacted": REDACTED}
        normalized_field = _normalized_key(raw_field)
        if normalized_field in _SENSITIVE_EVENT_KEYS or is_sensitive_key(raw_field):
            safe[field] = REDACTED if value is not None else None
        elif field in _FAILURE_TEXT_FIELDS:
            if value is None:
                safe[field] = None
            elif isinstance(value, str):
                safe[field] = _sanitize_text(value, depth=0, budget=budget)
            else:
                # SQL failure columns are text. Structured values are malformed,
                # and serializing them risks creating a representation that the
                # free-text redactor does not understand, so fail closed.
                safe[field] = REDACTED
        elif field in _STRUCTURED_JSON_FIELDS:
            safe[field] = (
                _sanitize_text(
                    value,
                    depth=0,
                    budget=budget,
                    require_json=True,
                )
                if isinstance(value, str)
                else REDACTED
            )
        elif field in _IDENTITY_STRING_LIMITS or field in _IDENTITY_INTEGER_LIMITS:
            # These fields define routing, identity, or fingerprints. File and
            # live ingestion intentionally preserve them identically.
            safe[field] = _sanitize_identity(field, value, budget)
        else:
            safe[field] = _sanitize_nested(value, depth=0, budget=budget)
    if not keep_server_tags and "tags" in safe:
        safe["tags"] = strip_server_only_tags(safe["tags"])
    return safe
