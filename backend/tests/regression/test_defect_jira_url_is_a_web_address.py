"""A defect's Jira link is an http(s) address or nothing.

The value was stored as sent and one page linked it without the check the
other pages use, so ``javascript:...`` could be stored and rendered as a link.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.schemas import DefectIntakeRequest


def _request(url):
    return DefectIntakeRequest(
        project_id=uuid.uuid4(), title="Checkout fails", severity="P2", jira_ticket_url=url
    )


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(document.domain)//PROJ-1",
        "JaVaScRiPt:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "file:///etc/passwd",
        "//jira.example.test/browse/PROJ-1",
        "https:///browse/PROJ-1",
        "https://jira.example.test/browse/PROJ-1\njavascript:alert(1)",
        "https://jira.example.test/browse/PROJ 1",
        "\tjavascript:alert(1)",
    ],
)
def test_an_address_that_is_not_plain_http_is_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        _request(url)


@pytest.mark.parametrize(
    "url",
    ["https://jira.example.test/browse/PROJ-1", "http://jira.internal:8080/browse/PROJ-1"],
)
def test_a_web_address_is_kept(url: str) -> None:
    assert _request(url).jira_ticket_url == url


@pytest.mark.parametrize("url", [None, ""])
def test_no_address_stays_none(url) -> None:
    assert _request(url).jira_ticket_url is None


def test_the_quarantine_page_links_only_a_checked_address() -> None:
    page = (
        Path(__file__).resolve().parents[3] / "frontend/src/pages/QuarantinePage.tsx"
    ).read_text(encoding="utf-8")
    assert "href={row.defect_jira_url ?? undefined}" not in page
    assert "isSafeExternalUrl(row.defect_jira_url)" in page
