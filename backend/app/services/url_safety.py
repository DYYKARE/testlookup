"""Shared SSRF guard for server-side fetches of customer-supplied URLs.

Any code path that takes a URL from a user (webhook target, knowledge-source
URL, connector base URL) and fetches it *server-side* is an SSRF sink: the
attacker picks the host, our server makes the request from inside the trust
boundary. Without a guard they can reach cloud metadata (169.254.169.254),
loopback admin ports (127.0.0.1:6379 Redis, :8000 the app itself), or any
RFC1918 host the pod can route to, and exfiltrate the response.

This module is the single source of truth for "is this URL safe to fetch".
It was originally inlined in ``webhook_service``; extracted here so
``connectors/url_connector`` (and future connectors) share one implementation
instead of each growing a subtly-different copy.

The check is intentionally a *resolve-then-classify* guard, not a string
denylist: a denylist misses ``0x7f.0.0.1``, ``2130706433``, IPv6-mapped
forms, and DNS names that resolve to private space. We resolve the host and
reject if ANY resolved address is private / loopback / link-local / reserved /
multicast / unspecified.

Two policies (W10)
------------------

* **Public only** -- ``is_safe_public_url`` / ``assert_public_url`` /
  ``PublicOnlyAsyncHTTPTransport``: for a URL any user or QA lead types that
  the server then POSTs data to (outbound webhooks, knowledge-source URLs, SSO
  metadata). Every non-global address is refused (RFC1918 included) and a DNS
  failure fails closed.
* **Integration egress** -- ``egress_block_reason`` /
  ``IntegrationEgressAsyncHTTPTransport``: for an integration base an ADMIN
  (Splunk, OpenShift, Jira) or a QA lead (per-project GitHub / GitLab)
  configures, to which the server sends that integration's credential.
  Non-global addresses are refused unless an instance operator lists the
  exact origin in that integration type's private-origin allowlist; loopback,
  link-local, multicast and unspecified addresses remain unconditionally
  blocked. The preflight check remains setup-friendly, while the transport
  repeats the origin-specific policy, pins an approved numeric address, and
  verifies the connected peer before any HTTP request can carry a credential.
  ``github_checks_service._ssrf_block_reason`` is this same function under its
  old name.
"""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import socket
import time
from collections.abc import Iterable
from enum import Enum
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import httpcore
import httpx

from app.core.config import settings

__all__ = [
    "IntegrationScope",
    "IntegrationEgressAsyncHTTPTransport",
    "UnsafeTargetError",
    "PublicOnlyAsyncHTTPTransport",
    "assert_public_url",
    "egress_block_reason",
    "is_safe_public_url",
    "is_unsafe_target_error",
    "normalize_integration_scope",
    "resolve_integration_addresses",
    "resolve_public_addresses",
]


class IntegrationScope(str, Enum):
    """Credential boundary for operator-approved private integration origins."""

    GITHUB = "github"
    GITLAB = "gitlab"
    JIRA = "jira"
    CONFLUENCE = "confluence"
    SPLUNK = "splunk"
    OPENSHIFT = "openshift"
    PROMETHEUS = "prometheus"


_PRIVATE_ORIGIN_SETTING = {
    IntegrationScope.GITHUB: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITHUB",
    IntegrationScope.GITLAB: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_GITLAB",
    IntegrationScope.JIRA: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_JIRA",
    IntegrationScope.CONFLUENCE: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_CONFLUENCE",
    IntegrationScope.SPLUNK: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_SPLUNK",
    IntegrationScope.OPENSHIFT: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_OPENSHIFT",
    IntegrationScope.PROMETHEUS: "INTEGRATION_PRIVATE_ORIGIN_ALLOWLIST_PROMETHEUS",
}


def normalize_integration_scope(
    scope: IntegrationScope | str | None,
) -> IntegrationScope | None:
    """Return a known scope; missing or unknown values deliberately stay public-only."""
    try:
        return IntegrationScope(scope) if scope is not None else None
    except (TypeError, ValueError):
        return None


