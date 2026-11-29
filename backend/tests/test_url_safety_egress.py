"""The integration egress guard, ``url_safety.egress_block_reason`` (W10 INT-01, D-5).

ONE guard for every integration base an operator (Splunk, OpenShift, Jira) or
a QA lead (per-project GitHub / GitLab) configures and the server then sends a
credential to. It refuses non-global addresses by default and allows a private
on-premises origin only when an instance operator lists that exact origin.
Loopback, link-local (169.254.169.254: cloud metadata) and unspecified
addresses remain blocked even when listed. A host that does not resolve is
accepted at setup and fails closed in the connection-time transport.

The four ``_ssrf_block_reason`` cases moved here from
``tests/services/test_github_checks_service.py`` when the function moved
(regression review/github-checks-service, 2026-06-02: ``api_base_url`` is
QA_LEAD-configurable and the PAT is sent to it, so an unguarded base is an
SSRF read primitive). ``github_checks_service._ssrf_block_reason`` stays
importable under its old name and IS this function: five modules import it
and ~40 tests patch it per module.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.core.config import settings
from app.services import github_checks_service as gh
from app.services import url_safety


def _addrinfo(ip: str):
    return [(2, 1, 6, "", (ip, 0))]


def test_the_old_name_is_the_same_object():
    assert gh._ssrf_block_reason is url_safety.egress_block_reason
    assert "egress_block_reason" in url_safety.__all__


@pytest.mark.asyncio
@pytest.mark.parametrize("url,ip", [
    ("http://169.254.169.254/x", "169.254.169.254"),  # cloud metadata (link-local)
    ("http://127.0.0.1/x", "127.0.0.1"),               # loopback
    ("http://0.0.0.0/x", "0.0.0.0"),                   # unspecified
    ("http://[::1]/x", "::1"),                         # IPv6 loopback (bracketed)
    ("http://[fe80::1]/x", "fe80::1"),                 # IPv6 link-local
    ("http://224.0.0.1/x", "224.0.0.1"),               # multicast
])
async def test_dangerous_targets_are_blocked(url, ip):
    with patch.object(url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo(ip)):
        reason = await url_safety.egress_block_reason(url)
    assert reason == f"blocked_target:{ip}"


@pytest.mark.asyncio
async def test_a_name_resolving_to_loopback_is_blocked():
    """A DNS name is resolved, not trusted: localhost-by-another-name is refused."""
    with patch.object(url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("127.0.0.1")):
        assert await url_safety.egress_block_reason("https://splunk.corp.example:8089") == "blocked_target:127.0.0.1"


@pytest.mark.asyncio
async def test_any_dangerous_answer_blocks_a_mixed_resolution():
    answers = _addrinfo("10.0.0.5") + _addrinfo("169.254.169.254")
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://ghe.corp",
    ), patch.object(url_safety.socket, "getaddrinfo", lambda *a, **k: answers):
        assert await url_safety.egress_block_reason(
            "https://ghe.corp/api/v3",
            scope=url_safety.IntegrationScope.GITHUB,
        ) == "blocked_target:169.254.169.254"


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["140.82.112.3", "172.65.251.78"])
async def test_public_hosts_are_allowed(ip):
    with patch.object(url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo(ip)):
        assert await url_safety.egress_block_reason(f"http://{ip}/x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["10.0.0.5", "192.168.1.10", "172.16.4.2", "fd00::5"])
async def test_unlisted_non_global_hosts_are_blocked(ip):
    with patch.object(settings, "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB", ""), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo(ip)
    ):
        reason = await url_safety.egress_block_reason(
            "https://ghe.corp.example/api/v3",
            scope=url_safety.IntegrationScope.GITHUB,
        )
    assert reason == f"blocked_target:{ip}"


@pytest.mark.asyncio
async def test_exact_operator_origin_allows_private_host_and_api_path():
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://ghe.corp.example:8443",
    ), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("10.0.0.5")
    ):
        reason = await url_safety.egress_block_reason(
            "https://ghe.corp.example:8443/api/v3/repos/acme/app",
            scope=url_safety.IntegrationScope.GITHUB,
        )
    assert reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://ghe.corp.example:8443/api/v3",
        "https://ghe.corp.example/api/v3",
        "https://other.corp.example:8443/api/v3",
    ],
)
async def test_private_allowlist_requires_exact_scheme_host_and_port(url):
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://ghe.corp.example:8443",
    ), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("10.0.0.5")
    ):
        assert await url_safety.egress_block_reason(
            url, scope=url_safety.IntegrationScope.GITHUB
        ) == "blocked_target:10.0.0.5"


@pytest.mark.asyncio
async def test_private_approval_is_limited_to_its_integration_type():
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://shared.corp.example",
    ), patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITLAB",
        "",
    ), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("10.0.0.5")
    ):
        github = await url_safety.egress_block_reason(
            "https://shared.corp.example/api/v3",
            scope=url_safety.IntegrationScope.GITHUB,
        )
        gitlab = await url_safety.egress_block_reason(
            "https://shared.corp.example/api/v4",
            scope=url_safety.IntegrationScope.GITLAB,
        )
    assert github is None
    assert gitlab == "blocked_target:10.0.0.5"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "future-integration"])
async def test_missing_or_unknown_scope_is_public_only(scope):
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://ghe.corp.example",
    ), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("10.0.0.5")
    ):
        reason = await url_safety.egress_block_reason(
            "https://ghe.corp.example/api/v3", scope=scope
        )
    assert reason == "blocked_target:10.0.0.5"


@pytest.mark.asyncio
async def test_allowlist_never_approves_loopback():
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://ghe.corp.example",
    ), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("127.0.0.1")
    ):
        reason = await url_safety.egress_block_reason(
            "https://ghe.corp.example/api/v3",
            scope=url_safety.IntegrationScope.GITHUB,
        )
    assert reason == "blocked_target:127.0.0.1"


@pytest.mark.asyncio
async def test_allowlist_never_approves_multicast():
    with patch.object(
        settings,
        "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
        "https://ghe.corp.example",
    ), patch.object(
        url_safety.socket, "getaddrinfo", lambda *a, **k: _addrinfo("224.0.0.1")
    ):
        reason = await url_safety.egress_block_reason(
            "https://ghe.corp.example/api/v3",
            scope=url_safety.IntegrationScope.GITHUB,
        )
    assert reason == "blocked_target:224.0.0.1"


@pytest.mark.asyncio
async def test_a_non_resolving_host_is_allowed():
    def _boom(*a, **k):
        raise OSError("name resolution failed")

    with patch.object(url_safety.socket, "getaddrinfo", _boom):
        assert await url_safety.egress_block_reason("https://ghe.invalid.example/x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "https:///api/v3",
        "https://user:pass@ghe.example/api/v3",
        "https://ghe.example/api/v3#@127.0.0.1",
    ],
)
async def test_a_url_without_a_host_is_invalid(url):
    assert await url_safety.egress_block_reason(url) == "invalid_url"


@pytest.mark.asyncio
async def test_integration_and_public_policies_both_default_to_public_only():
    with patch.object(url_safety.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 443))]):
        assert await url_safety.egress_block_reason("https://10.0.0.5/x") == "blocked_target:10.0.0.5"
        safe, reason = url_safety.is_safe_public_url("https://10.0.0.5/x")
    assert safe is False and "non-public" in reason
