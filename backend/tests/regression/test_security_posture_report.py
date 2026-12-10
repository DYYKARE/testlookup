"""The graded security-configuration report and the opt-in strict baseline.

The start-up check covered secrets. Nothing reported development mode, open
API documentation, fail-open revocation or plaintext datastore links, and
nothing could be shown to an auditor as evidence of the configuration.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core import security_posture as posture


def _settings(**changes):
    values = dict(
        APP_ENV="production",
        SECURITY_BASELINE="off",
        AUTH_REVOCATION_FAIL_OPEN=False,
        DEV_AUTO_LOGIN_ENABLED=False,
        ALLOW_INSECURE_DEV_SECRETS=False,
        MFA_BREAKGLASS_ENABLED=False,
        API_DOCS_ENABLED=False,
        SMTP_TLS=True,
        DATABASE_URL="postgresql+asyncpg://app@db.internal.example/tl?ssl=require",
        REDIS_URL="rediss://cache.internal.example:6380/0",
        SESSION_ABSOLUTE_LIFETIME_HOURS=12,
        API_KEY_REQUIRE_SCOPES=True,
        API_KEY_MAX_LIFETIME_DAYS=90,
        GOVERNANCE_REQUIRES_INTERACTIVE_SESSION=True,
        QUARANTINE_APPROVER_MUST_DIFFER=True,
        KNOWLEDGE_URL_ALLOWLIST_REQUIRED=True,
        ERASURE_LEDGER_DIR="/var/lib/testlookup/erasure-ledger",
        validate_production_secrets=lambda: [],
    )
    values.update(changes)
    return SimpleNamespace(**values)


def _level(settings, check_id: str) -> str:
    return next(c.level for c in posture.evaluate(settings) if c.id == check_id)


def test_a_hardened_instance_passes_everything():
    assert {c.level for c in posture.evaluate(_settings())} == {"pass"}


@pytest.mark.parametrize(
    ("change", "check_id", "level"),
    [
        ({"APP_ENV": "development"}, "environment", "warn"),
        ({"AUTH_REVOCATION_FAIL_OPEN": True}, "auth.revocation_fail_open", "warn"),
        ({"DEV_AUTO_LOGIN_ENABLED": True}, "auth.dev_auto_login", "warn"),
        ({"ALLOW_INSECURE_DEV_SECRETS": True}, "auth.insecure_dev_secrets", "warn"),
        ({"MFA_BREAKGLASS_ENABLED": True}, "auth.mfa_breakglass", "warn"),
        ({"API_DOCS_ENABLED": True}, "api.docs", "warn"),
        ({"SMTP_TLS": False}, "mail.smtp_tls", "warn"),
        ({"DATABASE_URL": "postgresql+asyncpg://app@db.internal.example/tl"}, "datastore.postgres_tls", "warn"),
        ({"REDIS_URL": "redis://cache.internal.example:6379/0"}, "datastore.redis_tls", "warn"),
        ({"SESSION_ABSOLUTE_LIFETIME_HOURS": 0}, "session.absolute_lifetime", "note"),
        ({"API_KEY_REQUIRE_SCOPES": False}, "api_keys.scopes_required", "note"),
        ({"API_KEY_MAX_LIFETIME_DAYS": 0}, "api_keys.max_lifetime", "note"),
        ({"GOVERNANCE_REQUIRES_INTERACTIVE_SESSION": False}, "governance.interactive_session", "note"),
        ({"QUARANTINE_APPROVER_MUST_DIFFER": False}, "governance.second_approver", "note"),
        ({"KNOWLEDGE_URL_ALLOWLIST_REQUIRED": False}, "knowledge.url_allowlist", "note"),
        ({"ERASURE_LEDGER_DIR": ""}, "privacy.erasure_ledger", "note"),
    ],
)
def test_each_weaker_setting_is_reported_at_its_level(change, check_id, level):
    assert _level(_settings(**change), check_id) == level


def test_a_link_that_stays_on_this_machine_is_not_reported():
    local = _settings(DATABASE_URL="postgresql+asyncpg://app@localhost/tl", REDIS_URL="redis://127.0.0.1:6379/0")
    assert _level(local, "datastore.postgres_tls") == "pass"
    assert _level(local, "datastore.redis_tls") == "pass"


def test_api_documentation_outside_production_is_not_a_finding():
    assert _level(_settings(APP_ENV="development", API_DOCS_ENABLED=True), "api.docs") == "pass"


def test_the_start_up_messages_are_carried_in_with_their_severity():
    settings = _settings(validate_production_secrets=lambda: [
        "CRITICAL: JWT_SECRET_KEY is set to the default",
        "WARNING: /metrics is served without authentication",
    ])
    by_id = {c.id: c for c in posture.evaluate(settings)}
    assert by_id["startup.1"].level == "fail" and "JWT_SECRET_KEY" in by_id["startup.1"].summary
    assert by_id["startup.2"].level == "warn"
    # Worst first.
    assert [c.level for c in posture.evaluate(settings)][:2] == ["fail", "warn"]


def test_the_report_never_carries_a_setting_value():
    secret_url = "postgresql+asyncpg://app:hunter2-not-a-real-one@db.internal.example/tl"
    text = str(posture.report(_settings(DATABASE_URL=secret_url, REDIS_URL="redis://:pw-xyz@cache.example/0")))
    assert "hunter2" not in text and "pw-xyz" not in text and "db.internal.example" not in text


def test_the_report_counts_every_level():
    out = posture.report(_settings(APP_ENV="development", SMTP_TLS=False, API_KEY_REQUIRE_SCOPES=False))
    assert out["baseline"] == "off"
    assert out["summary"]["warn"] == 2 and out["summary"]["note"] == 1 and out["summary"]["fail"] == 0
    assert sum(out["summary"].values()) == len(out["checks"])


def test_the_baseline_refuses_nothing_unless_it_is_strict():
    weak = _settings(APP_ENV="development", AUTH_REVOCATION_FAIL_OPEN=True)
    assert posture.strict_refusals(weak) == []


def test_strict_refuses_the_marked_warnings_and_every_failure_but_not_the_rest():
    weak = _settings(
        SECURITY_BASELINE="strict",
        AUTH_REVOCATION_FAIL_OPEN=True,
        API_DOCS_ENABLED=True,
        SMTP_TLS=False,                      # a warning strict does not refuse
        API_KEY_REQUIRE_SCOPES=False,        # a note
        REDIS_URL="redis://cache.internal.example:6379/0",
        validate_production_secrets=lambda: ["CRITICAL: APP_SECRET_KEY is set to the default"],
    )
    assert sorted(c.id for c in posture.strict_refusals(weak)) == [
        "api.docs", "auth.revocation_fail_open", "startup.1",
    ]


def test_strict_lets_a_hardened_instance_start():
    assert posture.strict_refusals(_settings(SECURITY_BASELINE="strict")) == []


def test_the_real_settings_default_to_reporting_only():
    from app.core.config import Settings, settings

    assert Settings.model_fields["SECURITY_BASELINE"].default == "off"
    out = posture.report(settings)
    assert set(out["summary"]) == {"fail", "warn", "note", "pass"}


@pytest.mark.asyncio
async def test_the_route_is_for_administrators_and_returns_the_report():
    from app.routers import app_settings as route

    out = await route.read_security_posture(current_user=SimpleNamespace(id=1))

    assert {"baseline", "summary", "checks"} <= set(out)
    path = next(r for r in route.router.routes if r.path.endswith("/security-posture"))
    guards = [d.call.__qualname__ for d in path.dependant.dependencies]
    assert any("require_role" in g for g in guards), guards
