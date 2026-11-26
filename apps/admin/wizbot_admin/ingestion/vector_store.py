"""Vector stores for knowledge chunks: pgvector on Postgres, and a plain-SQL store (WIZ-5).

Purpose:
    Keeps the vector database behind a small interface so it can be swapped. Every chunk row
    carries business_id, item_id, chunk_index, text, heading, page, token_count, the embedding
    model's name and the vector. Writing an item's chunks replaces any it had (re-ingesting
    never duplicates), deleting an item removes all of its chunks, and search only ever reads
    one business's rows made by the current embedding model, so vectors from two models are
    never compared (WIZ-32). stale_item_ids() finds items embedded by another model.
    - PgVectorStore (the default on Postgres): table knowledge_chunks with a vector(N) column,
      an HNSW cosine index and a business_id index, created on start-up with
      CREATE EXTENSION IF NOT EXISTS vector. Chunks reference knowledge_items with ON DELETE
      CASCADE, so deleting an item in the database also removes its vectors.
    - SqlVectorStore (SQLite, development and tests): vectors stored as JSON, cosine similarity
      computed in Python over the business's chunks. Fine for a few thousand chunks.

How it is used:
    ingestion.build_pipeline calls make_vector_store(engine, settings, dimensions) and setup().
    When the model's dimensions differ from the table's, setup() raises DimensionMismatch;
    the pipeline (or `python -m wizbot_admin.reembed`) then calls rebuild(). The pipeline
    calls replace(), delete(), search() and stale_item_ids(); tests also call count().

Contents:
    VectorStoreError: the store couldn't be reached or set up.
    DimensionMismatch: the table holds vectors of another length than the model gives.
    VectorStore: the interface.
    PgVectorStore, SqlVectorStore: the implementations.
    make_vector_store(engine, kind, dimensions, model): pick one for the database.
"""

from __future__ import annotations

import json
import math
from typing import Protocol

from sqlalchemy import (
    Column,
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    delete,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.exc import SQLAlchemyError

from ..knowledge import RetrievedChunk
from .chunking import Chunk


class VectorStoreError(RuntimeError):
    """The vector store couldn't be reached, set up or written."""


class DimensionMismatch(VectorStoreError):
    """knowledge_chunks.embedding has `existing` dimensions; the model gives `wanted`."""

    def __init__(self, existing: int, wanted: int):
        """Say how to switch models."""
        super().__init__(
            f"knowledge_chunks.embedding has {existing} dimensions but the embedding model "
            f"gives {wanted}. Run `python -m wizbot_admin.reembed` to rebuild the table and "
            "re-embed knowledge with the new model (or set KNOWLEDGE_REEMBED_ON_MODEL_CHANGE=true)."
        )
        self.existing = existing
        self.wanted = wanted


class VectorStore(Protocol):
    """Where chunk vectors live. Every read is scoped to one business."""

    def setup(self) -> None:
        """Create what the store needs (tables, indexes, extensions). Safe to repeat."""

    def replace(self, item_id: str, chunks: list[Chunk], vectors: list[list[float]]) -> bool:
        """Swap the item's chunks for these. False if the item no longer exists."""

    def delete(self, item_id: str) -> None:
        """Remove every chunk of the item."""

    def search(self, business_id: str, vector: list[float], limit: int) -> list[RetrievedChunk]:
        """The `limit` chunks closest to `vector`, only this business's and this model's."""

    def stale_item_ids(self) -> list[str]:
        """Items with chunks embedded by a model other than this store's."""

    def count(self, item_id: str | None = None, business_id: str | None = None) -> int:
        """How many chunks are stored (for one item or business, or in total)."""


def _literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{v:.7g}" for v in vector) + "]"


def _wrap(fn):
    """Turn database errors into VectorStoreError."""

    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except SQLAlchemyError as exc:
            raise VectorStoreError(str(exc).split("\n", 1)[0]) from exc

    wrapper.__doc__ = fn.__doc__
    wrapper.__name__ = fn.__name__
    return wrapper