class UnsafeTargetError(OSError):
    """A destination could not be proved safe at the socket boundary."""


#: IPv6 ranges whose low 32 bits ARE an IPv4 address a gateway or the stack will connect to. CPython reports the
#: NAT64 well-known prefix as global whatever it embeds, so ``64:ff9b::a9fe:a9fe`` (169.254.169.254 behind a
#: NAT64 gateway) and ``::127.0.0.1`` read as public unless the embedded address is judged too. The prefix
#: itself is not refused: on an IPv6-only network with DNS64 every public IPv4 host resolves into it.
_IPV4_EMBEDDING_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),    # NAT64 well-known prefix (RFC 6052)
    ipaddress.ip_network("64:ff9b:1::/48"),  # NAT64 local-use prefix (RFC 8215), IPv4 in the low 32 bits
    ipaddress.ip_network("::/96"),           # IPv4-compatible IPv6 (deprecated, RFC 4291)
)
#: Tunnelling ranges that also carry an IPv4 address, in a position or encoding not worth decoding. They are
#: not global, so the public policy already refuses them; an integration allowed to reach private hosts has
#: no business in them either (a 6to4 address can name 169.254.169.254).
_IPV6_TUNNEL_NETWORKS = (
    ipaddress.ip_network("2002::/16"),  # 6to4
    ipaddress.ip_network("2001::/32"),  # Teredo
)


