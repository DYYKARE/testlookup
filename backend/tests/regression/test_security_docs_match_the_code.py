"""Figures and endpoint claims in the security and compliance pages are checked against the code.

The compliance guide said access tokens last 12 hours (30 minutes), that SCIM
has no ``/Groups`` or discovery endpoints (it has both), and the threat model
said every redaction placeholder is ``[REDACTED]`` (there are eight).
"""
from __future__ import annotations

import re
from pathlib import Path

from app.core.config import Settings
from app.routers import scim

ROOT = Path(__file__).resolve().parents[3]
COMPLIANCE = (ROOT / "user-guide" / "compliance.md").read_text(encoding="utf-8")
THREAT_MODEL = (ROOT / "THREAT_MODEL.md").read_text(encoding="utf-8")
SECURITY = (ROOT / "architecture" / "SECURITY.md").read_text(encoding="utf-8")


def _default(name: str):
    return Settings.model_fields[name].default


def test_the_access_token_lifetime_is_the_configured_default() -> None:
    minutes = _default("JWT_ACCESS_TOKEN_EXPIRE_MINUTES")
    assert f"Access tokens default to {minutes} minutes" in COMPLIANCE
    assert "720 minutes" not in COMPLIANCE and "defaults to 12 hours" not in COMPLIANCE
    assert f"lasts {_default('JWT_REFRESH_TOKEN_EXPIRE_DAYS')} days" in COMPLIANCE


def test_the_scim_surface_is_stated_as_it_is() -> None:
    paths = {route.path for route in scim.router.routes}
    for resource in ("/Groups", "/ServiceProviderConfig", "/ResourceTypes", "/Schemas"):
        assert any(path.endswith(resource) for path in paths), resource
    assert "no `/Groups` endpoint" not in COMPLIANCE
    assert "`/Users`, `/Groups` and the discovery endpoints" in COMPLIANCE


def test_app_env_is_not_claimed_to_default_to_production() -> None:
    assert _default("APP_ENV") == "development"
    assert "production environment by default" not in COMPLIANCE
    assert "the setting itself defaults to `development`" in COMPLIANCE


def test_every_redaction_placeholder_is_listed() -> None:
    source = (ROOT / "backend" / "app" / "services" / "redaction_service.py").read_text(encoding="utf-8")
    placeholders = set(re.findall(r"\[REDACTED(?:_[A-Z_]+)?\]", source))
    assert len(placeholders) >= 8
    missing = sorted(p for p in placeholders if f"`{p}`" not in THREAT_MODEL)
    assert not missing, missing
    assert "Placeholder is always `[REDACTED]`" not in THREAT_MODEL


def test_the_revocation_write_path_is_described_per_environment() -> None:
    from app.core import token_revocation

    assert token_revocation._durable_required.__code__.co_consts  # the function the page describes exists
    assert "The write path is still best-effort" not in SECURITY
    assert "a failed PostgreSQL\n  write raises and the handler answers 503" in SECURITY


def test_named_call_sites_exist() -> None:
    for module in ("services/ingestion.py", "services/ingestion_sanitization.py"):
        assert module in COMPLIANCE
        text = (ROOT / "backend" / "app" / module).read_text(encoding="utf-8")
        assert "sanitize_for_persistence" in text, module
    assert "call site in `routers/ingest.py`" not in COMPLIANCE
