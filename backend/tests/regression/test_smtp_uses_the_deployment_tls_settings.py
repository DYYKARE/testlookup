"""Every SMTP connection uses the deployment's CA bundle and TLS switch.

``HTTP_CA_BUNDLE`` / ``HTTP_VERIFY_TLS`` are where an operator adds a corporate
CA or turns verification off. None of the five SMTP call sites read them.
"""
from __future__ import annotations

import ast
import ssl
from pathlib import Path

import pytest

from app.core.config import settings
from app.services.notification import email_service
from app.services.notification.email_service import smtp_tls_options

APP = Path(email_service.__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _fresh_contexts():
    email_service._smtp_tls_context.cache_clear()
    yield
    email_service._smtp_tls_context.cache_clear()


def test_by_default_certificates_and_host_names_are_checked(monkeypatch) -> None:
    monkeypatch.setattr(settings, "HTTP_CA_BUNDLE", "")
    monkeypatch.setattr(settings, "HTTP_VERIFY_TLS", True)
    context = smtp_tls_options()["tls_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True


def test_the_switch_turns_verification_off(monkeypatch) -> None:
    monkeypatch.setattr(settings, "HTTP_CA_BUNDLE", "")
    monkeypatch.setattr(settings, "HTTP_VERIFY_TLS", False)
    context = smtp_tls_options()["tls_context"]
    assert context.verify_mode == ssl.CERT_NONE and context.check_hostname is False


def test_a_ca_bundle_is_added_and_verification_stays_on(monkeypatch, tmp_path) -> None:
    import certifi

    bundle = tmp_path / "corp-ca.pem"
    first = Path(certifi.where()).read_text(encoding="utf-8").split("-----END CERTIFICATE-----")[0]
    bundle.write_text(first + "-----END CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setattr(settings, "HTTP_CA_BUNDLE", str(bundle))
    monkeypatch.setattr(settings, "HTTP_VERIFY_TLS", False)  # the bundle wins, as for HTTP

    context = smtp_tls_options()["tls_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    assert context.cert_store_stats()["x509_ca"] >= 1


def _smtp_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "aiosmtplib"
        and node.func.attr in ("send", "SMTP")
    ]


def test_every_smtp_connection_passes_the_options() -> None:
    found = 0
    for path in sorted(APP.rglob("*.py")):
        if "aiosmtplib" not in path.read_text(encoding="utf-8"):
            continue
        for call in _smtp_calls(path):
            found += 1
            spread = [
                kw for kw in call.keywords
                if kw.arg is None and isinstance(kw.value, ast.Call)
                and getattr(kw.value.func, "id", "") == "smtp_tls_options"
            ]
            assert spread, f"{path.relative_to(APP)}:{call.lineno} opens SMTP without smtp_tls_options()"
    assert found == 5