class PgVectorStore:
    """pgvector: knowledge_chunks with an HNSW cosine index, in the admin's Postgres."""

    def __init__(self, engine: Engine, dimensions: int, model: str):
        """`dimensions` must match the embedding model; `model` is recorded on each row."""
        self.engine = engine
        self.dimensions = dimensions
        self.model = model
        self.iterative_scan = False

    @_wrap
    def setup(self) -> None:
        """Enable pgvector and create the table and indexes (idempotent)."""
        n = int(self.dimensions)
        with self.engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(
                text(
                    f"""
                    CREATE TABLE IF NOT EXISTS knowledge_chunks (
                        id BIGSERIAL PRIMARY KEY,
                        business_id VARCHAR(36) NOT NULL
                            REFERENCES businesses(id) ON DELETE CASCADE,
                        item_id VARCHAR(36) NOT NULL
                            REFERENCES knowledge_items(id) ON DELETE CASCADE,
                        chunk_index INTEGER NOT NULL,
                        text TEXT NOT NULL,
                        heading TEXT,
                        page INTEGER,
                        token_count INTEGER NOT NULL,
                        embedding_model VARCHAR(200) NOT NULL,
                        embedding vector({n}) NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        CONSTRAINT uq_knowledge_chunks_item_index UNIQUE (item_id, chunk_index)
                    )
                    """
                )
            )
            existing = conn.execute(
                text(
                    "SELECT atttypmod FROM pg_attribute "
                    "WHERE attrelid = 'knowledge_chunks'::regclass AND attname = 'embedding'"
                )
            ).scalar()
            if existing is not None and existing != n:
                raise DimensionMismatch(existing, n)
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_knowledge_chunks_business "
                    "ON knowledge_chunks (business_id)"
                )
            )
            if n <= 2000:  # HNSW indexes up to 2,000 dimensions
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_knowledge_chunks_embedding ON "
                        "knowledge_chunks USING hnsw (embedding vector_cosine_ops)"
                    )
                )
            version = conn.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            ).scalar()
        major_minor = tuple(int(p) for p in str(version or "0.0").split(".")[:2])
        # pgvector 0.8+ keeps scanning the index until enough rows pass the business filter.
        self.iterative_scan = major_minor >= (0, 8)

    @_wrap
    def rebuild(self) -> None:
        """Drop knowledge_chunks and create it for this model's dimensions (loses every vector)."""
        with self.engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS knowledge_chunks"))
        self.setup()

    @_wrap
    def stale_item_ids(self) -> list[str]:
        """Items with chunks from another embedding model."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT DISTINCT item_id FROM knowledge_chunks WHERE embedding_model <> :m"
                ),
                {"m": self.model},
            )
            return sorted(r.item_id for r in rows)

    @_wrap
    def replace(self, item_id: str, chunks: list[Chunk], vectors: list[list[float]]) -> bool:
        """Delete and insert in one transaction, holding the item's row lock."""
        with self.engine.begin() as conn:
            business_id = conn.execute(
                text("SELECT business_id FROM knowledge_items WHERE id = :id FOR UPDATE"),
                {"id": item_id},
            ).scalar()
            if business_id is None:
                return False
            conn.execute(text("DELETE FROM knowledge_chunks WHERE item_id = :id"), {"id": item_id})
            if chunks:
                conn.execute(
                    text(
                        "INSERT INTO knowledge_chunks (business_id, item_id, chunk_index, text, "
                        "heading, page, token_count, embedding_model, embedding) VALUES (:b, :i, "
                        ":n, :t, :h, :p, :c, :m, CAST(:e AS vector))"
                    ),
                    [
                        {
                            "b": business_id,
                            "i": item_id,
                            "n": c.index,
                            "t": c.text,
                            "h": c.heading,
                            "p": c.page,
                            "c": c.token_count,
                            "m": self.model,
                            "e": _literal(v),
                        }
                        for c, v in zip(chunks, vectors, strict=True)
                    ],
                )
        return True

    @_wrap
    def delete(self, item_id: str) -> None:
        """Remove every chunk of the item."""
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM knowledge_chunks WHERE item_id = :id"), {"id": item_id})

    @_wrap
    def search(self, business_id: str, vector: list[float], limit: int) -> list[RetrievedChunk]:
        """Nearest chunks by cosine distance, filtered to the business."""
        with self.engine.begin() as conn:
            conn.execute(text("SET LOCAL hnsw.ef_search = 100"))
            if self.iterative_scan:
                conn.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
            rows = conn.execute(
                text(
                    "SELECT id, item_id, text, heading, page, "
                    "1 - (embedding <=> CAST(:q AS vector)) AS score FROM knowledge_chunks "
                    "WHERE business_id = :b AND embedding_model = :m "
                    "ORDER BY embedding <=> CAST(:q AS vector) LIMIT :k"
                ),
                {"q": _literal(vector), "b": business_id, "m": self.model, "k": limit},
            )
            return [
                RetrievedChunk(
                    r.item_id, r.text, float(r.score), heading=r.heading, page=r.page, chunk_id=r.id
                )
                for r in rows
            ]

    @_wrap
    def count(self, item_id: str | None = None, business_id: str | None = None) -> int:
        """Chunk rows, optionally for one item or business."""
        where, params = [], {}
        if item_id is not None:
            where.append("item_id = :i")
            params["i"] = item_id
        if business_id is not None:
            where.append("business_id = :b")
            params["b"] = business_id
        sql = "SELECT count(*) FROM knowledge_chunks" + (
            " WHERE " + " AND ".join(where) if where else ""
        )
        with self.engine.connect() as conn:
            return int(conn.execute(text(sql), params).scalar() or 0)


