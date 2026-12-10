"""Document upload connector — reads uploaded files from MinIO and extracts text."""
from __future__ import annotations

import asyncio
import io
import time
import uuid
from typing import Optional

import structlog

from app.core.config import settings
from app.services.connectors.base import (
    ConnectorFetchError,
    FetchedContent,
    KnowledgeConnectorBase,
)

logger = structlog.get_logger(__name__)

#: The largest stored document that is read for extraction.
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
#: A .docx is a ZIP of XML and media: what it may inflate to, and how many
#: parts it may hold, before python-docx opens it.
MAX_DOCX_INFLATED_BYTES = 200 * 1024 * 1024
MAX_DOCX_MEMBERS = 5000
#: Pages of a PDF that are read.
MAX_PDF_PAGES = 5000
#: Extraction runs in a thread; the sync waits this long for it.
EXTRACTION_TIMEOUT_SECONDS = 120


def uploaded_document_key_error(storage_key: str, project_id: uuid.UUID | str | None) -> Optional[str]:
    """Why ``storage_key`` may not be read for ``project_id``; None when it may.

    The knowledge bucket is shared: every project's objects live under
    ``<project id>/``. A key is the project's own only when it starts with
    that prefix, names an object below it, and has no ``.`` / ``..`` segment
    or backslash (a filesystem-backed store resolves those, so
    ``<A>/../<B>/file`` would land in project B).
    """
    if project_id is None:
        return "The document's project was not given, so its storage key cannot be checked."
    prefix = f"{project_id}/"
    key = storage_key or ""
    segments = key.split("/")
    if (
        not key.startswith(prefix)
        or len(key) == len(prefix)
        or "\\" in key
        or any(segment in ("", ".", "..") for segment in segments)
    ):
        return (
            f"An uploaded document's storage key must start with its project's id ('{prefix}') "
            "and must not contain '.', '..' or empty path segments or backslashes. "
            "Use the key of a document uploaded to this project."
        )
    return None


class DocumentConnector(KnowledgeConnectorBase):
    """Handles uploaded_document source type — downloads from MinIO and extracts text."""

    connector_type = "uploaded_document"

    async def test_connection(self) -> dict:
        t_start = time.monotonic()
        try:
            from app.db.storage import get_storage_provider
            storage = get_storage_provider()
            async with asyncio.timeout(settings.KNOWLEDGE_SYNC_TIMEOUT_SECONDS):
                await storage.probe_bucket(bucket=settings.KNOWLEDGE_DOCS_BUCKET)
        except Exception as exc:
            logger.warning("knowledge_document_storage_probe_failed", error_type=type(exc).__name__)
            timed_out = isinstance(exc, TimeoutError)
            return {
                "success": False,
                "latency_ms": int((time.monotonic() - t_start) * 1000),
                "error": "storage_timeout" if timed_out else "storage_unavailable",
                "detail": (
                    "Knowledge document storage probe timed out"
                    if timed_out else "Cannot access knowledge document storage"
                ),
            }
        return {
            "success": True,
            "latency_ms": int((time.monotonic() - t_start) * 1000),
            "error": None,
            "detail": "Knowledge document storage is accessible",
        }

    async def fetch_content(
        self,
        canonical_url: str,
        external_id: Optional[str] = None,
        *,
        project_id: uuid.UUID | str | None = None,
    ) -> FetchedContent:
        """Download file from MinIO and extract text content.

        canonical_url is the MinIO object key for uploaded documents.
        ``project_id`` is the source's project: the key must sit under it.
        Checked here as well as on create so a row stored before the create
        check existed is refused at sync, before storage is read.
        """
        storage_key = canonical_url
        key_error = uploaded_document_key_error(storage_key, project_id)
        if key_error is not None:
            raise ConnectorFetchError(key_error)
        filename = storage_key.rsplit("/", 1)[-1] if "/" in storage_key else storage_key

        try:
            from app.db.storage import get_storage_provider
            storage = get_storage_provider()
            async with asyncio.timeout(settings.KNOWLEDGE_SYNC_TIMEOUT_SECONDS):
                # Asked for its size first, so an oversized object is never
                # read into memory.
                head = await storage.head_object(key=storage_key, bucket=settings.KNOWLEDGE_DOCS_BUCKET)
                if head is not None and int(getattr(head, "size", 0) or 0) > MAX_DOCUMENT_BYTES:
                    raise _TooLarge()
                file_bytes = await storage.get_object_content(
                    key=storage_key, bucket=settings.KNOWLEDGE_DOCS_BUCKET
                )
        except _TooLarge:
            raise ConnectorFetchError(_too_large_message(filename)) from None
        except FileNotFoundError:
            raise ConnectorFetchError("Document not found in storage") from None
        except Exception as exc:
            logger.warning("knowledge_document_storage_read_failed", error_type=type(exc).__name__)
            message = (
                "Knowledge document storage read timed out"
                if isinstance(exc, TimeoutError) else "Failed to download document from storage"
            )
            raise ConnectorFetchError(message, retryable=True) from None

        if len(file_bytes) > MAX_DOCUMENT_BYTES:
            raise ConnectorFetchError(_too_large_message(filename))

        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        try:
            # Parsing a PDF or a DOCX is synchronous and can take long: it runs
            # in a thread so the event loop stays free, and the sync gives up
            # on it after a fixed time.
            async with asyncio.timeout(EXTRACTION_TIMEOUT_SECONDS):
                raw_text = await asyncio.to_thread(_extract_text, file_bytes, ext, filename)
        except ConnectorFetchError:
            raise
        except TimeoutError:
            raise ConnectorFetchError(f"Text extraction timed out for {filename}") from None
        except Exception as exc:
            raise ConnectorFetchError(f"Text extraction failed for {filename}: {exc}")

        if not raw_text.strip():
            raise ConnectorFetchError(f"No text content extracted from {filename}")

        return FetchedContent(
            raw_text=raw_text,
            content_hash=FetchedContent.compute_hash(raw_text),
            title=f"Document: {filename}",
            source_url=storage_key,
            metadata={
                "connector": "document",
                "filename": filename,
                "file_type": ext,
                "size_bytes": len(file_bytes),
            },
        )


