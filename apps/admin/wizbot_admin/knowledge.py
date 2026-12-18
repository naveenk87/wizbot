"""Knowledge items (WIZ-6): validation, storage and the hand-off to the ingestion pipeline.

Purpose:
    A business adds knowledge as pasted text, an uploaded file (PDF, DOCX, TXT) or a URL. This
    module checks each submission against the limits (enforced here, on the server, whatever the
    browser did), stores it as a knowledge_items row with status "pending", and hands it to the
    ingestion pipeline. The pipeline (WIZ-5, wizbot_admin.ingestion) extracts the text, splits
    it into chunks, embeds them into the vector database and reports back through
    record_result().

How it is used:
    routers/knowledge.py calls the validate_* functions, create_item, list_items, get_item,
    update_item (WIZ-61), delete_item and search. main.create_app puts a KnowledgePipeline on
    app.state.knowledge: ingestion.IngestionPipeline when an embedding provider is configured,
    otherwise NotConnectedPipeline. Tests pass their own fake or an inline IngestionPipeline.

Contents:
    KINDS, STATUSES, FILE_TYPES: the item types, statuses and accepted file types.
    KnowledgeError: a submission that breaks a rule (message is shown to the admin).
    PipelineUnavailable: the pipeline can't be reached (retrieval, removal).
    RetrievedChunk: one chunk a test question matched.
    KnowledgePipeline: the interface ingestion implements (submit, reingest, remove, search;
    optional attach, start, close hooks that create_app calls when present).
    call_hook(pipeline, name, *args): run an optional hook.
    NotConnectedPipeline: used when no embedding provider is set: items stay pending, search is
    unavailable.
    normalise_text, count_chars, validate_title, validate_text, validate_url, validate_file.
    create_item, list_items, get_item, update_item, delete_item, record_result, search,
    item_json.
"""

from __future__ import annotations

import io
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePath
from typing import Protocol
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import KnowledgeItem, utcnow

log = logging.getLogger("wizbot_admin")

