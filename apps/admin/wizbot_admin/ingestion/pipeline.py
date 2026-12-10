"""The knowledge ingestion pipeline: extract, chunk, embed, store, and search (WIZ-5).

Purpose:
    Implements wizbot_admin.knowledge.KnowledgePipeline. When the admin stores a knowledge item
    it calls submit(item); the pipeline queues the item on a small thread pool and returns.
    A worker then marks the item "processing", extracts its text (pasted text, PDF, DOCX, TXT
    or a URL fetched with SSRF guards), checks the size limits, splits it into chunks, embeds
    them and replaces the item's chunks in the vector store, and finally marks it "ready" with
    the chunk count, or "failed" with a message the admin can act on. On start-up, items left
    "pending" or "processing" (the app stopped part way) are queued again; re-ingesting is safe
    because writing an item's chunks replaces the old ones.

    Edits (WIZ-61): an edited item gets a new content_version and is queued again with
    reingest(). A run remembers the version it read; if the item was edited before it stores
    its chunks, it drops them and reports nothing (the edit's own run does the work). If the
    edit lands between the check and the write, the run notices afterwards and queues the item
    once more, so the newest content always ends up in the index.

    Switching the embedding model (WIZ-32): on attach, items whose chunks came from another
    model are set back to "pending" and re-embedded (search ignores their old vectors
    meanwhile). If the new model's vectors have another length, the pgvector table has to be
    rebuilt: with reembed_on_model_change (KNOWLEDGE_REEMBED_ON_MODEL_CHANGE, on in development)
    attach does it and re-queues every item; otherwise start-up stops with the steps to run
    `python -m wizbot_admin.reembed`.

How it is used:
    ingestion.build_pipeline(settings) builds one; main.create_app calls attach(engine,
    session_factory) (sets up the vector store), start() on start-up and close() on shutdown.
    The Knowledge page calls submit, remove and search through wizbot_admin.knowledge. Tests
    build one with inline=True, so submit processes the item before returning.

Contents:
    IngestionError: a rule the content broke (message is shown on the item).
    IngestionPipeline: submit, reingest, process, remove, search, attach, start, close, and
    requeue(item_ids) / rebuild_index() for switching embedding models.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, undefer

from .. import knowledge as kb
from ..models import KnowledgeItem
from .chunking import Chunk, Chunker, Section
from .embeddings import Embedder, EmbeddingError
from .extract import ExtractError, extract_fetched, extract_file, extract_text
from .fetch import FetchError, UrlFetcher
from .vector_store import DimensionMismatch, VectorStore, VectorStoreError, make_vector_store

log = logging.getLogger("wizbot_admin.ingestion")

GENERIC_ERROR = "Something went wrong while processing this. Delete it and add it again."
EMBEDDING_ERROR = "Couldn't reach the embedding service. Delete it and add it again later."
STORE_ERROR = "Couldn't save to the knowledge index. Delete it and add it again later."


class IngestionError(ValueError):
    """The content broke a rule (empty, too long). `message` is shown on the item."""

    def __init__(self, message: str):
        """Keep the admin-facing message."""
        super().__init__(message)
        self.message = message


class IngestionPipeline:
    """Background ingestion and retrieval over an Embedder and a VectorStore."""

    def __init__(
        self,
        embedder: Embedder,
        *,
        chunk_tokens: int = 500,
        overlap_tokens: int = 75,
        max_text_chars: int = 200_000,
        max_extracted_chars: int = 1_000_000,
        fetcher: UrlFetcher | None = None,
        vector_store: VectorStore | Callable[[Engine], VectorStore] | None = None,
        vector_store_kind: str = "auto",
        workers: int = 2,
        inline: bool = False,
        reembed_on_model_change: bool = False,
    ):
        """Build the chunker now; the vector store is made in attach() unless one is given.

        `vector_store` may be a store, or a function of the engine that makes one.
        `inline=True` processes each item inside submit() (tests, scripts).
        `reembed_on_model_change=True` lets attach() rebuild the vector table when the model's
        dimensions differ from it.
        """
        self.embedder = embedder
        self.chunker = Chunker(embedder.tokenizer, chunk_tokens, overlap_tokens)
        self.max_text_chars = max_text_chars
        self.max_extracted_chars = max_extracted_chars
        self.fetcher = fetcher or UrlFetcher()
        self._store_arg = vector_store
        self._store_kind = vector_store_kind
        self.store: VectorStore | None = vector_store if _is_store(vector_store) else None
        self.session_factory: Callable[[], Session] | None = None
        self.inline = inline
        self._workers = workers
        self.reembed_on_model_change = reembed_on_model_change
        self._executor: ThreadPoolExecutor | None = None

    # Lifecycle hooks (main.create_app).

    def attach(self, engine: Engine, session_factory: Callable[[], Session]) -> None:
        """Use the app's database: make the vector store if needed and set it up."""
        self.session_factory = session_factory
        if self.store is None:
            if callable(self._store_arg):
                self.store = self._store_arg(engine)
            else:
                self.store = make_vector_store(
                    engine, self._store_kind, self.embedder.dimensions, self.embedder.name
                )
        try:
            self.store.setup()
        except DimensionMismatch as exc:
            if not self.reembed_on_model_change:
                raise
            log.warning(
                "knowledge vectors have %d dimensions, %s gives %d: rebuilding the index and "
                "re-embedding every item",
                exc.existing,
                self.embedder.name,
                exc.wanted,
            )
            self.rebuild_index()
            return
        stale = getattr(self.store, "stale_item_ids", None)
        if callable(stale):
            ids = stale()
            if ids:
                log.info(
                    "%d knowledge items were embedded by another model; re-embedding them with %s",
                    len(ids),
                    self.embedder.name,
                )
                self.requeue(ids)

    def rebuild_index(self) -> int:
        """Recreate the vector table for this model and set every item back to pending."""
        assert self.store is not None and self.session_factory is not None
        self.store.rebuild()
        return self.requeue(None)

    def requeue(self, item_ids: list[str] | None) -> int:
        """Set these items (None: all) to pending so start() re-embeds them. Returns the count."""
        assert self.session_factory is not None
        stmt = update(KnowledgeItem).values(status="pending", chunk_count=None, error=None)
        if item_ids is not None:
            if not item_ids:
                return 0
            stmt = stmt.where(KnowledgeItem.id.in_(item_ids))
        with self.session_factory() as db:
            count = db.execute(stmt).rowcount
            db.commit()
        return int(count or 0)

    def start(self) -> None:
        """Queue items the app stopped before finishing (pending or processing)."""
        if self.session_factory is None:
            return
        with self.session_factory() as db:
            ids = list(
                db.scalars(
                    select(KnowledgeItem.id).where(
                        KnowledgeItem.status.in_(("pending", "processing"))
                    )
                )
            )
        if ids:
            log.info("resuming ingestion of %d knowledge items", len(ids))
        for item_id in ids:
            self.reingest(item_id)

    def close(self) -> None:
        """Stop the workers; queued items stay pending and resume on the next start."""
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        close = getattr(self.embedder, "close", None)
        if callable(close):
            close()

    # KnowledgePipeline.

    def submit(self, item: KnowledgeItem) -> None:
        """Queue a newly stored item."""
        self.reingest(item.id)

    def reingest(self, item_id: str) -> None:
        """Queue an item to be (re)processed; its old chunks are replaced."""
        if self.session_factory is None:
            raise kb.PipelineUnavailable("ingestion isn't attached to a database")
        if self.inline:
            self.process(item_id)
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._workers, thread_name_prefix="knowledge"
            )
        self._executor.submit(self._process_logged, item_id)

    def remove(self, item: KnowledgeItem) -> None:
        """Delete the item's chunks; PipelineUnavailable if the store can't be reached."""
        if self.store is None:
            raise kb.PipelineUnavailable("vector store isn't set up")
        try:
            self.store.delete(item.id)
        except VectorStoreError as exc:
            log.warning("could not delete chunks of knowledge item %s: %s", item.id, exc)
            raise kb.PipelineUnavailable("The knowledge index can't be reached.") from exc

    def search(self, business_id: str, question: str, limit: int) -> list[kb.RetrievedChunk]:
        """Embed the question and return this business's nearest chunks."""
        if self.store is None:
            raise kb.PipelineUnavailable("vector store isn't set up")
        try:
            vector = self.embedder.embed_query(question)
            return self.store.search(business_id, vector, limit)
        except (EmbeddingError, VectorStoreError) as exc:
            log.warning("knowledge search failed: %s", exc)
            raise kb.PipelineUnavailable("Knowledge search can't be reached right now.") from exc

    # Processing one item.

    def _process_logged(self, item_id: str) -> None:
        try:
            self.process(item_id)
        except Exception:  # noqa: BLE001 - a worker thread must never die silently
            log.exception("knowledge item %s: ingestion crashed", item_id)

    def _version(self, item_id: str) -> int | None:
        """The item's content_version now, or None if it has been deleted."""
        assert self.session_factory is not None
        with self.session_factory() as db:
            row = db.execute(
                select(KnowledgeItem.content_version).where(KnowledgeItem.id == item_id)
            ).first()
        return None if row is None else (row[0] or 0)

    def _record(self, item_id: str, **result) -> None:
        assert self.session_factory is not None
        with self.session_factory() as db:
            kb.record_result(db, item_id, **result)

    def process(self, item_id: str) -> int | None:
        """Ingest one item now. Returns the chunk count, or None if it failed or is gone."""
        assert self.session_factory is not None and self.store is not None
        with self.session_factory() as db:
            item = db.scalars(
                select(KnowledgeItem)
                .options(undefer(KnowledgeItem.text), undefer(KnowledgeItem.file_data))
                .where(KnowledgeItem.id == item_id)
            ).first()
            if item is None:
                return None
            version = item.content_version or 0
            kb.record_result(db, item_id, status="processing")
            source = {
                "kind": item.kind,
                "title": item.title,
                "text": item.text,
                "file_data": item.file_data,
                "filename": item.filename,
                "content_type": item.content_type,
                "url": item.url,
            }
        try:
            chunks = self.chunk_source(**source)
            vectors = self.embedder.embed_documents([c.embed_text(source["title"]) for c in chunks])
            current = self._version(item_id)
            if current is not None and current != version:
                log.info("knowledge item %s was edited while processing; dropping run", item_id)
                return None
            if not self.store.replace(item_id, chunks, vectors):
                log.info("knowledge item %s was deleted while processing", item_id)
                self.store.delete(item_id)
                return None
            current = self._version(item_id)
            if current is not None and current != version:
                # Edited between the check and the write: these chunks may be stale. The
                # edit's run may already have written its own, so process the item again.
                log.info("knowledge item %s was edited during the write; re-queueing", item_id)
                self.reingest(item_id)
                return None
        except (IngestionError, ExtractError, FetchError) as exc:
            self._record(item_id, status="failed", error=exc.message)
            return None
        except EmbeddingError as exc:
            log.warning("knowledge item %s: embedding failed: %s", item_id, exc)
            self._record(item_id, status="failed", error=EMBEDDING_ERROR)
            return None
        except VectorStoreError as exc:
            log.warning("knowledge item %s: vector store failed: %s", item_id, exc)
            self._record(item_id, status="failed", error=STORE_ERROR)
            return None
        except Exception:  # noqa: BLE001 - shown as a generic failure on the item
            log.exception("knowledge item %s: ingestion failed", item_id)
            self._record(item_id, status="failed", error=GENERIC_ERROR)
            return None
        self._record(item_id, status="ready", chunk_count=len(chunks))
        log.info("knowledge item %s ready: %d chunks", item_id, len(chunks))
        return len(chunks)

    def chunk_source(
        self,
        kind: str,
        title: str | None = None,
        text: str | None = None,
        file_data: bytes | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        url: str | None = None,
    ) -> list[Chunk]:
        """Extract and chunk one source, enforcing the limits; IngestionError if it breaks one."""
        sections = self._sections(kind, text, file_data, filename, content_type, url)
        total = sum(len(s.text) for s in sections)
        if total == 0:
            raise IngestionError(_nothing_found(kind, filename, content_type))
        if kind != "text" and total > self.max_extracted_chars:
            raise IngestionError(
                f"This has {total:,} characters of text. The limit is "
                f"{self.max_extracted_chars:,}; split it into smaller files."
            )
        chunks = self.chunker.chunk(sections)
        if not chunks:
            raise IngestionError(_nothing_found(kind, filename, content_type))
        return chunks

    def _sections(
        self,
        kind: str,
        text: str | None,
        file_data: bytes | None,
        filename: str | None,
        content_type: str | None,
        url: str | None,
    ) -> list[Section]:
        if kind == "text":
            text = kb.normalise_text(text or "")
            if not text.strip():
                raise IngestionError("There's no text to add.")
            n = kb.count_chars(text)
            if n > self.max_text_chars:
                # The admin already refuses this; checked again so nothing over it is indexed.
                raise IngestionError(
                    f"The text is {n:,} characters. The limit is {self.max_text_chars:,}; "
                    "split it into more than one item."
                )
            return extract_text(text)
        if kind == "file":
            if not file_data:
                raise IngestionError("The uploaded file is empty.")
            return extract_file(file_data, filename, content_type)
        if kind == "url":
            if not url:
                raise IngestionError("There's no web address to fetch.")
            return extract_fetched(self.fetcher.fetch(url))
        raise IngestionError(f"Unknown knowledge type {kind!r}.")


def _nothing_found(kind: str, filename: str | None, content_type: str | None) -> str:
    if kind == "text":
        return "There's no text to add."
    if (filename or "").lower().endswith(".pdf") or content_type == "application/pdf":
        return "No text found in this PDF. Scanned PDFs need text recognition (OCR) first."
    if kind == "url":
        return "No readable text found on this web page."
    return "No text found in this file."


def _is_store(value: object) -> bool:
    return value is not None and hasattr(value, "replace") and hasattr(value, "search")
