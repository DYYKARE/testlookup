"""The API reference pages load nothing from another origin.

FastAPI's built-in pages pull Swagger UI and ReDoc from a public CDN on a floating major version with no
integrity check, on the same origin as the web app (where the session tokens are kept). They are replaced by
``app/routers/api_docs.py``: vendored files at an exact version, and a Content-Security-Policy that admits only
this origin.
"""
import hashlib
import re

import httpx
import pytest

from app.main import app
from app.routers import api_docs

PAGES = ("/api-docs", "/api-docs/redoc")


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        yield c


def test_fastapi_s_own_cdn_pages_are_off():
    assert app.docs_url is None and app.redoc_url is None
    assert app.openapi_url == "/api-docs/openapi.json"


@pytest.mark.parametrize("path", PAGES)
async def test_a_page_references_no_other_origin(client, path):
    response = await client.get(path)
    assert response.status_code == 200
    urls = re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", response.text)
    assert urls, "the page should load its script"
    for url in urls:
        assert url.startswith(("/api-docs/assets/", "data:")), url
    assert not re.search(r"https?://|//cdn\.|googleapis|jsdelivr|unpkg", response.text)


@pytest.mark.parametrize("path", PAGES)
async def test_a_page_is_sent_with_a_policy_that_admits_only_this_origin(client, path):
    response = await client.get(path)
    policy = dict(
        (part.strip().split(" ", 1) + [""])[:2] for part in response.headers["content-security-policy"].split(";")
    )
    assert policy["default-src"] == "'none'"
    script_sources = policy["script-src"].split()
    assert script_sources[0] == "'self'"
    assert all(s.startswith("'sha256-") for s in script_sources[1:])
    # Swagger UI needs its one inline bootstrap script (admitted by hash); ReDoc has none.
    assert len(script_sources) == (2 if path == "/api-docs" else 1)
    assert "'unsafe-inline'" not in policy["script-src"] and "'unsafe-eval'" not in policy["script-src"]
    assert policy["connect-src"] == "'self'" and policy["frame-ancestors"] == "'none'"
    assert policy["base-uri"] == "'none'" and policy["form-action"] == "'none'"
    assert "http" not in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_every_asset_is_the_reviewed_file(client):
    manifest = api_docs.asset_manifest()
    assert set(manifest) == {"swagger-ui-bundle.js", "swagger-ui.css", "redoc.standalone.js"}
    for name, entry in manifest.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", entry["version"]), "an exact version, never a range"
        response = await client.get(f"/api-docs/assets/{name}")
        assert response.status_code == 200
        assert hashlib.sha256(response.content).hexdigest() == entry["sha256"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-type"].startswith(("text/javascript", "text/css"))


@pytest.mark.parametrize("name", ["MANIFEST.json", "LICENSE.redoc", "..%2f..%2fmain.py", "nope.js", "swagger-ui-bundle.js.map"])
async def test_nothing_outside_the_manifest_is_served(client, name):
    assert (await client.get(f"/api-docs/assets/{name}")).status_code == 404


async def test_a_changed_file_is_not_served(client, monkeypatch, tmp_path):
    name = "swagger-ui.css"
    (tmp_path / name).write_bytes(b"body{background:url(https://attacker.invalid/x)}")
    (tmp_path / "MANIFEST.json").write_bytes((api_docs.ASSET_DIR / "MANIFEST.json").read_bytes())
    monkeypatch.setattr(api_docs, "ASSET_DIR", tmp_path)
    api_docs._asset_bytes.cache_clear()
    api_docs.asset_manifest.cache_clear()
    try:
        assert (await client.get(f"/api-docs/assets/{name}")).status_code == 404
    finally:
        api_docs._asset_bytes.cache_clear()
        api_docs.asset_manifest.cache_clear()


async def test_the_oauth_redirect_helper_page_is_gone(client):
    assert (await client.get("/docs/oauth2-redirect")).status_code == 404
