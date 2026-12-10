"""A fake knowledge pipeline for the Knowledge page tests (WIZ-6), standing in for WIZ-5.

Purpose:
    Records what the admin hands to ingestion and lets a test play the pipeline's part: mark
    items processing, ready (with a chunk count) or failed, answer test questions with chosen
    chunks, and fail removal from the vector database.

How it is used:
    create_app(settings, knowledge=FakeKnowledgePipeline()); then call finish(app, item_id, ...)
    to report a result the way WIZ-5 will, through wizbot_admin.knowledge.record_result.

Contents:
    FakeKnowledgePipeline: submitted, reingested (WIZ-61), removed, searches, chunks,
    fail_remove, fail_submit (also fails reingest), search_unavailable, and finish(app, item_id, status, chunk_count, error).
"""

from __future__ import annotations

from wizbot_admin import knowledge as kb


class FakeKnowledgePipeline:
    """In-memory pipeline: remembers submitted and removed items and returns canned chunks."""

    def __init__(self):
        """Start with nothing submitted and no chunks to return."""
        self.submitted: list[dict] = []
        self.reingested: list[str] = []
        self.removed: list[str] = []
        self.searches: list[tuple[str, str, int]] = []
        self.chunks: list[kb.RetrievedChunk] = []
        self.fail_remove = False
        self.fail_submit = False
        self.search_unavailable = False

    def submit(self, item):
        """Remember the item and what content it carried."""
        if self.fail_submit:
            raise RuntimeError("queue down")
        self.submitted.append(
            {
                "id": item.id,
                "business_id": item.business_id,
                "kind": item.kind,
                "text": item.text,
                "url": item.url,
                "filename": item.filename,
                "file_data": item.file_data,
            }
        )

    def reingest(self, item_id):
        """Remember that an edited item was queued again."""
        if self.fail_submit:
            raise RuntimeError("queue down")
        self.reingested.append(item_id)

    def remove(self, item):
        """Remember the removal, or fail like an unreachable vector database."""
        if self.fail_remove:
            raise kb.PipelineUnavailable("vector db down")
        self.removed.append(item.id)

    def search(self, business_id, question, limit):
        """The canned chunks, as if retrieval found them."""
        if self.search_unavailable:
            raise kb.PipelineUnavailable("retrieval down")
        self.searches.append((business_id, question, limit))
        return list(self.chunks)[:limit]

    @staticmethod
    def finish(app, item_id, status="ready", chunk_count=None, error=None):
        """Report a result for an item, as the ingestion worker (WIZ-5) will."""
        db = app.state.session_factory()
        try:
            return kb.record_result(
                db, item_id, status=status, chunk_count=chunk_count, error=error
            )
        finally:
            db.close()
