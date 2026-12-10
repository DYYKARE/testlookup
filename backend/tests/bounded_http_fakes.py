"""Fake HTTP clients for code that sends through ``bounded_request``.

``bounded_request`` calls ``client.stream(...)``. A fake that only knows
``post`` / ``get`` gains ``stream`` here: the call goes to that method with the
same arguments, and what it returns is handed back as a response already read.
"""

from __future__ import annotations

from typing import Any

import httpx


class _Exchange:
    def __init__(self, client: Any, method: str, url: str, kwargs: dict[str, Any]) -> None:
        self.client, self.method, self.url, self.kwargs = client, method, url, kwargs

    async def __aenter__(self) -> httpx.Response:
        answer = await getattr(self.client, self.method.lower())(self.url, **self.kwargs)
        if isinstance(answer, httpx.Response):
            return answer
        text = getattr(answer, "text", "") or ""
        return httpx.Response(
            status_code=int(getattr(answer, "status_code", 200) or 200),
            content=text.encode("utf-8"),
            request=httpx.Request(self.method, self.url),
        )

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class StreamsThroughItsMethods:
    """Mixin for a fake client: ``stream(method, url, ...)`` goes through ``post`` / ``get``."""

    def stream(self, method: str, url: str, **kwargs: Any) -> _Exchange:
        return _Exchange(self, method, url, kwargs)


def with_stream(client: Any) -> Any:
    """Give an existing fake (a ``SimpleNamespace``, a mock) the same ``stream``."""
    client.stream = lambda method, url, **kwargs: _Exchange(client, method, url, kwargs)
    return client
