"""Switch the knowledge embedding model: rebuild the vector index and re-embed (WIZ-32).

Purpose:
    The supported way to change the "knowledge" embedding model on a database that already has
    chunks, for example from text-embedding-3-small (1536 dimensions) to nomic-embed-text
    (768). It reads the same settings and model config as the app, then:
    - if the pgvector column's dimensions differ from the new model's, drops knowledge_chunks
      and recreates it (with its HNSW index) for the new dimensions, and sets every knowledge
      item back to "pending";
    - otherwise sets back to "pending" only the items whose chunks came from another model
      (each chunk records embedding_model), or every item with --all;
    - with --now, re-embeds the pending items right away, one by one, and reports how many
      reached "ready". Without it, the admin re-embeds them in the background on its next start.
    Nothing is left with mixed dimensions or models: search only reads the current model's rows.

How it is used:
    Stop the admin (or scale it to 0), set the new model (MODELS_CONFIG or
    MODEL_EMBEDDING_KNOWLEDGE), then run from apps/admin:
        python -m wizbot_admin.reembed [--all] [--now]
    and start the admin again. On AWS run it as a one-off admin task (see apps/admin/README.md).

Contents:
    main(argv): the command; returns the process exit code.
"""

from __future__ import annotations

import argparse
import logging
import sys

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from .ai import load_registry
from .config import Settings
from .db import make_engine
from .ingestion import IngestionPipeline, build_pipeline
from .models import Base, KnowledgeItem


def main(argv: list[str] | None = None) -> int:
    """Rebuild or re-queue the knowledge index for the configured model; 0 on success."""
    parser = argparse.ArgumentParser(prog="python -m wizbot_admin.reembed", description=__doc__)
    parser.add_argument("--all", action="store_true", help="re-embed every item, not only stale")
    parser.add_argument("--now", action="store_true", help="re-embed here instead of on start")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    settings = Settings.from_env()
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    pipeline = build_pipeline(settings, load_registry(settings))
    if not isinstance(pipeline, IngestionPipeline):
        print("The knowledge embedding provider is 'none'; nothing to re-embed.")
        return 1
    pipeline.reembed_on_model_change = True
    pipeline.inline = True
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    pipeline.attach(engine, session_factory)  # rebuilds on a dimension change, re-queues stale
    if args.all:
        pipeline.requeue(None)
    with session_factory() as db:
        pending = list(
            db.scalars(
                select(KnowledgeItem.id).where(KnowledgeItem.status.in_(("pending", "processing")))
            )
        )
    embedder = pipeline.embedder
    print(
        f"{len(pending)} knowledge items to embed with {embedder.name} ({embedder.dimensions} dims)"
    )
    if not args.now:
        print("They are re-embedded in the background when the admin starts.")
        pipeline.close()
        return 0
    ready = sum(1 for item_id in pending if pipeline.process(item_id) is not None)
    pipeline.close()
    print(
        f"{ready} of {len(pending)} items ready; failed ones show their error on the Knowledge page"
    )
    return 0 if ready == len(pending) else 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