KINDS = ("text", "file", "url")
STATUSES = ("pending", "processing", "ready", "failed")
# Extension -> (label, content type). The file's first bytes are checked too, not only its name.
FILE_TYPES = {
    ".pdf": ("PDF", "application/pdf"),
    ".docx": ("Word", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".txt": ("Text", "text/plain"),
}
TITLE_MAX = 200
URL_MAX = 2048
QUESTION_MAX = 1000
SEARCH_LIMIT = 5


class KnowledgeError(ValueError):
    """A submission that breaks a rule. `status_code` is 413 for too large, else 422."""

    def __init__(self, message: str, field: str, status_code: int = 422):
        """Keep the message for the admin, the form field it is about, and the HTTP status."""
        super().__init__(message)
        self.message = message
        self.field = field
        self.status_code = status_code


class PipelineUnavailable(RuntimeError):
    """The ingestion pipeline or retrieval service can't be reached or isn't connected."""


@dataclass(frozen=True)
class RetrievedChunk:
    """One chunk retrieval matched: its item, text, score, and heading or page if known."""

    item_id: str
    text: str
    score: float | None = None
    heading: str | None = None
    page: int | None = None
    chunk_id: int | None = None  # the vector store's row id, when it has one (WIZ-34 logs it)


class KnowledgePipeline(Protocol):
    """What the admin needs from knowledge ingestion and retrieval (implemented by WIZ-5).

    submit(item): queue a new item for extraction, chunking and embedding. Return quickly;
        report progress later with record_result(db, item.id, status=..., chunk_count=...).
        The item's content is on the row: `text`, `file_data` (+ filename, content_type) or `url`.
    reingest(item_id): queue an edited item (WIZ-61) to be chunked and embedded again. Its old
        chunks stay searchable until the new ones replace them. A run that read the item before
        the edit (an older content_version) must not keep its chunks or report its result.
    remove(item): delete every chunk of the item from the vector database. Raise
        PipelineUnavailable if that can't be done, so the item is kept and can be retried.
    search(business_id, question, limit): the top chunks for a question, only from this
        business's items. Raise PipelineUnavailable if retrieval can't be reached.

    Optional hooks, called by main.create_app when the pipeline has them:
    attach(engine, session_factory) once the database exists; start() when the app starts
    (e.g. resume items left pending); close() when it stops.
    """

    def submit(self, item: KnowledgeItem) -> None:
        """Queue `item` for ingestion."""

    def reingest(self, item_id: str) -> None:
        """Queue an edited item to be processed again; its chunks are replaced."""

    def remove(self, item: KnowledgeItem) -> None:
        """Delete `item`'s chunks from the vector database."""

    def search(self, business_id: str, question: str, limit: int) -> list[RetrievedChunk]:
        """The top `limit` chunks matching `question` in this business's knowledge."""


class NotConnectedPipeline:
    """No embedding provider configured: items are stored and stay pending; nothing is indexed."""

    def submit(self, item: KnowledgeItem) -> None:
        """Nothing to queue to; the item waits as pending until a provider is configured."""
        log.info("knowledge item %s stored; no EMBEDDING_PROVIDER, so not ingested", item.id)

    def reingest(self, item_id: str) -> None:
        """Nothing to queue to; the edited item waits as pending like a new one."""
        log.info("knowledge item %s edited; no EMBEDDING_PROVIDER, so not ingested", item_id)

    def remove(self, item: KnowledgeItem) -> None:
        """Nothing was ever indexed, so there is nothing to remove."""

    def search(self, business_id: str, question: str, limit: int) -> list[RetrievedChunk]:
        """Retrieval doesn't exist yet."""
        raise PipelineUnavailable("Knowledge retrieval isn't connected yet.")


def call_hook(pipeline: KnowledgePipeline, name: str, *args) -> None:
    """Call the pipeline's optional attach/start/close hook if it has one."""
    hook = getattr(pipeline, name, None)
    if callable(hook):
        hook(*args)


def normalise_text(text: str) -> str:
    """Use \\n line endings, as the browser's live count does (forms submit \\r\\n)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def count_chars(text: str) -> int:
    """Characters as the limit counts them: Unicode code points, after normalise_text."""
    return len(text)


def validate_title(title: str | None, fallback: str = "") -> str:
    """A trimmed title of at most TITLE_MAX characters; `fallback` when it is left empty."""
    title = " ".join((title or "").split()) or " ".join(fallback.split())[:TITLE_MAX]
    if not title:
        raise KnowledgeError("Give this knowledge a title.", "title")
    if len(title) > TITLE_MAX:
        raise KnowledgeError(f"Keep the title to {TITLE_MAX} characters or fewer.", "title")
    return title


def validate_text(text: str | None, max_chars: int) -> str:
    """The pasted text with \\n line endings, or KnowledgeError if empty or over `max_chars`."""
    text = normalise_text(text or "")
    if not text.strip():
        raise KnowledgeError("Paste some text to add.", "text")
    n = count_chars(text)
    if n > max_chars:
        raise KnowledgeError(
            f"The text is {n:,} characters. The limit is {max_chars:,}; "
            "split it into more than one item.",
            "text",
            413,
        )
    return text


def validate_url(url: str | None) -> str:
    """An http(s) URL with a host and no user name or password in it."""
    url = (url or "").strip()
    if not url:
        raise KnowledgeError("Enter the web address to add.", "url")
    if len(url) > URL_MAX:
        raise KnowledgeError(f"Keep the address to {URL_MAX} characters or fewer.", "url")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
        parts = None
    if parts is None or parts.scheme not in {"http", "https"} or not host:
        raise KnowledgeError("Enter a full web address starting with https:// or http://.", "url")
    if parts.username or parts.password:
        raise KnowledgeError("Leave the user name and password out of the address.", "url")
    return url


def _looks_like(ext: str, data: bytes) -> bool:
    if ext == ".pdf":
        return data.startswith(b"%PDF-")
    if ext == ".docx":
        if not data.startswith(b"PK\x03\x04"):
            return False
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                return "word/document.xml" in zf.namelist()
        except zipfile.BadZipFile:
            return False
    # .txt: UTF-8 text without NUL bytes.
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return True


def validate_file(filename: str | None, data: bytes, max_bytes: int) -> tuple[str, str]:
    """(safe filename, content type) for an accepted upload, or KnowledgeError.

    `data` may be one byte longer than `max_bytes` (the caller reads max_bytes + 1) so an
    oversized file is caught without reading all of it.
    """
    name = PurePath((filename or "").replace("\\", "/")).name.strip()
    if not name:
        raise KnowledgeError("Choose a file to upload.", "file")
    ext = PurePath(name).suffix.lower()
    accepted = ", ".join(label for label, _ in FILE_TYPES.values())
    if ext not in FILE_TYPES:
        raise KnowledgeError(
            f"{name} isn't a supported file. Upload {accepted} (.pdf, .docx, .txt).", "file"
        )
    if len(data) > max_bytes:
        raise KnowledgeError(
            f"{name} is larger than the {max_bytes / 1024 / 1024:g} MB limit.", "file", 413
        )
    if not data:
        raise KnowledgeError(f"{name} is empty.", "file")
    if not _looks_like(ext, data):
        raise KnowledgeError(f"{name} doesn't look like a {FILE_TYPES[ext][0]} file.", "file")
    return name[:255], FILE_TYPES[ext][1]


def create_item(
    db: Session, pipeline: KnowledgePipeline, business_id: str, kind: str, title: str, **content
) -> KnowledgeItem:
    """Store a validated item as pending, then hand it to the pipeline.

    `content` is text=..., or file_data=..., filename=..., content_type=..., or url=....
    If the pipeline refuses it, the item is kept and marked failed with the reason.
    """
    item = KnowledgeItem(
        business_id=business_id, kind=kind, title=title, status="pending", **content
    )
    if item.text is not None:
        item.char_count = count_chars(item.text)
    if item.file_data is not None:
        item.size_bytes = len(item.file_data)
    db.add(item)
    db.commit()
    try:
        pipeline.submit(item)
    except Exception:  # noqa: BLE001 - any failure to queue is shown on the item, not a 500
        log.exception("knowledge item %s could not be queued", item.id)
        record_result(
            db,
            item.id,
            status="failed",
            error="Couldn't start processing. Delete it and try again.",
        )
    db.refresh(item)
    return item


def list_items(db: Session, business_id: str) -> list[KnowledgeItem]:
    """This business's items, newest first (content columns are not loaded)."""
    stmt = (
        select(KnowledgeItem)
        .where(KnowledgeItem.business_id == business_id)
        .order_by(KnowledgeItem.created_at.desc(), KnowledgeItem.id)
    )
    return list(db.scalars(stmt))


def get_item(db: Session, business_id: str, item_id: str) -> KnowledgeItem | None:
    """One item, only if it belongs to this business."""
    stmt = select(KnowledgeItem).where(
        KnowledgeItem.id == item_id, KnowledgeItem.business_id == business_id
    )
    return db.scalars(stmt).first()


def update_item(
    db: Session,
    pipeline: KnowledgePipeline,
    item: KnowledgeItem,
    title: str,
    text: str | None = None,
) -> bool:
    """Save an edited (already validated) title, and text for text items (WIZ-61).

    `text` None keeps the current text; only text items have editable text (ValueError
    otherwise). If nothing changed, nothing is saved or re-embedded and False is returned.
    Otherwise the item goes back to pending with a new content_version and is handed to
    pipeline.reingest; the title is part of every chunk's embedded text, so a title-only
    change is re-embedded too. If the pipeline refuses it, the item is marked failed.
    """
    if text is not None and item.kind != "text":
        raise ValueError("only text items have editable text")
    changes: dict = {}
    if title != item.title:
        changes["title"] = title
    if text is not None and text != item.text:
        changes["text"] = text
        changes["char_count"] = count_chars(text)
    if not changes:
        return False
    for name, value in changes.items():
        setattr(item, name, value)
    item.content_version = (item.content_version or 0) + 1
    item.status = "pending"
    item.chunk_count = None
    item.error = None
    item.updated_at = utcnow()
    db.commit()
    try:
        pipeline.reingest(item.id)
    except Exception:  # noqa: BLE001 - any failure to queue is shown on the item, not a 500
        log.exception("edited knowledge item %s could not be queued", item.id)
        record_result(
            db, item.id, status="failed", error="Couldn't start processing. Save it again."
        )
    db.refresh(item)
    return True


def delete_item(db: Session, pipeline: KnowledgePipeline, item: KnowledgeItem) -> None:
    """Remove the item's chunks from the vector database, then the item.

    Raises PipelineUnavailable (and keeps the item) if the chunks can't be removed.
    """
    pipeline.remove(item)
    db.delete(item)
    db.commit()


def record_result(
    db: Session,
    item_id: str,
    *,
    status: str,
    chunk_count: int | None = None,
    error: str | None = None,
) -> KnowledgeItem | None:
    """For the pipeline: set an item's status, chunk count and error. None if it's gone."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    item = db.get(KnowledgeItem, item_id)
    if item is None:
        return None
    item.status = status
    item.chunk_count = chunk_count if status == "ready" else None
    item.error = error if status == "failed" else None
    item.updated_at = utcnow()
    db.commit()
    return item


def search(
    db: Session,
    pipeline: KnowledgePipeline,
    business_id: str,
    question: str,
    limit: int = SEARCH_LIMIT,
) -> list[dict]:
    """Top chunks for a question, each with its source item; only this business's items.

    The Try a question card and answering.answer_question (WIZ-34) both use this.
    """
    chunks = pipeline.search(business_id, question, limit)
    ids = {c.item_id for c in chunks}
    items = {}
    if ids:
        stmt = select(KnowledgeItem).where(
            KnowledgeItem.business_id == business_id, KnowledgeItem.id.in_(ids)
        )
        items = {i.id: i for i in db.scalars(stmt)}
    # Drop anything from another business or a deleted item, whatever the pipeline returned.
    return [
        {
            "item_id": c.item_id,
            "title": items[c.item_id].title,
            "type": items[c.item_id].kind,
            "text": c.text,
            "score": c.score,
            "heading": c.heading,
            "page": c.page,
            "chunk_id": c.chunk_id,
        }
        for c in chunks
        if c.item_id in items
    ]


# WIZ-64: the room catalog link lives in the business's own knowledge, as an item titled
# "Room catalog" (any title with "catalog" or "catalogue" in it): a URL item's address, or the
# first web link in a text item. The reply sends it so the guest can pick their rooms.
_CATALOG_TITLE = re.compile(r"catalog", re.IGNORECASE)
_LINK = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


def first_link(text: str | None) -> str | None:
    """The first http(s) link in `text`, without trailing punctuation, or None."""
    match = _LINK.search(text or "")
    if not match:
        return None
    link = match.group(0).rstrip(".,;:!?")
    try:
        return validate_url(link)
    except KnowledgeError:
        return None


def catalog_link(db: Session, business_id: str) -> str | None:
    """The room catalog link from this business's knowledge (WIZ-64), or None.

    The newest item whose title contains "catalog" (so "catalogue" too) and that holds a
    link: a URL item's address, or the first http(s) link in a text item. Files are skipped.
    The item's ingestion status doesn't matter: a WhatsApp catalog link (wa.me/c/...) can't be
    fetched and embedded, but the address the admin typed is still the link. Never anything
    from another business, and never made up."""
    stmt = (
        select(KnowledgeItem)
        .where(
            KnowledgeItem.business_id == business_id,
            KnowledgeItem.kind.in_(("text", "url")),
        )
        .order_by(KnowledgeItem.updated_at.desc(), KnowledgeItem.created_at.desc())
    )
    for item in db.scalars(stmt):
        if not _CATALOG_TITLE.search(item.title or ""):
            continue
        link = item.url if item.kind == "url" else first_link(item.text)
        if link:
            return link
    return None


# WIZ-78 (Naveen): the message to add when nothing is free for the guest's dates lives in the
# business's own knowledge, as a text item titled "Booking full message" (any title with
# "booking full" in it). Its body is sent word for word after the "fully booked" line.
_BOOKING_FULL_TITLE = re.compile(r"booking[\s_-]*full", re.IGNORECASE)
BOOKING_FULL_MAX_CHARS = 1000


def booking_full_message(db: Session, business_id: str) -> str | None:
    """The "Booking full message" from this business's knowledge (WIZ-78), or None.

    The newest text item whose title contains "booking full" and whose body is not blank. Its
    ingestion status doesn't matter: the admin's own words are the message. Never anything
    from another business; cut at BOOKING_FULL_MAX_CHARS."""
    stmt = (
        select(KnowledgeItem)
        .where(KnowledgeItem.business_id == business_id, KnowledgeItem.kind == "text")
        .order_by(KnowledgeItem.updated_at.desc(), KnowledgeItem.created_at.desc())
    )
    for item in db.scalars(stmt):
        if not _BOOKING_FULL_TITLE.search(item.title or ""):
            continue
        text = (item.text or "").replace("\r\n", "\n").strip()
        if text:
            return text[:BOOKING_FULL_MAX_CHARS].strip()
    return None


def item_json(item: KnowledgeItem, include_text: bool = False) -> dict:
    """An item as JSON for /api/knowledge (file bytes are never included)."""
    out = {
        "id": item.id,
        "title": item.title,
        "type": item.kind,
        "status": item.status,
        "error": item.error,
        "chunk_count": item.chunk_count,
        "char_count": item.char_count,
        "url": item.url,
        "filename": item.filename,
        "content_type": item.content_type,
        "size_bytes": item.size_bytes,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
        "editable": ["title", "text"] if item.kind == "text" else ["title"],
    }
    if include_text and item.kind == "text":
        out["text"] = item.text
    return out
