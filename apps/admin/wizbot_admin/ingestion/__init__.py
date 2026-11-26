"""Knowledge ingestion and retrieval (WIZ-5): turns knowledge items into searchable vectors.

Purpose:
    The backend of the Knowledge page. It implements wizbot_admin.knowledge.KnowledgePipeline:
    extract text from pasted text, PDF, DOCX, TXT and web pages, split it into overlapping
    token-sized chunks, embed them, store them in the vector database, and search them per
    business. The embedding model and the vector store sit behind small interfaces.

How it is used:
    main.create_app calls build_pipeline(settings, registry) when no pipeline is passed in. The
    embedder is the model registry's "knowledge" task (wizbot_admin.ai, WIZ-32: Ollama with
    nomic-embed-text by default). It returns an IngestionPipeline, or NotConnectedPipeline when
    that task's provider is "none".

Contents:
    build_pipeline(settings, registry=None): the pipeline for these settings.
    Modules: chunking (Chunker, sections), extract (per source type), fetch (UrlFetcher with
    SSRF guards), embeddings (Embedder, tokenizers, providers), vector_store (pgvector, SQL),
    pipeline (IngestionPipeline).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..knowledge import KnowledgePipeline, NotConnectedPipeline
from .fetch import UrlFetcher
from .pipeline import IngestionPipeline

if TYPE_CHECKING:
    from ..ai import ModelRegistry
    from ..config import Settings

log = logging.getLogger("wizbot_admin.ingestion")

__all__ = ["IngestionPipeline", "build_pipeline"]


def build_pipeline(settings: Settings, registry: ModelRegistry | None = None) -> KnowledgePipeline:
    """IngestionPipeline on the registry's "knowledge" embedder, or NotConnectedPipeline."""
    if registry is None:
        from ..ai import load_registry

        registry = load_registry(settings)
    embedder = registry.embedder("knowledge")
    if embedder is None:
        log.warning(
            "the knowledge embedding provider is 'none': items will stay pending and search is off"
        )
        return NotConnectedPipeline()
    if embedder.name.startswith("hashing") and settings.app_env != "development":
        log.warning("EMBEDDING_PROVIDER=hashing gives poor search results; use a real model")
    return IngestionPipeline(
        embedder,
        chunk_tokens=settings.knowledge_chunk_tokens,
        overlap_tokens=settings.knowledge_chunk_overlap_tokens,
        max_text_chars=settings.knowledge_max_text_chars,
        max_extracted_chars=settings.knowledge_max_extracted_chars,
        fetcher=UrlFetcher(
            max_bytes=settings.knowledge_url_max_bytes,
            timeout=settings.knowledge_url_timeout_seconds,
        ),
        vector_store_kind=settings.knowledge_vector_store,
        workers=settings.knowledge_workers,
        reembed_on_model_change=settings.knowledge_reembed_on_model_change,
    )
