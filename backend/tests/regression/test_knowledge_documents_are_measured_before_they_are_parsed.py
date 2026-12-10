"""An uploaded knowledge document is measured before it is read and parsed.

The connector read the whole object with no size limit and handed it to
python-docx or pypdf on the event loop. The PRD upload measured a .docx first;
this path did not.
"""
from __future__ import annotations

import io
import uuid
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.connectors import document_connector as dc
from app.services.connectors.base import ConnectorFetchError
from app.services.connectors.document_connector import DocumentConnector

PROJECT = uuid.uuid4()


def _storage(content: bytes, size: int | None = None) -> SimpleNamespace:
    head = None if size is None else SimpleNamespace(size=size)
    return SimpleNamespace(
        get_object_content=AsyncMock(return_value=content),
        head_object=AsyncMock(return_value=head),
    )


async def _fetch(storage: SimpleNamespace, name: str):
    with patch("app.db.storage.get_storage_provider", return_value=storage):
        return await DocumentConnector().fetch_content(f"{PROJECT}/{name}", project_id=PROJECT)


def _docx_like(parts: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_an_object_over_the_limit_is_never_downloaded() -> None:
    storage = _storage(b"", size=dc.MAX_DOCUMENT_BYTES + 1)
    with pytest.raises(ConnectorFetchError, match="larger than 50 MB"):
        await _fetch(storage, "big.pdf")
    storage.get_object_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_store_that_reports_no_size_is_still_limited(monkeypatch) -> None:
    monkeypatch.setattr(dc, "MAX_DOCUMENT_BYTES", 10)
    with pytest.raises(ConnectorFetchError, match="was not read"):
        await _fetch(_storage(b"x" * 11), "notes.txt")


@pytest.mark.asyncio
async def test_a_docx_that_inflates_past_the_limit_is_not_parsed(monkeypatch) -> None:
    monkeypatch.setattr(dc, "MAX_DOCX_INFLATED_BYTES", 1024 * 1024)
    bomb = _docx_like({"word/document.xml": b"\0" * (2 * 1024 * 1024)})
    assert len(bomb) < 10_000
    with patch("docx.Document", side_effect=AssertionError("parsed")):
        with pytest.raises(ConnectorFetchError, match="expands to more than"):
            await _fetch(_storage(bomb, size=len(bomb)), "bomb.docx")


@pytest.mark.asyncio
async def test_a_docx_with_too_many_parts_is_not_parsed(monkeypatch) -> None:
    monkeypatch.setattr(dc, "MAX_DOCX_MEMBERS", 5)
    many = _docx_like({f"word/p{n}.xml": b"<x/>" for n in range(6)})
    with patch("docx.Document", side_effect=AssertionError("parsed")):
        with pytest.raises(ConnectorFetchError, match="parts"):
            await _fetch(_storage(many), "many.docx")


@pytest.mark.asyncio
async def test_a_docx_that_is_not_a_zip_is_refused() -> None:
    with pytest.raises(ConnectorFetchError, match="not a valid .docx"):
        await _fetch(_storage(b"not a zip at all"), "broken.docx")


@pytest.mark.asyncio
async def test_a_pdf_with_too_many_pages_is_not_read(monkeypatch) -> None:
    monkeypatch.setattr(dc, "MAX_PDF_PAGES", 2)
    reader = SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: "t")] * 3)
    with patch("pypdf.PdfReader", return_value=reader):
        with pytest.raises(ConnectorFetchError, match="more than 2 pages"):
            await _fetch(_storage(b"%PDF-1.7"), "long.pdf")


@pytest.mark.asyncio
async def test_extraction_that_does_not_finish_is_abandoned(monkeypatch) -> None:
    import time

    monkeypatch.setattr(dc, "EXTRACTION_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(dc, "_extract_text", lambda *_a: time.sleep(0.4) or "late")
    with pytest.raises(ConnectorFetchError, match="timed out"):
        await _fetch(_storage(b"text"), "slow.txt")


@pytest.mark.asyncio
async def test_an_ordinary_document_is_extracted_off_the_event_loop() -> None:
    import threading

    seen: list[str] = []
    real = dc._extract_text

    def recording(*args):
        seen.append(threading.current_thread().name)
        return real(*args)

    with patch.object(dc, "_extract_text", recording):
        content = await _fetch(_storage(b"# Runbook\n\nRestart the worker.", size=30), "runbook.md")
    assert "Restart the worker." in content.raw_text
    assert seen and seen[0] != threading.main_thread().name