_metadata = MetaData()
_chunks = Table(
    "knowledge_chunks",
    _metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("business_id", String(36), nullable=False, index=True),
    Column("item_id", String(36), nullable=False, index=True),
    Column("chunk_index", Integer, nullable=False),
    Column("text", Text, nullable=False),
    Column("heading", Text),
    Column("page", Integer),
    Column("token_count", Integer, nullable=False),
    Column("embedding_model", String(200), nullable=False),
    Column("embedding", Text, nullable=False),  # JSON list of floats
    UniqueConstraint("item_id", "chunk_index"),
)


class SqlVectorStore:
    """Vectors as JSON in any SQL database, searched by brute force (development and tests)."""

    def __init__(self, engine: Engine, dimensions: int, model: str):
        """Same arguments as PgVectorStore."""
        self.engine = engine
        self.dimensions = dimensions
        self.model = model

    @_wrap
    def setup(self) -> None:
        """Create the table if it is missing."""
        _metadata.create_all(self.engine)

    @_wrap
    def replace(self, item_id: str, chunks: list[Chunk], vectors: list[list[float]]) -> bool:
        """Delete and insert in one transaction; the business comes from the item's row."""
        with self.engine.begin() as conn:
            business_id = conn.execute(
                text("SELECT business_id FROM knowledge_items WHERE id = :id"), {"id": item_id}
            ).scalar()
            if business_id is None:
                return False
            conn.execute(delete(_chunks).where(_chunks.c.item_id == item_id))
            if chunks:
                conn.execute(
                    insert(_chunks),
                    [
                        {
                            "business_id": business_id,
                            "item_id": item_id,
                            "chunk_index": c.index,
                            "text": c.text,
                            "heading": c.heading,
                            "page": c.page,
                            "token_count": c.token_count,
                            "embedding_model": self.model,
                            "embedding": json.dumps(v),
                        }
                        for c, v in zip(chunks, vectors, strict=True)
                    ],
                )
        return True

    @_wrap
    def delete(self, item_id: str) -> None:
        """Remove every chunk of the item."""
        with self.engine.begin() as conn:
            conn.execute(delete(_chunks).where(_chunks.c.item_id == item_id))

    @_wrap
    def search(self, business_id: str, vector: list[float], limit: int) -> list[RetrievedChunk]:
        """Cosine similarity against every chunk of this business."""
        qnorm = math.sqrt(sum(v * v for v in vector)) or 1.0
        stmt = select(
            _chunks.c.id,
            _chunks.c.item_id,
            _chunks.c.text,
            _chunks.c.heading,
            _chunks.c.page,
            _chunks.c.embedding,
        ).where(_chunks.c.business_id == business_id, _chunks.c.embedding_model == self.model)
        scored = []
        with self.engine.connect() as conn:
            for row in conn.execute(stmt):
                other = json.loads(row.embedding)
                onorm = math.sqrt(sum(v * v for v in other)) or 1.0
                score = sum(a * b for a, b in zip(vector, other, strict=False)) / (qnorm * onorm)
                scored.append((score, row))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [
            RetrievedChunk(r.item_id, r.text, score, heading=r.heading, page=r.page, chunk_id=r.id)
            for score, r in scored[:limit]
        ]

    @_wrap
    def rebuild(self) -> None:
        """Drop and recreate the table (JSON vectors have no fixed length, so rarely needed)."""
        _chunks.drop(self.engine, checkfirst=True)
        self.setup()

    @_wrap
    def stale_item_ids(self) -> list[str]:
        """Items with chunks from another embedding model."""
        stmt = select(_chunks.c.item_id).where(_chunks.c.embedding_model != self.model).distinct()
        with self.engine.connect() as conn:
            return sorted(conn.execute(stmt).scalars())

    @_wrap
    def count(self, item_id: str | None = None, business_id: str | None = None) -> int:
        """Chunk rows, optionally for one item or business."""
        stmt = select(func.count()).select_from(_chunks)
        if item_id is not None:
            stmt = stmt.where(_chunks.c.item_id == item_id)
        if business_id is not None:
            stmt = stmt.where(_chunks.c.business_id == business_id)
        with self.engine.connect() as conn:
            return int(conn.execute(stmt).scalar() or 0)


def make_vector_store(engine: Engine, kind: str, dimensions: int, model: str) -> VectorStore:
    """KNOWLEDGE_VECTOR_STORE: "pgvector", "sql", or "auto" (pgvector on Postgres, else sql)."""
    kind = (kind or "auto").strip().lower()
    if kind == "auto":
        kind = "pgvector" if engine.dialect.name == "postgresql" else "sql"
    if kind == "pgvector":
        return PgVectorStore(engine, dimensions, model)
    if kind == "sql":
        return SqlVectorStore(engine, dimensions, model)
    raise RuntimeError(f"unknown KNOWLEDGE_VECTOR_STORE {kind!r}")