def _embedded_ipv4(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 address carries (IPv4-mapped, NAT64 well-known, IPv4-compatible), or None."""
    if not isinstance(address, ipaddress.IPv6Address):
        return None
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if any(address in network for network in _IPV4_EMBEDDING_NETWORKS):
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def _public_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        address = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise UnsafeTargetError(f"DNS returned an invalid address ({raw})") from exc
    embedded = _embedded_ipv4(address)
    if not address.is_global or (embedded is not None and not embedded.is_global):
        raise UnsafeTargetError(f"target resolves to a non-public address ({raw})")
    return address


def _validated_addresses(infos: Iterable[tuple[Any, ...]]) -> list[str]:
    addresses: list[str] = []
    for info in infos:
        try:
            raw = str(info[4][0])
        except (IndexError, TypeError) as exc:
            raise UnsafeTargetError("DNS returned a malformed address") from exc
        address = _public_ip(raw)
        normalized = str(address)
        if normalized not in addresses:
            addresses.append(normalized)
    if not addresses:
        raise UnsafeTargetError("target host did not resolve to an address")
    return addresses


def resolve_public_addresses(host: str, port: int) -> list[str]:
    """Resolve ``host`` and require every TCP answer to be globally routable."""
    try:
        infos = socket.getaddrinfo(
            host,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except Exception as exc:
        raise UnsafeTargetError(
            f"target DNS resolution failed ({type(exc).__name__})"
        ) from exc
    return _validated_addresses(infos)


def _integration_ip(
    raw: str, *, allow_private: bool = False
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Normalize one integration address and enforce its origin's policy."""
    try:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError as exc:
        raise UnsafeTargetError(f"DNS returned an invalid address ({raw})") from exc
    embedded = _embedded_ipv4(address)
    candidates = (address,) if embedded is None else (address, embedded)
    if isinstance(address, ipaddress.IPv6Address) and any(address in network for network in _IPV6_TUNNEL_NETWORKS):
        raise UnsafeTargetError(f"target resolves to a blocked address ({raw})")
    if any(
        candidate.is_loopback
        or candidate.is_link_local
        or candidate.is_multicast
        or candidate.is_unspecified
        for candidate in candidates
    ):
        raise UnsafeTargetError(f"target resolves to a blocked address ({raw})")
    if not allow_private and any(not candidate.is_global for candidate in candidates):
        raise UnsafeTargetError(f"target resolves to a non-public address ({raw})")
    return address


def _validated_integration_addresses(
    infos: Iterable[tuple[Any, ...]], *, allow_private: bool = False
) -> list[str]:
    addresses: list[str] = []
    for info in infos:
        try:
            raw = str(info[4][0])
        except (IndexError, TypeError) as exc:
            raise UnsafeTargetError("DNS returned a malformed address") from exc
        normalized = str(_integration_ip(raw, allow_private=allow_private))
        if normalized not in addresses:
            addresses.append(normalized)
    if not addresses:
        raise UnsafeTargetError("target host did not resolve to an address")
    return addresses


def resolve_integration_addresses(
    host: str, port: int, *, allow_private: bool = False
) -> list[str]:
    """Resolve an integration host and require every answer to pass its policy."""
    try:
        infos = socket.getaddrinfo(
            host,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except Exception as exc:
        raise UnsafeTargetError(
            f"target DNS resolution failed ({type(exc).__name__})"
        ) from exc
    return _validated_integration_addresses(infos, allow_private=allow_private)


def is_safe_public_url(url: str) -> tuple[bool, str]:
    """Return ``(safe, reason)`` for fetching ``url`` server-side.

    ``safe is False`` carries a human-readable ``reason``; ``safe is True``
    carries an empty reason.

    DNS failure and empty or malformed answers fail closed. Every returned
    address must be globally routable; mixed public/private answers are denied.

    Synchronous (does a blocking DNS lookup); call ``assert_public_url`` —
    or wrap in ``asyncio.to_thread`` — from async code.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "URL could not be parsed"
    if parsed.scheme not in ("http", "https"):
        return False, "URL scheme must be http or https"
    host = parsed.hostname
    if not host:
        return False, "URL has no host"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False, "URL has an invalid port"
    try:
        resolve_public_addresses(host, port)
    except UnsafeTargetError as exc:
        return False, str(exc)
    return True, ""


async def assert_public_url(url: str) -> None:
    """Async wrapper that raises ``ValueError`` when ``url`` is SSRF-unsafe.

    Runs the blocking ``is_safe_public_url`` DNS lookup off the event loop.
    Callers translate the ``ValueError`` into their own boundary error
    (HTTPException 422 for routers, ConnectorFetchError for connectors).
    """
    safe, reason = await asyncio.to_thread(is_safe_public_url, url)
    if not safe:
        raise ValueError(reason)


def url_origin(url: Optional[str]) -> Optional[tuple[str, str, int]]:
    """``(scheme, host, port)`` of an http(s) URL, lower-cased, default port filled in.

    ``None`` when the value is not an http(s) URL with a host. Two base URLs
    with the same origin reach the same server; a credential entered for one
    origin must not be sent to another.
    """
    try:
        parsed = urlparse((url or "").strip())
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    return scheme, host, port or (443 if scheme == "https" else 80)


def _configured_private_origins(
    scope: IntegrationScope | str | None,
) -> frozenset[tuple[str, str, int]]:
    """Return valid exact origins for one instance-operator integration scope."""
    normalized_scope = normalize_integration_scope(scope)
    if normalized_scope is None:
        return frozenset()
    origins: set[tuple[str, str, int]] = set()
    raw = getattr(settings, _PRIVATE_ORIGIN_SETTING[normalized_scope], "")
    for entry in raw.split(","):
        candidate = entry.strip()
        if not candidate:
            continue
        try:
            parsed = urlparse(candidate)
            origin = url_origin(candidate)
        except (TypeError, ValueError):
            continue
        if (
            origin is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or "?" in candidate
            or "#" in candidate
        ):
            continue
        origins.add(origin)
    return frozenset(origins)


def _private_origin_is_allowlisted(
    url: str, scope: IntegrationScope | str | None,
) -> bool:
    """Whether ``url`` has an exact origin approved for this integration type."""
    try:
        parsed = urlparse(url)
        origin = url_origin(url)
    except (TypeError, ValueError):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return origin is not None and origin in _configured_private_origins(scope)


def same_api_base(first: Optional[str], second: Optional[str]) -> bool:
    """True when both base URLs name the same origin and the same path."""
    a, b = url_origin(first), url_origin(second)
    if a is None or b is None or a != b:
        return False
    return urlparse(first.strip()).path.rstrip("/") == urlparse(second.strip()).path.rstrip("/")  # type: ignore[union-attr]


async def egress_block_reason(
    url: str, *, scope: IntegrationScope | str | None = None
) -> Optional[str]:
    """Why the server must not send an integration's credential to ``url``'s
    host, or ``None`` when it may.

    ``"invalid_url"`` when the URL names no host; ``"blocked_target:<ip>"``
    when ANY resolved address is non-global. An exact origin in the operator's
    allowlist for ``scope`` may resolve to private ranges, but loopback,
    link-local, multicast and unspecified addresses remain blocked. A host
    that does not resolve is ALLOWED here (initial setup, air-gapped DNS:
    nothing is reachable through it).
    This preflight gives configuration-time and user-facing refusal reasons;
    ``IntegrationEgressAsyncHTTPTransport`` repeats the policy while opening
    the socket, closes the DNS-rebinding window, and fails closed. DNS runs
    off the event loop in both controls.

    Originally moved from ``github_checks_service._ssrf_block_reason`` (W10),
    which remains importable there as this same object.
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip()
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except (TypeError, ValueError):
        return "invalid_url"
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or "#" in url
    ):
        return "invalid_url"
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            host,
            port,
            socket.AF_UNSPEC,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
        )
    except Exception:
        return None  # non-resolving -> allow (setup-friendly, no SSRF reach)
    allow_private = _private_origin_is_allowlisted(url, scope)
    for info in infos:
        raw = str(info[4][0])
        try:
            _integration_ip(raw, allow_private=allow_private)
        except UnsafeTargetError:
            return f"blocked_target:{raw}"
    return None


