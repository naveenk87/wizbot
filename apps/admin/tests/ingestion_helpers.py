"""Helpers for the knowledge ingestion tests (WIZ-5): sample files, fake DNS, fake embedders.

Purpose:
    Builds real PDF and DOCX files in memory (so extraction runs on real parsers), a resolver
    that answers DNS from a dict, an httpx transport that serves canned pages, and embedders
    that record what they were asked or fail on demand.

How it is used:
    Imported by tests/test_ingestion_*.py.

Contents:
    make_pdf(pages), make_docx(): sample documents.
    fake_resolver(mapping): a UrlFetcher resolver.
    pages_transport(pages): an httpx.MockTransport serving {url: (status, headers, body)}.
    RecordingEmbedder: HashingEmbedder that records batches, item statuses and can fail.
    inline_pipeline(**kwargs): an inline IngestionPipeline on the hashing embedder.
"""

from __future__ import annotations

import io

import httpx

from wizbot_admin.ingestion.embeddings import EmbeddingError, HashingEmbedder
from wizbot_admin.ingestion.fetch import UrlFetcher
from wizbot_admin.ingestion.pipeline import IngestionPipeline


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(pages: list[str]) -> bytes:
    """A valid PDF with one line of Helvetica text per page."""
    objects: list[bytes] = []
    n_pages = len(pages)
    font_id = 3 + 2 * n_pages
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n_pages))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    for i, text in enumerate(pages):
        content = f"BT /F1 12 Tf 72 720 Td ({_pdf_escape(text)}) Tj ET".encode()
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {4 + 2 * i} 0 R >>"
            ).encode()
        )
        objects.append(
            f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out.getvalue()


def make_docx() -> bytes:
    """A Word document with a title, two headings, paragraphs and a table."""
    import docx

    document = docx.Document()
    document.add_heading("Acme Bakery handbook", level=0)
    document.add_paragraph("Welcome to the bakery.")
    document.add_heading("Opening hours", level=1)
    document.add_paragraph("We open at 7am on weekdays and 9am on Saturdays.")
    document.add_heading("Prices", level=2)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Sourdough", "4.50"
    table.cell(1, 0).text, table.cell(1, 1).text = "Croissant", "2.20"
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def fake_resolver(mapping: dict[str, list[str]]):
    """A resolver answering from `mapping` (host -> addresses); unknown hosts don't resolve."""
    calls: list[str] = []

    def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        return list(mapping.get(host, []))

    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


def pages_transport(pages: dict[str, tuple[int, dict, bytes]]):
    """Serve canned responses keyed by the requested URL (as sent: the IP plus path)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        key = str(request.url)
        if key not in pages:
            return httpx.Response(404)
        status, headers, body = pages[key]
        return httpx.Response(status, headers=headers, content=body)

    transport = httpx.MockTransport(handler)
    transport.seen = seen  # type: ignore[attr-defined]
    return transport


class RecordingEmbedder(HashingEmbedder):
    """The hashing embedder, recording calls; set `fail` to raise EmbeddingError."""

    def __init__(self, dimensions: int = 256):
        """Start with no calls recorded."""
        super().__init__(dimensions)
        self.batches: list[list[str]] = []
        self.queries: list[str] = []
        self.fail = False
        self.on_embed = None  # called before embedding documents (e.g. to read item status)

    def embed_documents(self, texts):
        """Record, optionally fail, then embed."""
        if self.on_embed:
            self.on_embed()
        if self.fail:
            raise EmbeddingError("provider down")
        self.batches.append(list(texts))
        return super().embed_documents(texts)

    def embed_query(self, text):
        """Record, optionally fail, then embed."""
        if self.fail:
            raise EmbeddingError("provider down")
        self.queries.append(text)
        return super().embed_query(text)


def inline_pipeline(embedder=None, **kwargs) -> IngestionPipeline:
    """An IngestionPipeline that processes items inside submit(), on the hashing embedder."""
    kwargs.setdefault("fetcher", UrlFetcher(resolver=fake_resolver({})))
    return IngestionPipeline(embedder or RecordingEmbedder(), inline=True, **kwargs)
