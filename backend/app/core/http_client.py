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
import zlib
from typing import TYPE_CHECKING, Any, Optional, Union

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


# ── Bounded responses ────────────────────────────────────────────────────────

#: Enough for a webhook receiver's acknowledgement and for a diagnostic preview.
ACKNOWLEDGEMENT_MAX_BYTES = 64 * 1024


class ResponseTooLargeError(httpx.HTTPError):
    """The body of a response went past the limit its caller set."""


def _decoded_within(raw: bytes, encoding: str, max_bytes: int) -> tuple[bytes, bool]:
    """``raw`` decoded when it is gzip or deflate, never past ``max_bytes``; and whether more was left."""
    if encoding not in ("gzip", "x-gzip", "deflate"):
        return raw, False
    try:
        decoder = zlib.decompressobj(wbits=47)  # zlib or gzip, by header
        body = decoder.decompress(raw, max_bytes + 1)
    except zlib.error:
        return raw, False
    return body[:max_bytes], len(body) > max_bytes or bool(decoder.unconsumed_tail)


async def bounded_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int = ACKNOWLEDGEMENT_MAX_BYTES,
    total_timeout: float = 30.0,
    refuse_larger: bool = False,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request and keep at most ``max_bytes`` of the answer.

    For an endpoint a user or an administrator named: ``client.post()`` reads
    and decompresses the whole body before the caller sees a status, so a
    receiver could answer a 65 KB request with gigabytes. This asks for an
    uncompressed body, reads the wire bytes up to the limit, decodes gzip or
    deflate itself up to the same limit, and closes the connection on the rest.
    httpx's ``timeout`` is per read, so the whole exchange also has a
    wall-clock limit.

    The answer is an ordinary response whose body is what was kept. A body cut
    at the limit is returned as it is, or raises :class:`ResponseTooLargeError`
    with ``refuse_larger``, for a document that must be read whole to be parsed.
    """
    headers = httpx.Headers(kwargs.pop("headers", None) or {})
    headers["Accept-Encoding"] = "identity"
    try:
        async with asyncio.timeout(total_timeout):
            async with client.stream(method, url, headers=headers, **kwargs) as response:
                raw = bytearray()
                cut = False
                encoding = response.headers.get("content-encoding", "").strip().lower()
                if response.is_stream_consumed:
                    # A transport that hands over a body it already read (a
                    # test double): there is no stream left to bound.
                    raw.extend(response.content[: max_bytes + 1])
                    cut, encoding = len(raw) > max_bytes, ""
                else:
                    async for chunk in response.aiter_raw():
                        raw.extend(chunk)
                        if len(raw) > max_bytes:
                            cut = True
                            break
                body, more = _decoded_within(bytes(raw[: max_bytes + 1]), encoding, max_bytes)
                body = body[:max_bytes]
                if (cut or more) and refuse_larger:
                    raise ResponseTooLargeError(f"the response is larger than {max_bytes} bytes")
                kept = httpx.Headers(
                    [
                        (name, value)
                        for name, value in response.headers.multi_items()
                        if name.lower() not in ("content-encoding", "content-length", "transfer-encoding")
                    ]
                )
                return httpx.Response(
                    status_code=response.status_code,
                    headers=kept,
                    content=body,
                    request=response.request,
                    extensions={
                        key: value
                        for key, value in response.extensions.items()
                        if key in ("http_version", "reason_phrase")
                    },
                )
    except TimeoutError as exc:
        raise httpx.ReadTimeout(
            f"no complete answer within {total_timeout:g} seconds"
        ) from exc