def is_unsafe_target_error(exc: BaseException) -> bool:
    """Return whether an exception chain contains a socket-policy rejection."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, UnsafeTargetError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


class PublicOnlyNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve, validate, and pin each outbound TCP connection to public IPs."""

    def __init__(self, backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._backend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        started = time.monotonic()
        try:
            if timeout is None:
                addresses = await asyncio.to_thread(resolve_public_addresses, host, port)
            else:
                async with asyncio.timeout(timeout):
                    addresses = await asyncio.to_thread(
                        resolve_public_addresses, host, port
                    )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("DNS resolution deadline expired") from exc
        approved = set(addresses)
        last_error: Exception | None = None
        for address in addresses:
            remaining = None
            if timeout is not None:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise httpcore.ConnectTimeout("connection deadline expired")
            try:
                stream = await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
                continue

            peer = stream.get_extra_info("server_addr")
            try:
                peer_address = str(ipaddress.ip_address(str(peer[0])))
            except (IndexError, TypeError, ValueError) as exc:
                await stream.aclose()
                raise UnsafeTargetError(
                    "connected peer address could not be verified"
                ) from exc
            if peer_address not in approved:
                await stream.aclose()
                raise UnsafeTargetError(
                    f"connected peer did not match approved DNS answers ({peer_address})"
                )
            _public_ip(peer_address)
            return stream
        if last_error is not None:
            raise last_error
        raise UnsafeTargetError("target host had no connectable public address")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise UnsafeTargetError("Unix sockets are not allowed for public URL fetches")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class PublicOnlyAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport whose TCP backend enforces connection-time SSRF policy.

    HTTPX 0.29.0 is pinned in requirements. Keeping the request origin intact
    preserves the hostname used for HTTP Host, TLS SNI, and certificate checks;
    only the network backend receives the validated numeric destination.
    """

    def __init__(
        self,
        *,
        verify: Any = True,
        limits: httpx.Limits | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        super().__init__(
            verify=verify,
            trust_env=False,
            limits=limits or httpx.Limits(),
            retries=0,
        )
        pool = getattr(self, "_pool", None)
        if not isinstance(pool, httpcore.AsyncConnectionPool):
            raise RuntimeError(
                "HTTPX transport internals changed; public URL policy unavailable"
            )
        if not hasattr(pool, "_network_backend"):
            raise RuntimeError(
                "HTTPcore transport internals changed; public URL policy unavailable"
            )
        safe_backend = PublicOnlyNetworkBackend(network_backend)
        pool._network_backend = safe_backend
        if pool._network_backend is not safe_backend:
            raise RuntimeError("Public URL connection policy could not be installed")


class IntegrationEgressNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve, validate, and pin integration TCP connections at connect time."""

    def __init__(
        self,
        backend: httpcore.AsyncNetworkBackend | None = None,
        *,
        private_origin_allowed: Callable[[], bool] | None = None,
    ) -> None:
        self._backend = backend or httpcore.AnyIOBackend()
        self._private_origin_allowed = private_origin_allowed or (lambda: False)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        started = time.monotonic()
        allow_private = self._private_origin_allowed()
        try:
            if timeout is None:
                addresses = await asyncio.to_thread(
                    resolve_integration_addresses,
                    host,
                    port,
                    allow_private=allow_private,
                )
            else:
                async with asyncio.timeout(timeout):
                    addresses = await asyncio.to_thread(
                        resolve_integration_addresses,
                        host,
                        port,
                        allow_private=allow_private,
                    )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("DNS resolution deadline expired") from exc

        approved = set(addresses)
        last_error: Exception | None = None
        for address in addresses:
            remaining = None
            if timeout is not None:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise httpcore.ConnectTimeout("connection deadline expired")
            try:
                stream = await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
                continue

            peer = stream.get_extra_info("server_addr")
            try:
                peer_address = str(
                    _integration_ip(str(peer[0]), allow_private=allow_private)
                )
            except (IndexError, TypeError, UnsafeTargetError) as exc:
                await stream.aclose()
                raise UnsafeTargetError(
                    "connected peer address could not be verified"
                ) from exc
            if peer_address not in approved:
                await stream.aclose()
                raise UnsafeTargetError(
                    f"connected peer did not match approved DNS answers ({peer_address})"
                )
            return stream
        if last_error is not None:
            raise last_error
        raise UnsafeTargetError("target host had no connectable integration address")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise UnsafeTargetError("Unix sockets are not allowed for integration requests")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class IntegrationEgressAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport enforcing each request origin's policy on its peer."""

    def __init__(
        self,
        *,
        verify: Any = True,
        limits: httpx.Limits | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        scope: IntegrationScope | str | None = None,
    ) -> None:
        self._scope = normalize_integration_scope(scope)
        self._private_origin_allowed: contextvars.ContextVar[bool] = (
            contextvars.ContextVar(
                "integration_private_origin_allowed", default=False
            )
        )
        super().__init__(
            verify=verify,
            trust_env=False,
            limits=limits or httpx.Limits(),
            retries=0,
        )
        pool = getattr(self, "_pool", None)
        if not isinstance(pool, httpcore.AsyncConnectionPool):
            raise RuntimeError(
                "HTTPX transport internals changed; integration egress policy unavailable"
            )
        if not hasattr(pool, "_network_backend"):
            raise RuntimeError(
                "HTTPcore transport internals changed; integration egress policy unavailable"
            )
        safe_backend = IntegrationEgressNetworkBackend(
            network_backend,
            private_origin_allowed=self._private_origin_allowed.get,
        )
        pool._network_backend = safe_backend
        if pool._network_backend is not safe_backend:
            raise RuntimeError("Integration egress policy could not be installed")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        token = self._private_origin_allowed.set(
            _private_origin_is_allowlisted(str(request.url), self._scope)
        )
        try:
            return await super().handle_async_request(request)
        finally:
            self._private_origin_allowed.reset(token)
