"""An IPv6 address that carries an IPv4 address is judged by the address it carries.

CPython reports the NAT64 well-known prefix ``64:ff9b::/96`` and the deprecated IPv4-compatible range ``::/96``
as global whatever they embed, so ``64:ff9b::a9fe:a9fe`` (169.254.169.254 behind a NAT64 gateway) and
``::127.0.0.1`` passed both SSRF policies. The offline LLM policy already named these ranges
(``tests/regression/test_offline_rejects_ipv4_carrying_ipv6.py``); the SSRF policy had not been given them.
"""
import ipaddress

import pytest

from app.services.url_safety import (
    UnsafeTargetError,
    _embedded_ipv4,
    _integration_ip,
    _public_ip,
)

INTERNAL_V4 = ["127.0.0.1", "169.254.169.254", "10.0.0.5", "192.168.1.10", "172.16.0.9", "0.0.0.0", "100.64.0.1"]
ALWAYS_BLOCKED_V4 = ["127.0.0.1", "169.254.169.254", "0.0.0.0"]  # loopback, link-local / metadata, unspecified
PUBLIC_V4 = ["8.8.8.8", "1.1.1.1"]


def _wrap(prefix: str, v4: str) -> str:
    return str(ipaddress.IPv6Address(int(ipaddress.IPv6Address(prefix)) | int(ipaddress.IPv4Address(v4))))


CARRIERS = {"nat64-well-known": "64:ff9b::", "ipv4-compatible": "::", "ipv4-mapped": "::ffff:0:0"}


@pytest.mark.parametrize("carrier", sorted(CARRIERS))
@pytest.mark.parametrize("v4", INTERNAL_V4)
def test_an_internal_ipv4_address_is_refused_however_it_is_wrapped(carrier, v4):
    address = _wrap(CARRIERS[carrier], v4)
    with pytest.raises(UnsafeTargetError):
        _public_ip(address)
    with pytest.raises(UnsafeTargetError):
        _integration_ip(address)


@pytest.mark.parametrize("prefix", ["64:ff9b::", "64:ff9b:1::", "::", "::ffff:0:0"])
@pytest.mark.parametrize("v4", ALWAYS_BLOCKED_V4)
def test_loopback_and_metadata_stay_refused_for_an_integration_allowed_private_hosts(prefix, v4):
    with pytest.raises(UnsafeTargetError):
        _integration_ip(_wrap(prefix, v4), allow_private=True)


@pytest.mark.parametrize("address", ["2002:a9fe:a9fe::1", "2001:0:a9fe:a9fe::1"])
def test_tunnelling_ranges_are_refused_even_with_private_hosts_allowed(address):
    with pytest.raises(UnsafeTargetError):
        _integration_ip(address, allow_private=True)
    with pytest.raises(UnsafeTargetError):
        _public_ip(address)


@pytest.mark.parametrize("v4", PUBLIC_V4)
def test_a_public_host_behind_nat64_is_still_reachable(v4):
    """On an IPv6-only network with DNS64 every public IPv4 host resolves into 64:ff9b::/96."""
    address = _wrap("64:ff9b::", v4)
    assert str(_public_ip(address)) == address
    assert str(_integration_ip(address)) == address


@pytest.mark.parametrize("address", ["2606:4700:4700::1111", "2001:4860:4860::8888", "8.8.8.8"])
def test_ordinary_public_addresses_are_unaffected(address):
    assert str(_public_ip(address)) == address
    assert str(_integration_ip(address)) == address


def test_a_private_host_is_reachable_only_where_private_hosts_are_allowed():
    for address in ("10.0.0.5", "fd12::5", _wrap("64:ff9b::", "10.0.0.5")):
        with pytest.raises(UnsafeTargetError):
            _integration_ip(address)
        assert str(_integration_ip(address, allow_private=True)) == address


def test_what_counts_as_embedding():
    assert _embedded_ipv4(ipaddress.ip_address("64:ff9b::a9fe:a9fe")) == ipaddress.ip_address("169.254.169.254")
    assert _embedded_ipv4(ipaddress.ip_address("::ffff:10.0.0.5")) == ipaddress.ip_address("10.0.0.5")
    assert _embedded_ipv4(ipaddress.ip_address("2606:4700:4700::1111")) is None
    assert _embedded_ipv4(ipaddress.ip_address("8.8.8.8")) is None
