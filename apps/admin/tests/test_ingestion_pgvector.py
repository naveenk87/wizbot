"""Tests for the pgvector store (WIZ-5) against a real Postgres with the vector extension.

Purpose:
    Checks what only Postgres can show: the extension, table and HNSW index are created and
    setup is safe to repeat; a dimension mismatch is refused with a clear message; ingestion,
    search, tenant scoping, deletion and re-ingesting work through pgvector; and deleting an
    item row in the database cascades to its vectors.

How it is used:
    Skipped unless KNOWLEDGE_TEST_DATABASE_URL points at a Postgres database with pgvector
    available, e.g. postgresql+psycopg://wizbot:wizbot@localhost:5432/wizbot_test (CI's admin
    job runs the pgvector/pgvector image). The tests empty the admin tables in that database.

Contents:
    Fixtures pg_url, pg_pipeline, pg_app. TestPgVector.
"""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.conftest import make_settings
from tests.ingestion_helpers import inline_pipeline
from tests.test_ingestion_pipeline import BREAD, TAX, search
from tests.test_knowledge import add_text, sign_up
from wizbot_admin.db import make_engine
from wizbot_admin.ingestion.vector_store import PgVectorStore, VectorStoreError
from wizbot_admin.main import create_app
from wizbot_admin.models import Base

PG_URL = os.environ.get("KNOWLEDGE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="KNOWLEDGE_TEST_DATABASE_URL not set")


@pytest.fixture
def pg_url():
    """The test database, emptied of admin tables and chunks."""
    engine = make_engine(PG_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS knowledge_chunks"))
    Base.metadata.drop_all(engine)
    engine.dispose()
    return PG_URL


@pytest.fixture
def pg_pipeline():
    """An inline pipeline that will use pgvector (auto-detected on Postgres)."""
    return inline_pipeline(chunk_tokens=100, overlap_tokens=15)


@pytest.fixture
def pg_app(pg_url, pg_pipeline):
    """An admin app on Postgres."""
    app = create_app(make_settings(database_url=pg_url), knowledge=pg_pipeline)
    yield app
    app.state.engine.dispose()


class TestPgVector:
    """The pgvector store on a real Postgres."""

    def test_setup_creates_extension_table_and_index(self, pg_app, pg_pipeline):
        assert isinstance(pg_pipeline.store, PgVectorStore)
        pg_pipeline.store.setup()  # safe to repeat
        with pg_app.state.engine.connect() as conn:
            indexes = set(
                conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'knowledge_chunks'")
                ).scalars()
            )
        assert {"ix_knowledge_chunks_business", "ix_knowledge_chunks_embedding"} <= indexes

    def test_dimension_mismatch_is_refused(self, pg_app):
        store = PgVectorStore(pg_app.state.engine, 12, "other-model")
        with pytest.raises(VectorStoreError, match="dimensions"):
            store.setup()

    def test_ingest_search_tenants_delete_reingest(self, pg_app, pg_pipeline):
        store = pg_pipeline.store
        with TestClient(pg_app) as a, TestClient(pg_app) as b:
            sign_up(a, "a@example.com", "Acme")
            b_id = sign_up(b, "b@example.com", "Bobs")
            item = add_text(a, BREAD + "\n\n" + TAX).json()
            other = add_text(a, TAX, title="Accounts").json()
            assert item["status"] == "ready" and item["chunk_count"] == 2
            assert store.count(item_id=item["id"]) == 2

            top = search(a, "what loaves do you bake")[0]
            assert top["item_id"] == item["id"] and top["heading"] == "Bread"
            assert 0 < top["score"] <= 1
            assert search(b, "what loaves do you bake") == []
            vector = pg_pipeline.embedder.embed_query("sourdough")
            assert store.search(b_id, vector, 5) == []

            pg_pipeline.reingest(item["id"])
            assert store.count(item_id=item["id"]) == 2

            assert a.delete(f"/api/knowledge/{item['id']}").status_code == 204
            assert store.count(item_id=item["id"]) == 0
            assert store.count(item_id=other["id"]) == 1

    def test_deleting_the_row_cascades_to_vectors(self, pg_app, pg_pipeline):
        with TestClient(pg_app) as a:
            sign_up(a)
            item = add_text(a, BREAD).json()
        assert pg_pipeline.store.count(item_id=item["id"]) == 1
        with pg_app.state.engine.begin() as conn:
            conn.execute(text("DELETE FROM knowledge_items WHERE id = :id"), {"id": item["id"]})
        assert pg_pipeline.store.count(item_id=item["id"]) == 0
