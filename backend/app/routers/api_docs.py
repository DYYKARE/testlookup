"""The API reference pages, served without any third-party origin.

FastAPI's built-in ``/docs`` and ``/redoc`` pages load Swagger UI and ReDoc from a public CDN on a floating major
version, with no integrity check. Those pages share the web app's origin, where the session tokens live, so
whoever controlled the CDN response could read them; and an installation without internet access got a blank
page. The same pages are built here from assets shipped in the image at an exact version
(``app/static/api_docs/MANIFEST.json``), and are sent with a Content-Security-Policy that admits nothing else.

Mounted only when ``API_DOCS_ENABLED`` is true (``app/main.py``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, Response

ASSET_DIR = Path(__file__).resolve().parent.parent / "static" / "api_docs"
OPENAPI_URL = "/api-docs/openapi.json"
ASSET_PREFIX = "/api-docs/assets"
#: An empty image: the pages need no favicon and must not fetch one from elsewhere.
_NO_FAVICON = "data:,"
_MEDIA_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
# The inline <script> elements of a page this module generated, so that each can be admitted by hash. This is
# not a filter: a script the pattern missed would get no hash and the policy would block it. It still matches
# any letter case, attributes other than ``src`` and a loose end tag, so a change in how the page is generated
# cannot silently leave its bootstrap script unhashed.
_INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script[^>]*>", re.DOTALL | re.IGNORECASE)

router = APIRouter(include_in_schema=False)


@lru_cache(maxsize=1)
def asset_manifest() -> dict[str, dict[str, Any]]:
    assets: dict[str, dict[str, Any]] = json.loads((ASSET_DIR / "MANIFEST.json").read_text(encoding="utf-8"))["assets"]
    return assets


@lru_cache(maxsize=1)
def _asset_paths() -> dict[str, Path]:
    """Manifest name -> file. Built from the manifest alone, so no path is ever made from a request value."""
    return {name: ASSET_DIR / name for name in asset_manifest()}


@lru_cache(maxsize=8)
def _asset_bytes(name: str) -> bytes:
    """The asset's bytes, or 404 if it is not in the manifest or does not match its recorded digest."""
    path = _asset_paths().get(name)
    if path is None:
        raise HTTPException(status_code=404, detail="Not found")
    entry = asset_manifest()[path.name]
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        # A file that is not the one that was reviewed is not served as if it were.
        raise HTTPException(status_code=404, detail="Not found")
    return data


def _csp(html: str, *, workers: bool) -> str:
    """A policy that admits this origin's vendored files and the page's own inline bootstrap, nothing else."""
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii") + "'"
        for body in _INLINE_SCRIPT.findall(html)
        if body.strip()
    )
    directives = [
        "default-src 'none'",
        f"script-src 'self' {hashes}".rstrip(),
        # Both libraries write style attributes and <style> elements at run time.
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
    if workers:
        directives.append("worker-src 'self' blob:")  # ReDoc builds its search index in a blob worker
    return "; ".join(directives)


def _page(html: str, *, workers: bool = False) -> HTMLResponse:
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": _csp(html, workers=workers),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )


@router.get("/api-docs")
async def swagger_ui() -> HTMLResponse:
    page = get_swagger_ui_html(
        openapi_url=OPENAPI_URL,
        title="TestLookup API reference",
        swagger_js_url=f"{ASSET_PREFIX}/swagger-ui-bundle.js",
        swagger_css_url=f"{ASSET_PREFIX}/swagger-ui.css",
        swagger_favicon_url=_NO_FAVICON,
        oauth2_redirect_url=None,
    )
    return _page(bytes(page.body).decode("utf-8"))


@router.get("/api-docs/redoc")
async def redoc() -> HTMLResponse:
    page = get_redoc_html(
        openapi_url=OPENAPI_URL,
        title="TestLookup API reference",
        redoc_js_url=f"{ASSET_PREFIX}/redoc.standalone.js",
        redoc_favicon_url=_NO_FAVICON,
        with_google_fonts=False,
    )
    return _page(bytes(page.body).decode("utf-8"), workers=True)


@router.get(ASSET_PREFIX + "/{name}")
async def asset(name: str) -> Response:
    data = _asset_bytes(name)
    path = _asset_paths()[name]  # present: _asset_bytes answered 404 otherwise
    entry = asset_manifest()[path.name]
    return Response(
        data,
        media_type=_MEDIA_TYPES[path.suffix],
        headers={
            "X-Content-Type-Options": "nosniff",
            # The URL carries no version, so the entity tag does; a new image revalidates.
            "ETag": f'"{entry["version"]}-{entry["sha256"][:16]}"',
            "Cache-Control": "public, max-age=3600",
        },
    )
