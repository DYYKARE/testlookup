"""
Unified redaction service — single source of truth for secret + PII scrubbing.

Two modes of redaction:
  1. **Key-based** (`redact_value`, `redact_dict`): redacts dict values whose
     keys match known sensitive names.  Used by audit dashboards, API responses.
  2. **Pattern-based** (`redact_text`): regex-scrubs free-form strings (stack
     traces, error messages, log excerpts) before LLM ingestion or persistence.

PR-2: Extended to detect PII patterns (email, phone, SSN, credit card, IP)
in addition to secrets (tokens, passwords, API keys).
"""
from __future__ import annotations

import re
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("services.redaction")

# ── Sensitive key names (union of audit + prompt sets) ───────────────────────
# Matched after lowercasing and normalising hyphens → underscores.

_SECRET_KEY_NAMES: frozenset[str] = frozenset({
    # Secrets
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "api_token", "authorization", "auth_token", "access_token",
    "refresh_token", "private_key", "secret_key", "credential",
    "credentials", "cookie", "hashed_password", "jwt", "bearer",
    "smtp_password", "minio_secret_key", "webhook_secret",
    # OAuth / integration secrets. Matching here is EXACT (see
    # _redact_value), so "client_secret" was not covered by "secret" and
    # leaked through every caller of redact_dict — found by the activity
    # ledger's parameterised leak test, but the gap was equally present in
    # the audit dashboard, which redacts with this same function.
    "client_secret", "signing_secret", "personal_access_token",
    "private_token", "session_token", "id_token", "encryption_key",
    "ssh_key", "deploy_key", "webhook_token",
})

_PII_KEY_NAMES: frozenset[str] = frozenset({
    # PII (PR-2)
    "email", "email_address", "phone", "phone_number", "mobile",
    "ssn", "social_security", "social_security_number",
    "credit_card", "card_number", "cc_number",
    "dob", "date_of_birth", "address", "street_address",
    "national_id", "passport_number", "drivers_license",
})

SENSITIVE_KEYS: frozenset[str] = _SECRET_KEY_NAMES | _PII_KEY_NAMES

# What a structured LOG field loses by its name alone, whatever its value looks
# like (QA of the H3 fix): the secret names above, and the header spellings a
# request dump carries. Matched EXACTLY after lowercasing and "-" -> "_", so a
# metric or a flag that merely contains the word -- ``prompt_tokens``,
# ``token_count``, ``password_changed``, ``api_key_id`` -- is left alone. The
# PII names are not here: a log's ``address=`` is as often a host as a street,
# and PII values keep their own patterns.
LOG_SECRET_KEYS: frozenset[str] = _SECRET_KEY_NAMES | frozenset({
    "x_api_key", "set_cookie", "proxy_authorization",
    "x_api_token", "x_auth_token", "x_webhook_secret",
    # Names the suffixes below cannot reach (code review round 4).
    "access_tokens", "refresh_tokens", "webhook_url", "smtp_pass",
    "signing_key", "hmac_key", "app_secret_key_previous", "jwt_secret_key_previous",
    "passphrase", "client_secret", "session_cookie",
})

#: Names that end in a secret suffix but hold no secret: a pagination cursor.
LOG_SECRET_NAME_EXCEPTIONS: frozenset[str] = frozenset({
    "next_page_token", "page_token", "pagination_token", "next_token",
})

#: A log field whose name ENDS in one of these is a secret too: the deployment's
#: own settings are named this way (``github_token``, ``jira_api_token``,
#: ``openai_api_key``, ``postgres_password``, ``slack_webhook_url``), and none
#: was in the exact list (QA of the H3 fix). A suffix, so counters and flags
#: that merely contain the word -- ``token_count``, ``prompt_tokens``,
#: ``password_changed``, ``api_key_id`` -- still read as they are.
LOG_SECRET_SUFFIXES: tuple[str, ...] = (
    "_token", "_password", "_passwd", "_secret", "_api_key", "_apikey",
    "_secret_key", "_access_key", "_private_key", "_webhook_url",
    "_credential", "_credentials", "_passphrase",
)


