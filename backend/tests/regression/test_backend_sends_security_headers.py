"""The backend sends the browser security headers itself.

Was: ``X-Content-Type-Options``, ``X-Frame-Options``, ``frame-ancestors``,
``Referrer-Policy`` came from the frontend nginx only, and
``Permissions-Policy`` from nowhere (a meta tag browsers ignore). In the
Kubernetes and OpenShift topologies the ingress routes ``/api``, ``/api-docs``,
``/health`` and ``/webhooks`` straight to the backend, so those answers carried
none of them.

Now one middleware adds each header that the route did not set, on every http
answer including the ones other middleware produce, with the values nginx
sends.
"""
from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from app.main import app
from app.middleware.request_hardening import (
    RESPONSE_SECURITY_HEADERS,
    ResponseSecurityHeadersMiddleware,
    StrictTransportSecurityMiddleware,
)

ROOT = Path(__file__).resolve().parents[3]
EXPECTED = {name.decode(): value.decode() for name, value in RESPONSE_SECURITY_HEADERS}


def _app() -> ResponseSecurityHeadersMiddleware:
    async def plain(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    async def own(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("x", headers={
            "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'",
        })

    async def boom(_request: Request) -> JSONResponse:
        return JSONResponse({"detail": "no"}, status_code=403)

    return ResponseSecurityHeadersMiddleware(
        Starlette(routes=[Route("/plain", plain), Route("/own", own), Route("/refused", boom)])
    )


def _client(target) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=target), base_url="http://testserver")


@pytest.mark.parametrize("path", ["/plain", "/refused", "/missing"])
async def test_every_answer_carries_every_header(path: str) -> None:
    async with _client(_app()) as client:
        response = await client.get(path)
    assert {name: response.headers.get(name) for name in EXPECTED} == EXPECTED


async def test_a_header_the_route_set_is_left_alone_and_not_doubled() -> None:
    async with _client(_app()) as client:
        response = await client.get("/own")
    assert response.headers.get_list("referrer-policy") == ["no-referrer"]
    assert response.headers.get_list("content-security-policy") == ["default-src 'none'"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_it_is_registered_directly_inside_hsts() -> None:
    """Anything between the two could answer without the headers."""
    classes = [m.cls for m in app.user_middleware]
    assert classes.index(ResponseSecurityHeadersMiddleware) == classes.index(StrictTransportSecurityMiddleware) + 1


def _nginx_configs() -> dict[str, str]:
    configs = {"image template": (ROOT / "frontend" / "nginx.conf.template").read_text(encoding="utf-8")}
    for overlay in ("k3s", "openshift-artifactory"):
        path = ROOT / "k8s" / "overlays" / overlay / "frontend-nginx-configmap.yaml"
        configs[overlay] = yaml.safe_load(path.read_text(encoding="utf-8"))["data"]["default.conf"]
    return configs


@pytest.mark.parametrize("name", ["image template", "k3s", "openshift-artifactory"])
@pytest.mark.parametrize("header", ["X-Content-Type-Options", "X-Frame-Options", "Content-Security-Policy",
                                    "Referrer-Policy", "Permissions-Policy"])
def test_the_values_are_the_ones_the_frontend_nginx_sends(name: str, header: str) -> None:
    config = _nginx_configs()[name]
    values = set(re.findall(rf'add_header {header} "([^"]+)" always;', config))
    if header == "Referrer-Policy":
        # nginx adds it through a map, only to an answer that carries none.
        assert not values and "add_header Referrer-Policy $tl_referrer_policy always;" in config
        values = set(re.findall(r'map \$upstream_http_referrer_policy \$tl_referrer_policy \{\s*""\s+"([^"]+)";', config))
    assert values == {EXPECTED[header.lower()]}, (name, header, values)
