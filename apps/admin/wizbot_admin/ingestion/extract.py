"""Extracting text, with headings or page numbers, from knowledge sources (WIZ-5).

Purpose:
    Turns each kind of source into Sections for the chunker:
    - pasted text and TXT files: Markdown-style `#` headings split the text;
    - PDFs: one section per page, numbered from 1 (pypdf);
    - DOCX: Word heading styles (Title, Heading 1-9) become headings; tables become `|` rows
      so they stay together (python-docx);
    - web pages: h1-h6 become headings; script, style, navigation, header, footer, aside and
      form content is dropped; tables become `|` rows; list items become `-` lines.
    Uploads are checked before parsing: a DOCX whose files would unzip to more than
    MAX_UNZIPPED_BYTES is refused (a zip bomb).

How it is used:
    ingestion.pipeline.IngestionPipeline calls extract_text, extract_file (uploads) or
    extract_fetched (URLs, after ingestion.fetch).

Contents:
    ExtractError: the content couldn't be read (message is shown to the admin).
    extract_text(text), extract_pdf(data), extract_docx(data), extract_html(html).
    extract_file(data, filename, content_type), extract_fetched(fetched).
"""

from __future__ import annotations

import io
import logging
import zipfile
from html.parser import HTMLParser
from pathlib import PurePath

from .chunking import Section, normalise, sections_from_markdown
from .fetch import Fetched

log = logging.getLogger("wizbot_admin.ingestion")

MAX_UNZIPPED_BYTES = 200 * 1024 * 1024


class ExtractError(ValueError):
    """The content couldn't be read. `message` is shown on the item."""

    def __init__(self, message: str):
        """Keep the admin-facing message."""
        super().__init__(message)
        self.message = message


def extract_text(text: str) -> list[Section]:
    """Pasted text or a TXT file: sections at `#` headings."""
    return sections_from_markdown(text)


def _decode_text(data: bytes, charset: str | None = None) -> str:
    for encoding in (charset, "utf-8-sig"):
        if not encoding:
            continue
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def extract_pdf(data: bytes) -> list[Section]:
    """One section per page that has text, with its page number (from 1)."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ExtractError("This PDF is password-protected. Upload a copy without a password.")
        sections = []
        for number, page in enumerate(reader.pages, start=1):
            text = normalise(page.extract_text() or "")
            if text:
                sections.append(Section(text, None, number))
    except ExtractError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, OSError) as exc:
        log.info("pdf could not be read: %s", exc)
        raise ExtractError(
            "This PDF couldn't be read. Check it opens, then upload it again."
        ) from exc
    return sections


def _check_zip(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            total = sum(info.file_size for info in zf.infolist())
    except zipfile.BadZipFile as exc:
        raise ExtractError("This Word document couldn't be read.") from exc
    if total > MAX_UNZIPPED_BYTES:
        raise ExtractError("This Word document is too large once unpacked.")


def _heading_level(style_name: str) -> int | None:
    name = style_name.strip().lower()
    if name == "title":
        return 1
    if name.startswith("heading"):
        digits = name.removeprefix("heading").strip()
        if digits.isdigit():
            return min(int(digits), 6)
    return None


def extract_docx(data: bytes) -> list[Section]:
    """Paragraphs and tables in order; heading styles start sections."""
    _check_zip(data)
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - python-docx raises many kinds on bad files
        log.info("docx could not be read: %s", exc)
        raise ExtractError("This Word document couldn't be read.") from exc
    lines: list[str] = []
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if not text:
                continue
            level = _heading_level(block.style.name if block.style is not None else "")
            lines.append(f"{'#' * level} {text}" if level else text)
            lines.append("")
        elif isinstance(block, Table):
            for row in block.rows:
                cells = [" ".join(c.text.split()) for c in row.cells]
                # Merged cells repeat; keep each value once per row.
                cells = list(dict.fromkeys(cells))
                lines.append("| " + " | ".join(cells) + " |")
            lines.append("")
    return sections_from_markdown("\n".join(lines))


class _HtmlText(HTMLParser):
    """Collects readable text from HTML as Markdown-like lines."""

    SKIP = {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "nav",
        "footer",
        "header",
        "aside",
        "form",
        "iframe",
        "object",
        "head",
    }
    BLOCK = {
        "p",
        "div",
        "section",
        "article",
        "main",
        "br",
        "hr",
        "blockquote",
        "pre",
        "dl",
        "dt",
        "dd",
        "ul",
        "ol",
        "table",
        "figure",
        "figcaption",
        "address",
    }
    HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.line: list[str] = []
        self.skip_depth = 0
        self.heading: int | None = None
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.title: str | None = None
        self._in_title = False

    def _flush(self, blank: bool = True) -> None:
        text = " ".join("".join(self.line).split())
        if text:
            self.out.append(f"{'#' * self.heading} {text}" if self.heading else text)
        if blank:
            self.out.append("")
        self.line = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in self.HEADINGS:
            self._flush()
            self.heading = self.HEADINGS[tag]
        elif tag == "tr":
            self._flush(blank=False)
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []
        elif tag == "li":
            self._flush(blank=False)
            self.line.append("- ")
        elif tag in self.BLOCK:
            self._flush(blank=tag != "br")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag in self.HEADINGS:
            self._flush()
            self.heading = None
        elif tag in {"td", "th"} and self.row is not None and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if any(self.row):
                self.out.append("| " + " | ".join(self.row) + " |")
            self.row = None
        elif tag == "table":
            self.out.append("")
        elif tag == "li":
            self._flush(blank=False)
        elif tag in self.BLOCK:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._in_title and self.title is None and data.strip():
            self.title = " ".join(data.split())
        if self.skip_depth:
            return
        if self.cell is not None:
            self.cell.append(data)
        elif self.row is None:
            self.line.append(data)

    def text(self) -> str:
        self._flush()
        return "\n".join(self.out)


def extract_html(html: str) -> list[Section]:
    """Readable text of a web page, with h1-h6 as headings."""
    parser = _HtmlText()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:  # noqa: BLE001 - HTMLParser is lenient; anything else is a bad page
        raise ExtractError("This web page couldn't be read.") from exc
    sections = sections_from_markdown(parser.text())
    # Text before the first heading is cited by the page's <title>.
    return [
        Section(s.text, s.heading or parser.title, s.page) if parser.title else s for s in sections
    ]


def extract_file(data: bytes, filename: str | None, content_type: str | None) -> list[Section]:
    """An uploaded PDF, DOCX or TXT file."""
    ext = PurePath(filename or "").suffix.lower()
    if ext == ".pdf" or content_type == "application/pdf":
        return extract_pdf(data)
    if ext == ".docx" or (content_type or "").endswith("wordprocessingml.document"):
        return extract_docx(data)
    if ext == ".txt" or (content_type or "").startswith("text/"):
        return extract_text(_decode_text(data))
    raise ExtractError("This file type can't be read. Upload a PDF, Word or text file.")


def extract_fetched(fetched: Fetched) -> list[Section]:
    """A fetched web page, PDF, Word document or text file."""
    if fetched.content_type == "application/pdf":
        return extract_pdf(fetched.body)
    if fetched.content_type.endswith("wordprocessingml.document"):
        return extract_docx(fetched.body)
    text = _decode_text(fetched.body, fetched.charset)
    if fetched.content_type in {"text/plain", "text/markdown"}:
        return extract_text(text)
    return extract_html(text)
