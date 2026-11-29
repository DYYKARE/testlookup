"""Shared outbound HTTP client configuration.

Two responsibilities:

1. **Central TLS policy** — ``http_verify()`` returns whatever ``verify=``
   value outbound calls should pass to ``httpx``. Callers must never
   hard-code ``verify=False``; the value is driven by ``HTTP_VERIFY_TLS``
   / ``HTTP_CA_BUNDLE`` so operators can change it in one place.

2. **Connection pooling** — ``get_http_client()`` returns a process-wide
   ``httpx.AsyncClient`` singleton so repeated calls reuse connections.
   Per-request needs (timeout, headers, auth) are still set at call time
   via keyword arguments on ``client.get(...)`` / ``client.post(...)``.
   The previous pattern — ``async with httpx.AsyncClient(...) as client``
   inside every call site — forced a fresh TCP + TLS handshake per
   request and could not be tuned centrally.

TLS precedence:
  1. ``HTTP_CA_BUNDLE`` — path to a PEM bundle for internal / self-signed CAs.
     Verification stays strict; the bundle just adds trusted roots.
  2. ``HTTP_VERIFY_TLS`` — boolean. ``False`` disables verification entirely
     and is intended only for isolated lab environments.
  3. Default — ``True`` (system CA bundle).
"""
from __future__ import annotations

import asyncio
import logging
import ssl
from typing import TYPE_CHECKING, Optional, Union

import httpx

from app.core.config import settings

if TYPE_CHECKING:
    from app.services.url_safety import IntegrationScope

logger = logging.getLogger(__name__)

_warned_insecure = False
_shared_client: Optional[httpx.AsyncClient] = None
_shared_loop: Optional[asyncio.AbstractEventLoop] = None
_public_client: Optional[httpx.AsyncClient] = None
_public_loop: Optional[asyncio.AbstractEventLoop] = None
_integration_clients: dict[str, httpx.AsyncClient] = {}
_integration_loops: dict[str, Optional[asyncio.AbstractEventLoop]] = {}


def http_verify() -> Union[bool, str]:
    """Return the value to pass as ``httpx.AsyncClient(verify=...)``."""
    global _warned_insecure

    if settings.HTTP_CA_BUNDLE:
        return settings.HTTP_CA_BUNDLE

    if not settings.HTTP_VERIFY_TLS:
        if not _warned_insecure:
            logger.warning(
                "HTTP_VERIFY_TLS is disabled — outbound HTTPS calls skip "
                "certificate validation. Set HTTP_CA_BUNDLE for self-signed CAs."
            )
            _warned_insecure = True
        return False

    return True


def public_http_verify() -> Union[bool, ssl.SSLContext]:
    """Build TLS trust explicitly so disabling proxy env does not drop custom CAs."""
    verify = http_verify()
    if verify is False:
        return False
    if isinstance(verify, str):
        return ssl.create_default_context(cafile=verify)
    # create_default_context honors the platform store and SSL_CERT_FILE while
    # HTTPX's trust_env remains disabled for proxy routing.
    return ssl.create_default_context()


def get_http_client() -> httpx.AsyncClient:
    """Return the process-wide shared :class:`httpx.AsyncClient`.

    Lazily constructed on first call. Callers should pass per-request
    options (``timeout``, ``headers``, ``auth``, ``params``) directly on
    the request methods, e.g.::

        client = get_http_client()
        resp = await client.get(url, headers={"Authorization": ...}, timeout=10.0)

    Do **not** use ``async with`` on the returned client — that would close
    the shared instance and break subsequent callers.
    """
    global _shared_client, _shared_loop
    # A Celery worker child replaces its event loop after an interrupted task
    # (worker/loop_runner.py; before re-audit M1, after every task). An
    # httpx.AsyncClient created on one loop must never be reused on the next:
    # its transport/pool can retain futures bound to the closed loop,
    # producing the exact ``Event loop is closed`` failure seen by the live
    # integration-health probe.  Keep the normal process-wide pool for a
    # long-lived loop (FastAPI), but rotate it when the owning loop changes.
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    loop_changed = current_loop is not None and _shared_loop is not None and current_loop is not _shared_loop
    if _shared_client is None or _shared_client.is_closed or loop_changed:
        _shared_client = httpx.AsyncClient(
            verify=http_verify(),
            # Generous default timeout; call sites override per request.
            timeout=httpx.Timeout(30.0, connect=10.0),
            # Pool tuned for dozens of concurrent integrations (Splunk,
            # Jira, OCP, GitHub, Slack…) without saturating the event
            # loop. ``max_keepalive_connections`` controls idle reuse.
            limits=httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=60.0,
            ),
        )
        _shared_loop = current_loop
        logger.debug("http_client.shared_client_created")
    return _shared_client


