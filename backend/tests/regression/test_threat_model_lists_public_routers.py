"""THREAT_MODEL.md names every router that is reachable without a session.

Was: two public entry points were added after the document's last review —
``POST /api/v1/auth/demo-login`` and the ticket-authorised
``GET /api/v1/project-data-downloads/{data_job_id}`` — and it mentioned
neither. Nothing tied the document to ``PUBLIC_ROUTERS``.

Now the document has a "Public entry points" table, and this test fails when a
router joins ``PUBLIC_ROUTERS`` without a row (or a row outlives its router).
"""
from __future__ import annotations

import re
from pathlib import Path

from app.bootstrap import PUBLIC_ROUTERS

ROOT = Path(__file__).resolve().parents[3]
_ROW = re.compile(r"^\| `routers/([a-z_]+)\.py`", re.MULTILINE)


def _section() -> str:
    text = (ROOT / "THREAT_MODEL.md").read_text(encoding="utf-8")
    start = text.index("## Public entry points")
    return text[start:text.index("\n## ", start + 1)]


def _public_router_modules() -> set[str]:
    import importlib
    import pkgutil

    import app.routers as routers_package

    owners: dict[int, str] = {}
    for module_info in pkgutil.iter_modules(routers_package.__path__):
        module = importlib.import_module(f"app.routers.{module_info.name}")
        for value in vars(module).values():
            owners.setdefault(id(value), module_info.name)
    modules = {owners.get(id(router)) for router in PUBLIC_ROUTERS}
    assert None not in modules, "a public router is not defined in app/routers/ — extend this test"
    return {name for name in modules if name is not None}


def test_every_public_router_has_a_row() -> None:
    documented = set(_ROW.findall(_section()))
    live = _public_router_modules()
    assert live - documented == set(), (
        f"PUBLIC_ROUTERS gained {sorted(live - documented)}: add a row to 'Public entry points' in "
        "THREAT_MODEL.md saying what the router accepts instead of a session"
    )
    assert documented - live == set(), f"THREAT_MODEL.md lists routers that are no longer public: {sorted(documented - live)}"


def test_the_two_entry_points_the_review_found_missing_are_described() -> None:
    section = _section()
    assert "/api/v1/auth/demo-login" in section and "DEMO_MODE" in section
    assert "/api/v1/project-data-downloads/{data_job_id}" in section and "single-use ticket" in section