def is_log_secret_name(key: object) -> bool:
    """Whether a structured log field's NAME marks its value as a secret."""
    if not isinstance(key, str):
        return False
    name = key.lower().replace("-", "_")
    if name in LOG_SECRET_NAME_EXCEPTIONS:
        return False
    return name in LOG_SECRET_KEYS or name.endswith(LOG_SECRET_SUFFIXES)


#: Secret names the lists above do not hold and no suffix reaches. Deliberately
#: short of words that are as often ordinary data in a test result: ``pass``
#: (a count), ``seed`` (a random seed), ``pin``, ``sas``, ``otp``.
_EXTRA_SECRET_KEY_NAMES: frozenset[str] = frozenset({
    "pwd", "connection_string", "conn_str", "connstr", "dsn", "cvv", "cvc",
    # "password" as other languages spell it in a config or a form field.
    "passwort", "kennwort", "contraseña", "contrasena", "mot_de_passe", "motdepasse", "senha",
    "wachtwoord", "пароль", "パスワード", "密码", "密碼", "비밀번호",
})

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

#: A name that starts like this states a fact ABOUT a secret (``has_password``,
#: ``isSecret``, ``requires_token``) and holds a flag or a count, not the secret.
_FLAG_NAME_PREFIXES: tuple[str, ...] = (
    "is_", "has_", "had_", "needs_", "requires_", "use_", "uses_", "allow_", "allows_",
    "enable_", "enabled_", "show_", "hide_", "mask_", "num_", "with_", "without_",
)


def is_sensitive_key(key: object) -> bool:
    """Whether a dict key, JSON field or form field NAME marks its value as sensitive.

    The one rule for every structured walker (``redact_dict``, ``redact_tree``,
    the evidence and ingestion sanitizers, the training exporter). They used to
    test ``name in SENSITIVE_KEYS`` — an exact match after lower-casing — so
    ``clientSecret``, ``accessToken``, ``db_password``, ``AWS_SECRET_ACCESS_KEY``,
    ``x-api-key`` and ``pwd`` all kept their values, while the log and
    HTTP-exchange redactors already caught them.

    A name is sensitive when, lower-cased with ``-`` read as ``_``, either as
    written or split at its camelCase boundaries (``clientSecret`` →
    ``client_secret``), it is in :data:`SENSITIVE_KEYS`, is one of the extra
    names above, or is a log secret name (:func:`is_log_secret_name`: the header
    spellings and the ``_token`` / ``_password`` / ``_secret`` … suffixes).
    Counters, flags and cursors that only contain such a word
    (``prompt_tokens``, ``token_count``, ``password_changed``, ``api_key_id``,
    ``next_page_token``) are not, and neither is a flag about a secret
    (``has_password``, ``isSecret``, ``requires_token``).
    """
    if not isinstance(key, str) or not key:
        return False
    plain = key.lower().replace("-", "_")
    snake = _CAMEL_BOUNDARY.sub("_", key).lower().replace("-", "_")
    for name in dict.fromkeys((plain, snake)):
        if name in LOG_SECRET_NAME_EXCEPTIONS or name.startswith(_FLAG_NAME_PREFIXES):
            return False
        if name in SENSITIVE_KEYS or name in _EXTRA_SECRET_KEY_NAMES or is_log_secret_name(name):
            return True
    return False

# ── Regex patterns for free-form text scrubbing ─────────────────────────────

# Schemes whose name stays visible in front of a redacted Authorization
# credential. Any other first word is taken as part of the credential: a raw
# key sent with no scheme looks just like an unknown scheme's name.
_AUTH_SCHEMES = (
    "Basic|Bearer|Digest|Negotiate|NTLM|Kerberos|Token|ApiKey|"
    "AWS4-HMAC-SHA256|DPoP|HOBA|Mutual|OAuth|SCRAM-SHA-1|SCRAM-SHA-256|vapid"
)