class _TooLarge(Exception):
    """The stored object is over :data:`MAX_DOCUMENT_BYTES`."""


def _too_large_message(filename: str) -> str:
    return f"{filename} is larger than {MAX_DOCUMENT_BYTES // (1024 * 1024)} MB and was not read"


def _refuse_oversized_docx(file_bytes: bytes) -> None:
    """Measure a .docx before python-docx opens it.

    The file is compressed XML, so a small upload can inflate to gigabytes,
    and python-docx parses every part it loads. ``zipfile`` never reads past
    the size an entry declares, so the declared sizes bound what is read.
    """
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            members = archive.infolist()
            inflated = sum(max(0, member.file_size) for member in members)
    except Exception as exc:  # not a ZIP, truncated, encrypted
        raise ConnectorFetchError("The document is not a valid .docx file") from exc
    if len(members) > MAX_DOCX_MEMBERS or inflated > MAX_DOCX_INFLATED_BYTES:
        raise ConnectorFetchError(
            "The .docx expands to more than "
            f"{MAX_DOCX_INFLATED_BYTES // (1024 * 1024)} MB or {MAX_DOCX_MEMBERS} parts and was not read"
        )


def _extract_text(file_bytes: bytes, ext: str, filename: str) -> str:
    """Route to appropriate text extractor based on file extension."""
    if ext == "pdf":
        return _extract_pdf(file_bytes)
    if ext in ("docx", "doc"):
        return _extract_docx(file_bytes)
    if ext in ("md", "markdown", "rst", "txt"):
        return _extract_plaintext(file_bytes, filename)
    raise ConnectorFetchError(f"Unsupported file type: .{ext}")


def _extract_pdf(file_bytes: bytes) -> str:
    """Extract text from PDF using pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ConnectorFetchError(
            "pypdf is not installed — required for PDF extraction (pip install pypdf)"
        )

    try:
        reader = PdfReader(io.BytesIO(file_bytes))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ConnectorFetchError(
                f"The PDF has more than {MAX_PDF_PAGES} pages and was not read"
            )
        parts: list[str] = []
        for i, page in enumerate(reader.pages):
            text = page.extract_text()
            if text and text.strip():
                parts.append(f"--- Page {i + 1} ---\n{text.strip()}")
        return "\n\n".join(parts)
    except ConnectorFetchError:
        raise
    except Exception as exc:
        raise ConnectorFetchError(f"pypdf failed to parse PDF: {exc}") from exc


def _extract_docx(file_bytes: bytes) -> str:
    """Extract text from DOCX using python-docx."""
    try:
        from docx import Document
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError:
        raise ConnectorFetchError(
            "python-docx is not installed — required for DOCX extraction (pip install python-docx)"
        )

    _refuse_oversized_docx(file_bytes)
    doc = Document(io.BytesIO(file_bytes))
    parts: list[str] = []

    # Walk the document body rather than ``doc.paragraphs`` followed by
    # ``doc.tables``. The latter groups all tables after all paragraphs, which
    # changes the source order before the text is chunked and embedded.
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = para.text.strip()
            if not text:
                continue

            style_name = (para.style.name or "").lower() if para.style else ""
            if "heading 1" in style_name:
                parts.append(f"# {text}")
            elif "heading 2" in style_name:
                parts.append(f"## {text}")
            elif "heading 3" in style_name:
                parts.append(f"### {text}")
            elif "list" in style_name:
                parts.append(f"- {text}")
            else:
                parts.append(text)
        elif isinstance(child, CT_Tbl):
            table = Table(child, doc)
            table_rows: list[str] = []
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                table_rows.append("| " + " | ".join(cells) + " |")
            if table_rows:
                parts.append("\n".join(table_rows))

    return "\n\n".join(parts)


def _extract_plaintext(file_bytes: bytes, filename: str) -> str:
    """Extract text from plain text, Markdown, or RST files."""
    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return file_bytes.decode(encoding)
        except (UnicodeDecodeError, ValueError):
            continue
    raise ConnectorFetchError(f"Cannot decode text file {filename} — unsupported encoding")
