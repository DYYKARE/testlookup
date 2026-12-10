"""A graded report of the security-relevant configuration.

The start-up check covered secrets and a few production warnings. Nothing told
an operator that the instance was running in development mode, with the API
documentation open, with token revocation failing open or with plaintext
datastore links, and nothing could be handed to an auditor as evidence of how
the instance is configured.

:func:`evaluate` reads ``Settings`` only (no database, no network) and returns
one :class:`Check` per item. Levels:

* ``pass``: configured the safer way.
* ``note``: an optional hardening that is off; a choice, not a fault.
* ``warn``: a setting that weakens the instance.
* ``fail``: the start-up check already refuses this in production and staging.

``SECURITY_BASELINE=strict`` makes the process refuse to start on every
``fail`` and on each ``warn`` marked ``strict``. It is off by default so that
an upgrade never stops an install that started yesterday.

A check names settings, never their values: the report is safe to paste into
a ticket.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

PASS, NOTE, WARN, FAIL = "pass", "note", "warn", "fail"
LEVELS = (FAIL, WARN, NOTE, PASS)

_THIS_MACHINE = {"localhost", "127.0.0.1", "::1", ""}


@dataclass(frozen=True)
class Check:
    id: str
    level: str
    summary: str
    remediation: str = ""
    #: A ``warn`` that ``SECURITY_BASELINE=strict`` refuses to start with.
    strict: bool = False


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _database_link(settings: Any) -> Check:
    url = settings.DATABASE_URL or ""
    try:
        query = {k.lower(): v[-1].lower() for k, v in parse_qs(urlsplit(url).query).items()}
    except ValueError:
        query = {}
    encrypted = query.get("ssl") in {"require", "verify-ca", "verify-full", "true"} or query.get(
        "sslmode"
    ) in {"require", "verify-ca", "verify-full"}
    if encrypted or _host(url) in _THIS_MACHINE:
        return Check("datastore.postgres_tls", PASS, "The PostgreSQL link is encrypted or stays on this machine.")
    return Check(
        "datastore.postgres_tls", WARN,
        "The PostgreSQL link does not ask for TLS.",
        "Add ssl=require (or sslmode=require) to DATABASE_URL, or keep the link on a network only the stack can reach.",
    )


def _redis_link(settings: Any) -> Check:
    url = settings.REDIS_URL or ""
    if url.lower().startswith("rediss://") or _host(url) in _THIS_MACHINE:
        return Check("datastore.redis_tls", PASS, "The Redis/Valkey link is encrypted or stays on this machine.")
    return Check(
        "datastore.redis_tls", WARN,
        "The Redis/Valkey link is plaintext; it carries task arguments and session state.",
        "Use a rediss:// REDIS_URL, or keep the link on a network only the stack can reach.",
    )


def _switch(
    check_id: str, on: bool, *, safe_when: bool, good: str, bad: str, fix: str,
    level: str = WARN, strict: bool = False,
) -> Check:
    if on == safe_when:
        return Check(check_id, PASS, good)
    return Check(check_id, level, bad, fix, strict=strict and level == WARN)


def evaluate(settings: Any) -> list[Check]:
    """Every check, worst first."""
    production_like = settings.APP_ENV in ("production", "staging")
    checks: list[Check] = []

    if production_like:
        checks.append(Check("environment", PASS, f"APP_ENV is {settings.APP_ENV}: the start-up checks run."))
    else:
        checks.append(Check(
            "environment", WARN,
            "APP_ENV is development: the production start-up checks do not run and development conveniences are allowed.",
            "Set APP_ENV=production (or staging) on any instance that holds real data.",
            strict=True,
        ))

    for number, message in enumerate(settings.validate_production_secrets(), start=1):
        critical = message.startswith("CRITICAL")
        text = message.split(":", 1)[1].strip() if ":" in message else message
        checks.append(Check(f"startup.{number}", FAIL if critical else WARN, text, "See the message."))

    checks.append(_switch(
        "auth.revocation_fail_open", settings.AUTH_REVOCATION_FAIL_OPEN, safe_when=False,
        good="A revoked token is refused even when the revocation store is unreachable.",
        bad="AUTH_REVOCATION_FAIL_OPEN is on: a revoked token keeps working while the revocation store is down.",
        fix="Unset AUTH_REVOCATION_FAIL_OPEN.", strict=True,
    ))
    checks.append(_switch(
        "auth.dev_auto_login", settings.DEV_AUTO_LOGIN_ENABLED, safe_when=False,
        good="Development auto-login is off.",
        bad="DEV_AUTO_LOGIN_ENABLED is on.",
        fix="Unset DEV_AUTO_LOGIN_ENABLED.", strict=True,
    ))
    checks.append(_switch(
        "auth.insecure_dev_secrets", settings.ALLOW_INSECURE_DEV_SECRETS, safe_when=False,
        good="Placeholder secrets are not accepted.",
        bad="ALLOW_INSECURE_DEV_SECRETS is on: the published placeholder secrets are accepted.",
        fix="Unset ALLOW_INSECURE_DEV_SECRETS and generate the secrets.", strict=True,
    ))
    checks.append(_switch(
        "auth.mfa_breakglass", settings.MFA_BREAKGLASS_ENABLED, safe_when=False,
        good="The MFA break-glass path is off.",
        bad="MFA_BREAKGLASS_ENABLED is on: an administrator can sign in without a second factor.",
        fix="Turn MFA_BREAKGLASS_ENABLED off once the lock-out it was needed for is resolved.",
    ))
    checks.append(_switch(
        "api.docs", bool(settings.API_DOCS_ENABLED) and production_like, safe_when=False,
        good="The interactive API documentation is off, or this is not a production instance.",
        bad="API_DOCS_ENABLED is on: the full route list and schemas are served to signed-in users.",
        fix="Set API_DOCS_ENABLED=false unless the documentation is needed on this instance.",
        strict=True,
    ))
    checks.append(_switch(
        "mail.smtp_tls", settings.SMTP_TLS, safe_when=True,
        good="Outbound mail asks for TLS.",
        bad="SMTP_TLS is off: reset links and notifications travel to the relay unencrypted.",
        fix="Set SMTP_TLS=true.",
    ))
    checks.append(_database_link(settings))
    checks.append(_redis_link(settings))

    optional = (
        ("session.absolute_lifetime", settings.SESSION_ABSOLUTE_LIFETIME_HOURS > 0,
         "Sessions end a set time after sign-in.",
         "A session lasts for as long as it is refreshed.", "Set SESSION_ABSOLUTE_LIFETIME_HOURS."),
        ("api_keys.scopes_required", settings.API_KEY_REQUIRE_SCOPES,
         "New API keys must name their scopes.",
         "A new API key may be created with full access.", "Set API_KEY_REQUIRE_SCOPES=true."),
        ("api_keys.max_lifetime", settings.API_KEY_MAX_LIFETIME_DAYS > 0,
         "New API keys expire.",
         "A new API key may be created without an expiry.", "Set API_KEY_MAX_LIFETIME_DAYS."),
        ("governance.interactive_session", settings.GOVERNANCE_REQUIRES_INTERACTIVE_SESSION,
         "Release overrides and gate-policy changes need a signed-in person.",
         "An API key can override a release verdict or change gate policy.",
         "Set GOVERNANCE_REQUIRES_INTERACTIVE_SESSION=true."),
        ("governance.second_approver", settings.QUARANTINE_APPROVER_MUST_DIFFER,
         "A quarantine request is approved by someone other than its author.",
         "The author of a quarantine request can approve it.", "Set QUARANTINE_APPROVER_MUST_DIFFER=true."),
        ("privacy.erasure_ledger", bool((settings.ERASURE_LEDGER_DIR or "").strip()),
         "Completed erasures are recorded outside the database.",
         "Restoring a backup brings erased people back with no record that they were erased.",
         "Set ERASURE_LEDGER_DIR to a directory outside your backups."),
        ("knowledge.url_allowlist", settings.KNOWLEDGE_URL_ALLOWLIST_REQUIRED,
         "Knowledge URLs are limited to the allow-list.",
         "Knowledge URLs may point at any public host.", "Set KNOWLEDGE_URL_ALLOWLIST_REQUIRED=true."),
    )
    for check_id, on, good, bad, fix in optional:
        checks.append(_switch(check_id, bool(on), safe_when=True, good=good, bad=bad, fix=fix, level=NOTE))

    return sorted(checks, key=lambda c: LEVELS.index(c.level))


def report(settings: Any) -> dict[str, Any]:
    """The checks with a count per level, as the administrator route returns them."""
    checks = evaluate(settings)
    return {
        "baseline": settings.SECURITY_BASELINE,
        "summary": {level: sum(1 for c in checks if c.level == level) for level in LEVELS},
        "checks": [asdict(c) for c in checks],
    }


def strict_refusals(settings: Any) -> list[Check]:
    """What ``SECURITY_BASELINE=strict`` refuses to start with; [] when the baseline is off."""
    if settings.SECURITY_BASELINE != "strict":
        return []
    return [c for c in evaluate(settings) if c.level == FAIL or (c.level == WARN and c.strict)]