# An Authorization header's value, whatever the scheme (QA of the H3 fix).
_AUTHORIZATION_HEADER = re.compile(
    # The name, also inside Proxy-Authorization and a WSGI HTTP_AUTHORIZATION
    # key; the closing quote of a dict or JSON key; ":" or "="; and the
    # opening quote of a quoted value.
    r"(?P<head>(?<![A-Za-z0-9])Authorization(?:\\?[\"'])?[ \t]*[:=][ \t]*"
    r"(?P<open>\\?[\"'])?)"
    r"(?P<scheme>(?:" + _AUTH_SCHEMES + r")[ \t]+)?"
    # The credential runs to the value's closing quote or, unquoted, to the
    # end of the line. (A backreference to a group that took no part never
    # matches, so the lookahead cannot stop an unquoted value.)
    r"(?:(?!(?P=open))[^\r\n])+",
    re.IGNORECASE,
)

# ``name=value`` / ``name: value`` heuristics. They recognise a secret by the WORD before it, so they also fire on
# prose ("Password: reset flow works"). Right for failure text and logs; wrong for a short label that is shown and
# grouped on, which is why :func:`redact_credential_shapes` leaves them out.
_ASSIGNMENT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # API keys (common formats)
    (re.compile(r"(api[_-]?key\s*[:=]\s*)['\"]?[^\s'\",]{4,}['\"]?", re.IGNORECASE), r"\1[REDACTED]"),
    # Generic tokens
    (re.compile(r"(token\s*[:=]\s*)['\"]?[^\s'\",]{4,}['\"]?", re.IGNORECASE), r"\1[REDACTED]"),
    # Passwords
    (re.compile(r"(password\s*[:=]\s*)['\"]?[^\s'\",]{4,}['\"]?", re.IGNORECASE), r"\1[REDACTED]"),
    # Secret keys
    (re.compile(r"(secret[_-]?key\s*[:=]\s*)['\"]?[A-Za-z0-9\-_]{10,}['\"]?", re.IGNORECASE), r"\1[REDACTED]"),
]

_CREDENTIAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Bearer tokens
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-_\.]{20,}", re.IGNORECASE), r"\1[REDACTED]"),
    # Authorization headers, any scheme. The old pattern wanted 10+ characters
    # in the first token after the colon -- the scheme's name -- so
    # "Authorization: Basic dXNlcjpwYXNzd29yZA==" passed intact, as did
    # Digest, Negotiate, NTLM and Token. The credential now runs to the end of
    # the line or the closing quote, since a Digest or SigV4 credential is a
    # list of quoted, comma-separated parameters.
    (_AUTHORIZATION_HEADER, r"\g<head>\g<scheme>[REDACTED]"),
    # A Slack or Teams incoming-webhook URL is itself the credential: anyone
    # holding it can post to the channel (QA of the H3 fix).
    (re.compile(r"(hooks\.slack\.com/(?:services|workflows|triggers)/)[^\s'\"<>]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(\.webhook\.office\.com/webhookb2/)[^\s'\"<>]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(outlook\.office(?:365)?\.com/webhook/)[^\s'\"<>]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(discord(?:app)?\.com/api/webhooks/)[^\s'\"<>]+", re.IGNORECASE), r"\1[REDACTED]"),
    # Teams Workflows (Power Automate) URLs carry the credential as sig=, on
    # logic.azure.com and on the newer powerplatform.com host (QA round 4).
    (
        re.compile(
            # The gap before ``sig=`` is bounded: unbounded, every host occurrence in a long unbroken run
            # scanned to the end of the run, which is quadratic in attacker-controlled text.
            r"((?:\.logic\.azure\.com|\.powerplatform\.com)[^\s'\"<>]{0,2048}?[?&]sig=)[^\s&'\"<>]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Cookies frequently contain session credentials and must be removed even
    # when their values do not resemble long random tokens.
    (re.compile(r"((?:Set-)?Cookie:\s*)[^\r\n]+", re.IGNORECASE), r"\1[REDACTED]"),
    *_ASSIGNMENT_PATTERNS,
    # AWS-style keys
    (re.compile(r"((?:AKIA|ASIA)[A-Z0-9]{16})"), "[REDACTED_AWS_KEY]"),
    # JWT tokens (three base64 segments separated by dots)
    (re.compile(r"eyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"), "[REDACTED_JWT]"),
    # Credentials recognised by their own prefix: this product's API keys and SCIM tokens, GitHub
    # and GitLab tokens, provider keys, a Fernet ciphertext, an authenticator enrolment URI and a
    # report share link. Each needs its prefix at a word start and a long unbroken tail, so an
    # ordinary identifier ("scim_group_members_user_id_fkey", "sk-learn") is left alone. The product's own
    # tokens are 43 characters after the prefix.
    (re.compile(r"(?<![A-Za-z0-9_])(?:qai_|scim_)[A-Za-z0-9_-]{40,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_)[A-Za-z0-9]{30,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:github_pat_)[A-Za-z0-9_]{30,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:glpat-)[A-Za-z0-9_-]{20,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])(?:sk-)[A-Za-z0-9_-]{20,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])gAAAAA[A-Za-z0-9_-]{40,}={0,2}"), "[REDACTED]"),
    # Other providers' tokens, by their published prefixes: Slack (bot, user, app), Stripe secret
    # and restricted keys, Hugging Face, npm, PyPI and Google API keys.
    (re.compile(r"(?<![A-Za-z0-9_-])xox[abeprs]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])xapp-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{30,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])pypi-AgE[A-Za-z0-9_-]{50,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"), "[REDACTED]"),
    # Azure storage: the account key of a connection string and the signature of a SAS.
    (re.compile(r"(AccountKey=)[A-Za-z0-9+/]{20,}={0,2}"), r"\1[REDACTED]"),
    (re.compile(r"(SharedAccessSignature=)[^\s;'\"<>]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"([?&]sig=)[A-Za-z0-9%+/=_-]{16,}"), r"\1[REDACTED]"),
    # A PEM private key, on several lines or with its line breaks written as ``\n`` (the form it
    # takes inside JSON). The body is bounded, so a BEGIN line with no END costs a fixed scan.
    (
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY-----[\s\S]{0,16384}?-----END (?:[A-Z0-9]+ ){0,3}PRIVATE KEY-----"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"(otpauth://)[^\s'\"<>]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(/shared/reports/)[A-Za-z0-9_-]{16,}"), r"\1[REDACTED]"),
    # Connection strings with passwords: ``scheme://user:password@host``. The user part may be empty
    # (``redis://:password@host``). Neither part may contain whitespace and both are bounded: the earlier
    # ``[^:]+:[^@]{4,}@`` ran from every ``://`` to the end of the text when no ``@`` followed, which is
    # quadratic in attacker-controlled text, and it could bridge unrelated lines.
    (re.compile(r"(://[^:@/\s]{0,255}:)[^@\s]{4,512}(@)"), r"\1[REDACTED]\2"),
]

def _phone_or_number(match: re.Match[str]) -> str:
    """``[REDACTED_PHONE]`` for a match written like a phone number; the text itself for a bare digit run."""
    text = match.group(0)
    start = match.start()
    written_with_plus = start > 0 and match.string[start - 1] == "+"
    return text if text.isdigit() and not written_with_plus else _PHONE_PLACEHOLDER


_PHONE_PLACEHOLDER = "[REDACTED_PHONE]"

# ── Identifiers recognised by a checksum or a strict format, not by shape alone ──
#
# The heuristics below are US-shaped: a card is four groups of four digits, a phone number is
# North American. These three add what a European, Indian or Brazilian suite also carries, each
# accepted only when it VALIDATES, so a build number or a timestamp is not taken for one.

#: A card number written without the 4-4-4-4 grouping: 13 to 19 digits, optionally separated, that
#: starts like a card (Visa 4, Mastercard 51-55 / 2221-2720, Amex 34 / 37, Discover 6) and passes Luhn.
_CARD_CANDIDATE = re.compile(r"(?<![\w.-])(?:\d[ -]?){12,18}\d(?![\w-])")
_CARD_PREFIX = re.compile(r"^(?:4|5[1-5]|2[2-7]|3[47]|6)")
#: An IBAN, compact or in groups of four: two letters, two check digits, 11 to 30 more characters.
_IBAN_CANDIDATE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9])")
#: An international phone number: "+", then 9 to 15 digits with the usual separators between them.
#: Nine, not E.164's minimum of seven: a short "+1234567" is as often a count or a diff as a number.
#: Between digits: one space, dot or hyphen, or a bracket with the space that goes with it. Not a space
#: followed by a hyphen: "+1234567 -12" is a diff summary.
_E164_CANDIDATE = re.compile(r"(?<![\w+])\+\d(?:(?:[ .-]| ?\(|\) ?)?\d){8,14}(?![\w-])")


def _luhn_valid(digits: str) -> bool:
    total, double = 0, False
    for char in reversed(digits):
        value = ord(char) - 48
        if double:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
        double = not double
    return total % 10 == 0


def _card_or_number(match: re.Match[str]) -> str:
    text = match.group(0)
    digits = "".join(char for char in text if char.isdigit())
    if 13 <= len(digits) <= 19 and _CARD_PREFIX.match(digits) and _luhn_valid(digits):
        return "[REDACTED_CC]"
    return text


def _iban_or_text(match: re.Match[str]) -> str:
    text = match.group(0)
    compact = text.replace(" ", "")
    if not 15 <= len(compact) <= 34:
        return text
    rearranged = compact[4:] + compact[:4]
    remainder = 0
    for char in rearranged:
        number = ord(char) - 48 if char.isdigit() else ord(char) - 55
        remainder = (remainder * (100 if number > 9 else 10) + number) % 97
    return REDACTED if remainder == 1 else text


def _redact_validated_identifiers(text: str) -> str:
    """Card numbers (Luhn), IBANs (mod 97) and international phone numbers, in that order."""
    text = _CARD_CANDIDATE.sub(_card_or_number, text)
    text = _IBAN_CANDIDATE.sub(_iban_or_text, text)
    return _E164_CANDIDATE.sub(_PHONE_PLACEHOLDER, text)


# PII heuristics (PR-2). An email address is identified by its ``@`` and
# domain; the others match digit runs and dotted quads by shape alone.
_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Email addresses
    # The lookbehind anchors a match to the START of a local-part run. It matches exactly what the bare
    # pattern matched (a leftmost match always began there), but a run with no ``@`` is now scanned once
    # instead of once per character, which was quadratic in attacker-controlled text.
    (re.compile(r"(?<![a-zA-Z0-9._%+\-])[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"), "[REDACTED_EMAIL]"),
    # Phone numbers (US/international formats). A bare run of ten digits is a number, not a phone number: epoch
    # seconds, a byte count, a line number and a build id all have that shape, and masking them cost every stored
    # error message its timestamps (``_phone_or_number`` keeps a match that has no separator, bracket or ``+``).
    (re.compile(r"\b(\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b"), "[REDACTED_PHONE]"),
    # SSN (xxx-xx-xxxx or xxx xx xxxx)
    (re.compile(r"\b\d{3}[-\s]\d{2}[-\s]\d{4}\b"), "[REDACTED_SSN]"),
    # Credit card numbers (4 groups of 4 digits). Never any part of a UUID: a uuid4 whose first three groups happen
    # to be all digits ("05982379-5519-4289-a773-…") reads as 16 digits, and so does one whose last two are
    # ("…-4ae1-9193-192975115072"); masking either broke stored ids. The lookbehinds refuse a match that starts at a
    # UUID's fourth or fifth group, the lookahead one that ends where the rest of a UUID follows.
    (
        re.compile(
            r"(?<![0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-)"
            r"(?<![0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-)"
            r"\b\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}\b"
            r"(?!(?:-[0-9a-fA-F]{4}){1,3}-[0-9a-fA-F]{12}\b)"
        ),
        "[REDACTED_CC]",
    ),
    # IPv4 addresses
    (re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_IP]"),
]

# Credentials recognisable by their own shape or marker (a JWT's segments, ``scheme://user:pass@``, a webhook URL,
# ``Bearer <token>``), without the word heuristics above. See redact_credential_shapes.
_SHAPE_CREDENTIAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    pattern for pattern in _CREDENTIAL_PATTERNS if pattern not in _ASSIGNMENT_PATTERNS
]
_EMAIL_PATTERN: tuple[re.Pattern[str], str] = next(
    pattern for pattern in _PII_PATTERNS if pattern[1] == "[REDACTED_EMAIL]"
)

# Every pattern, for free text whose shape nothing constrains (agent evidence,
# error excerpts, stored run data).
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = _CREDENTIAL_PATTERNS + _PII_PATTERNS

# What a log message gets: patterns that recognise what they redact by a marker
# (``Bearer``, ``password=``, ``://user:pass@``, a JWT's three segments, an
# email's ``@``), never by shape alone. See redact_log_message.
_LOG_MESSAGE_PATTERNS: list[tuple[re.Pattern[str], str]] = _CREDENTIAL_PATTERNS + [
    pattern for pattern in _PII_PATTERNS if pattern[1] == "[REDACTED_EMAIL]"
]

# Compiled pattern for quick key-name content check (used for string values
# whose *key* didn't match but whose *content* might contain secrets).
_SENSITIVE_CONTENT_PATTERN = re.compile(
    r"(password|secret|token|api_key|credential|private_key|bearer|authorization)",
    re.IGNORECASE,
)

# Redaction placeholder — consistent across all paths.
REDACTED = "[REDACTED]"

_MAX_RECURSION_DEPTH = 10


# ── Public API ───────────────────────────────────────────────────────────────

def redact_text(text: str) -> str:
    """Redact secret-like patterns from free-form text.

    Safe for error messages, stack traces, and log excerpts.
    """
    if not text:
        return text
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        if replacement == _PHONE_PLACEHOLDER:
            result = pattern.sub(_phone_or_number, result)
        else:
            result = pattern.sub(replacement, result)
    result = _redact_validated_identifiers(result)
    return result


def redact_credential_shapes(text: str, *, emails: bool = True) -> str:
    """Remove credentials a short label can carry, and nothing a label legitimately says.

    For display text that is also a grouping key (a step name, a CI job name, a branch): only patterns that
    recognise a credential by its own shape. No ``password: ...`` word heuristics and no phone, SSN, card or IPv4
    shapes, all of which rewrite ordinary names (``Password: reset flow``, ``build 4155550100``, ``v1.2.3.4``).
    ``emails`` controls the one personal-data pattern; pass False for a field whose purpose is to name a person.
    """
    if not text:
        return text
    result = text
    for pattern, replacement in _SHAPE_CREDENTIAL_PATTERNS:
        result = pattern.sub(replacement, result)
    if emails:
        result = _EMAIL_PATTERN[0].sub(_EMAIL_PATTERN[1], result)
    return result


def redact_log_message(text: str) -> str:
    """Redact credentials and email addresses from a log message.

    A log message is operational text: byte counts, epoch seconds, build
    numbers, run ids shaped like ``NNN-NNN-NNNN``, version strings and host
    addresses. The phone, SSN, card and IPv4 heuristics in :func:`redact_text`
    match those by shape and destroy them -- ``processed 1234567890 bytes``
    became ``processed [REDACTED_PHONE] bytes``, and the host in an
    ``offline_egress_blocked`` warning became ``[REDACTED_IP]``. Everything
    redacted here is recognised by a marker, so an ordinary number survives.
    """
    if not text:
        return text
    result = text
    for pattern, replacement in _LOG_MESSAGE_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_log_field(key: str, value: Any, *, free_text: bool = False) -> Any:
    """Redact one structured log field: by its name first, then by its content.

    A field named in :data:`LOG_SECRET_KEYS` is replaced whatever it holds,
    except ``None`` and a bool, which cannot carry a secret and say something
    worth keeping ("no token", "password set"); a number is replaced, since an
    OTP is one. A string gets the field's patterns: :func:`redact_log_message`
    for free text, :func:`redact_text` otherwise. A dict, list, tuple or set is
    walked and its entries get the same treatment -- a secret-named key is
    redacted however deep it sits -- and past ``_MAX_RECURSION_DEPTH`` the
    subtree is replaced, never passed through.

    A container is copied, never edited in place: it is the caller's own
    object and may outlive the log call. If nothing in it changed, it is
    returned as it was.
    """
    scrub = redact_log_message if free_text else redact_text
    return _redact_log_entry(key, value, scrub, 0)


def _redact_log_entry(
    key: object, value: Any, scrub: Callable[[str], str], depth: int
) -> Any:
    if is_log_secret_name(key) and value is not None and not isinstance(value, bool):
        return REDACTED
    if isinstance(value, (bytes, bytearray)):
        # The renderer decodes bytes after redaction has run, so
        # b"password=..." reached the log intact (QA of the H3 fix).
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        scrubbed = scrub(value)
        return value if scrubbed == value else scrubbed
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        if depth >= _MAX_RECURSION_DEPTH:
            return REDACTED
        return _redact_log_container(value, scrub, depth + 1)
    return value


def _redact_log_container(value: Any, scrub: Callable[[str], str], depth: int) -> Any:
    if isinstance(value, dict):
        entries = {k: _redact_log_entry(k, v, scrub, depth) for k, v in value.items()}
        if all(entries[k] is v for k, v in value.items()):
            return value
        return entries
    items = [_redact_log_entry(None, item, scrub, depth) for item in value]
    if all(new is old for new, old in zip(items, value)):
        return value
    if isinstance(value, list):
        return items
    if isinstance(value, frozenset):
        return frozenset(items)
    if isinstance(value, set):
        return set(items)
    return tuple(items)


def redact_value(key: str, value: Any) -> Any:
    """Redact a single value if its key matches known sensitive names.

    Non-string values with sensitive keys are fully replaced.
    String values with non-sensitive keys are pattern-scrubbed.
    """
    if value is None:
        return None
    if is_sensitive_key(key):
        return REDACTED
    if isinstance(value, str):
        # Pattern-scrub even if key doesn't match
        if _SENSITIVE_CONTENT_PATTERN.search(value):
            return redact_text(value)
        return redact_text(value)
    return value


def redact_dict(data: dict | None, *, _depth: int = 0) -> dict | str | None:
    """Recursively redact sensitive values in a dict.

    - Keys named like a secret or personal data (``is_sensitive_key``) → value replaced with REDACTED.
    - String values → run through ``redact_text`` for pattern-based scrubbing.
    - Nested dicts and lists are handled recursively (max depth 10).
    """
    if not data:
        return data
    if _depth >= _MAX_RECURSION_DEPTH:
        # Fail closed. A depth cap must never return an unredacted subtree.
        logger.warning(
            "redact_dict: max recursion depth %d reached — redacting subtree",
            _MAX_RECURSION_DEPTH,
        )
        return REDACTED

    result: dict[str, Any] = {}
    for key, value in data.items():
        if is_sensitive_key(key):
            result[key] = REDACTED
        elif isinstance(value, str):
            result[key] = redact_text(value)
        elif isinstance(value, dict):
            result[key] = redact_dict(value, _depth=_depth + 1)
        elif isinstance(value, list):
            result[key] = [_redact_nested(item, _depth + 1) for item in value[:100]]
        else:
            result[key] = value
    return result


def _redact_nested(value: Any, depth: int) -> Any:
    """Redact nested dict/list values and replace capped subtrees."""
    if depth >= _MAX_RECURSION_DEPTH:
        return REDACTED
    if isinstance(value, dict):
        return redact_dict(value, _depth=depth)
    if isinstance(value, list):
        return [_redact_nested(item, depth + 1) for item in value[:100]]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_for_llm(text: str) -> str:
    """Convenience wrapper: redact text before sending to an LLM."""
    return redact_text(text)