def get_public_http_client() -> httpx.AsyncClient:
    """Return a pooled client that can connect only to validated public peers."""
    global _public_client, _public_loop
    from app.services.url_safety import PublicOnlyAsyncHTTPTransport

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    loop_changed = (
        current_loop is not None
        and _public_loop is not None
        and current_loop is not _public_loop
    )
    if _public_client is None or _public_client.is_closed or loop_changed:
        limits = httpx.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=60.0,
        )
        _public_client = httpx.AsyncClient(
            transport=PublicOnlyAsyncHTTPTransport(
                verify=public_http_verify(),
                limits=limits,
            ),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        _public_loop = current_loop
        logger.debug("http_client.public_client_created")
    return _public_client


def create_integration_http_client(
    *,
    scope: IntegrationScope | str | None = None,
    timeout: httpx.Timeout | float = 30.0,
    limits: httpx.Limits | None = None,
) -> httpx.AsyncClient:
    """Create a closeable client whose sockets enforce one integration scope."""
    from app.services.url_safety import IntegrationEgressAsyncHTTPTransport

    return httpx.AsyncClient(
        transport=IntegrationEgressAsyncHTTPTransport(
            verify=public_http_verify(),
            limits=limits,
            scope=scope,
        ),
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    )


def get_integration_http_client(
    scope: IntegrationScope | str | None = None,
) -> httpx.AsyncClient:
    """Return a pooled client isolated to one credential-bearing integration."""
    from app.services.url_safety import normalize_integration_scope

    normalized_scope = normalize_integration_scope(scope)
    scope_key = normalized_scope.value if normalized_scope is not None else ""
    client = _integration_clients.get(scope_key)
    owning_loop = _integration_loops.get(scope_key)
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    loop_changed = (
        current_loop is not None
        and owning_loop is not None
        and current_loop is not owning_loop
    )
    if (
        client is None
        or client.is_closed
        or loop_changed
    ):
        client = create_integration_http_client(
            scope=normalized_scope,
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=60.0,
            ),
        )
        _integration_clients[scope_key] = client
        _integration_loops[scope_key] = current_loop
        logger.debug("http_client.integration_client_created scope=%s", scope_key or "public-only")
    return client


async def close_http_client() -> None:
    """Close the shared client on application shutdown.

    Safe to call more than once. Called from the FastAPI lifespan handler
    so that in-flight requests drain cleanly before the process exits.
    """
    global _shared_client, _public_client
    if _shared_client is not None and not _shared_client.is_closed:
        try:
            await _shared_client.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.debug("http_client.close_failed error=%s", exc)
    _shared_client = None
    if _public_client is not None and not _public_client.is_closed:
        try:
            await _public_client.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.debug("http_client.public_close_failed error=%s", exc)
    _public_client = None
    for scope_key, client in list(_integration_clients.items()):
        if not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "http_client.integration_close_failed scope=%s error=%s",
                    scope_key or "public-only",
                    exc,
                )
    _integration_clients.clear()
    global _shared_loop, _public_loop
    _shared_loop = None
    _public_loop = None
    _integration_loops.clear()
