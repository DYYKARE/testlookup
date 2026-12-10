"""The answer of an endpoint a user named is read up to a limit, not whole.

``client.post()`` reads and decompresses the entire body before its caller sees
a status. A Slack, Teams or webhook receiver, or an identity provider's
endpoint, could answer a small request with a body of any size (65 KB of gzip
expands to gigabytes) inside the API process.
"""

from __future__ import annotations

import asyncio
import gzip
import inspect
import zlib

import httpx
import pytest

from app.core import http_client
from app.core.http_client import ResponseTooLargeError, bounded_request

pytestmark = pytest.mark.asyncio


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class _Endless(httpx.AsyncByteStream):
    def __init__(self, chunk: bytes, delay: float = 0.0) -> None:
        self.chunk, self.delay, self.sent = chunk, delay, 0

    async def __aiter__(self):
        while True:
            if self.delay:
                await asyncio.sleep(self.delay)
            self.sent += len(self.chunk)
            yield self.chunk


class _Wire(httpx.AsyncByteStream):
    """A body that arrives from the network: unread until the client reads it."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        for start in range(0, len(self.data), 4096):
            yield self.data[start : start + 4096]


async def test_a_small_answer_is_returned_whole_and_asks_for_no_compression() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept"] = request.headers["accept-encoding"]
        seen["body"] = request.content
        return httpx.Response(200, stream=_Wire(b'{"ok": true}'), headers={"X-Trace": "t"})

    async with _client(handler) as client:
        response = await bounded_request(client, "POST", "https://hooks.example.test/x", json={"a": 1})
    assert seen == {"accept": "identity", "body": b'{"a":1}'}
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert response.headers["x-trace"] == "t"
    response.raise_for_status()


async def test_an_endless_answer_stops_at_the_limit() -> None:
    stream = _Endless(b"x" * 8192)

    async with _client(lambda request: httpx.Response(200, stream=stream)) as client:
        response = await bounded_request(client, "POST", "https://hooks.example.test/x", max_bytes=65536)
    assert len(response.content) == 65536
    assert stream.sent <= 65536 + 2 * 8192


async def test_a_compressed_answer_is_decoded_only_up_to_the_limit() -> None:
    bomb = gzip.compress(b"\0" * (64 * 1024 * 1024))
    assert len(bomb) < 70_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Wire(bomb), headers={"Content-Encoding": "gzip"})

    async with _client(handler) as client:
        response = await bounded_request(client, "POST", "https://hooks.example.test/x", max_bytes=65536)
        assert response.content == b"\0" * 65536
        assert "content-encoding" not in response.headers
        with pytest.raises(ResponseTooLargeError):
            await bounded_request(
                client, "GET", "https://idp.example.test/jwks", max_bytes=65536, refuse_larger=True
            )


async def test_a_small_compressed_document_is_decoded() -> None:
    body = zlib.compress(b'{"keys": []}')

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Wire(body), headers={"Content-Encoding": "deflate"})

    async with _client(handler) as client:
        response = await bounded_request(client, "GET", "https://idp.example.test/jwks", refuse_larger=True)
    assert response.json() == {"keys": []}


async def test_an_answer_that_never_ends_is_abandoned_at_the_wall_clock_limit() -> None:
    stream = _Endless(b"x", delay=0.02)

    async with _client(lambda request: httpx.Response(200, stream=stream)) as client:
        with pytest.raises(httpx.ReadTimeout):
            await bounded_request(
                client, "POST", "https://hooks.example.test/x", total_timeout=0.2, timeout=10.0
            )


async def test_an_error_status_keeps_its_preview() -> None:
    async with _client(lambda request: httpx.Response(500, text="boom " * 10)) as client:
        response = await bounded_request(client, "POST", "https://hooks.example.test/x")
    assert response.text.startswith("boom")
    with pytest.raises(httpx.HTTPStatusError):
        response.raise_for_status()


@pytest.mark.parametrize(
    "module",
    [
        "app.services.notification.slack_service",
        "app.services.notification.teams_service",
        "app.services.webhook_service",
        "app.services.oidc_service",
    ],
)
async def test_the_user_named_endpoints_use_the_bounded_request(module: str) -> None:
    import importlib

    source = inspect.getsource(importlib.import_module(module))
    assert "bounded_request(" in source
    assert "client.post(" not in source and "_http_client().post(" not in source
    assert "_http_client().get(" not in source


async def test_the_default_limit_is_an_acknowledgement() -> None:
    assert http_client.ACKNOWLEDGEMENT_MAX_BYTES == 64 * 1024


async def test_a_body_the_transport_already_read_is_still_cut() -> None:
    async with _client(lambda request: httpx.Response(200, content=b"y" * 5000)) as client:
        response = await bounded_request(client, "POST", "https://hooks.example.test/x", max_bytes=100)
        assert response.content == b"y" * 100
        with pytest.raises(ResponseTooLargeError):
            await bounded_request(
                client, "GET", "https://idp.example.test/x", max_bytes=100, refuse_larger=True
            )
