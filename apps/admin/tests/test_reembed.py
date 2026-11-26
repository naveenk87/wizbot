"""Tests for switching the knowledge embedding model (WIZ-32).

Purpose:
    Checks that a model switch leaves no mixed vectors: search ignores chunks from another
    model; on start-up items embedded by another model go back to pending and are re-embedded;
    on pgvector a dimension change (e.g. 1536 -> 768) stops start-up with the steps to follow,
    unless KNOWLEDGE_REEMBED_ON_MODEL_CHANGE is on, and `python -m wizbot_admin.reembed`
    rebuilds the table with the new dimension and HNSW index and re-embeds every item.

How it is used:
    Run with `pytest` from apps/admin. The pgvector tests need KNOWLEDGE_TEST_DATABASE_URL
    (see tests/test_ingestion_pgvector.py) and empty the admin tables in that database.

Contents:
    TestSqlStore (always runs), TestPgVectorSwitch (needs Postgres with pgvector).
"""

import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.conftest import make_settings
from tests.ingestion_helpers import RecordingEmbedder, inline_pipeline
from tests.test_ingestion_pipeline import BREAD, TAX, search
from tests.test_knowledge import add_text, sign_up
from wizbot_admin import reembed
from wizbot_admin.db import make_engine
from wizbot_admin.ingestion import IngestionPipeline
from wizbot_admin.ingestion.vector_store import DimensionMismatch, PgVectorStore
from wizbot_admin.main import create_app
from wizbot_admin.models import Base

PG_URL = os.environ.get("KNOWLEDGE_TEST_DATABASE_URL", "")


class RenamedEmbedder(RecordingEmbedder):
    """A recording hashing embedder that reports another model name."""

    def __init__(self, name: str, dimensions: int = 256):
        """Same vectors as RecordingEmbedder(dimensions), different name."""
        super().__init__(dimensions)
        self.name = name


def statuses(client) -> dict[str, str]:
    """Item id -> status for the signed-in business."""
    return {i["id"]: i["status"] for i in client.get("/api/knowledge").json()["items"]}


def sign_in(client):
    """Log the test owner in again."""
    resp = client.post(
        "/api/auth/login",
        json={"email": "owner@example.com", "password": "correct horse battery"},
    )
    assert resp.status_code in (200, 204), resp.text


def models_in(engine) -> set[str]:
    """Distinct embedding_model values in knowledge_chunks."""
    with engine.connect() as conn:
        return set(
            conn.execute(text("SELECT DISTINCT embedding_model FROM knowledge_chunks")).scalars()
        )


class TestSqlStore:
    """Same dimensions, different model, on the SQL store."""

    def test_stale_items_are_reembedded_on_start(self, tmp_path):
        url = f"sqlite:///{tmp_path / 'admin.db'}"
        first = create_app(make_settings(database_url=url), knowledge=inline_pipeline())
        with TestClient(first) as client:
            sign_up(client)
            bread = add_text(client, BREAD).json()
            tax = add_text(client, TAX, title="Accounts").json()
        assert models_in(first.state.engine) == {"hashing-256"}

        new = RenamedEmbedder("new-model")
        pipeline = IngestionPipeline(new, workers=1)
        pipeline.inline = True  # re-embed inside start() so the test needn't wait
        app = create_app(make_settings(database_url=url), knowledge=pipeline)
        # attach() set both back to pending; old vectors are invisible to search meanwhile.
        with app.state.engine.connect() as conn:
            business_id = conn.execute(text("SELECT id FROM businesses")).scalar()
        assert pipeline.store.search(business_id, new.embed_query("bread"), 5) == []
        with TestClient(app) as client:
            sign_in(client)
            assert statuses(client) == {bread["id"]: "ready", tax["id"]: "ready"}
            assert search(client, "what loaves do you bake")[0]["item_id"] == bread["id"]
        assert models_in(app.state.engine) == {"new-model"}

    def test_reembed_command_queues_stale_items(self, tmp_path, monkeypatch, capsys):
        url = f"sqlite:///{tmp_path / 'admin.db'}"
        first = create_app(make_settings(database_url=url), knowledge=inline_pipeline())
        with TestClient(first) as client:
            sign_up(client)
            add_text(client, BREAD)
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv(
            "MODEL_EMBEDDING_KNOWLEDGE", '{"provider": "hashing", "dimensions": 256}'
        )
        assert reembed.main([]) == 0  # hashing-256 is the same model: nothing stale
        assert "0 knowledge items" in capsys.readouterr().out
        assert reembed.main(["--all", "--now"]) == 0
        assert "1 of 1 items ready" in capsys.readouterr().out

    def test_reembed_command_with_no_model(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'admin.db'}")
        monkeypatch.setenv("MODEL_EMBEDDING_KNOWLEDGE", "none")
        assert reembed.main([]) == 1


@pytest.mark.skipif(not PG_URL, reason="KNOWLEDGE_TEST_DATABASE_URL not set")
class TestPgVectorSwitch:
    """A dimension change on pgvector (the 1536 -> 768 switch, at test sizes)."""

    @pytest.fixture
    def pg(self):
        """The test database with two ready items embedded at 256 dimensions."""
        engine = make_engine(PG_URL)
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS knowledge_chunks"))
        Base.metadata.drop_all(engine)
        engine.dispose()
        app = create_app(make_settings(database_url=PG_URL), knowledge=inline_pipeline())
        with TestClient(app) as client:
            sign_up(client)
            add_text(client, BREAD)
            add_text(client, TAX, title="Accounts")
        yield app.state.engine
        app.state.engine.dispose()

    def dims(self, engine) -> int:
        """knowledge_chunks.embedding's dimensions."""
        with engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT atttypmod FROM pg_attribute WHERE "
                    "attrelid = 'knowledge_chunks'::regclass AND attname = 'embedding'"
                )
            ).scalar()

    def test_start_up_stops_with_the_steps(self, pg):
        pipeline = IngestionPipeline(RenamedEmbedder("nomic-embed-text:latest", 768), inline=True)
        with pytest.raises(DimensionMismatch, match="python -m wizbot_admin.reembed"):
            create_app(make_settings(database_url=PG_URL), knowledge=pipeline)
        assert self.dims(pg) == 256  # nothing dropped

    def test_reembed_command_rebuilds_and_reembeds(self, pg, monkeypatch, capsys):
        monkeypatch.setenv("DATABASE_URL", PG_URL)
        monkeypatch.setenv(
            "MODEL_EMBEDDING_KNOWLEDGE", json.dumps({"provider": "hashing", "dimensions": 768})
        )
        assert reembed.main(["--now"]) == 0
        assert "2 of 2 items ready" in capsys.readouterr().out
        assert self.dims(pg) == 768
        assert models_in(pg) == {"hashing-768"}
        with pg.connect() as conn:
            indexes = set(
                conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'knowledge_chunks'")
                ).scalars()
            )
            ready = conn.execute(
                text("SELECT count(*) FROM knowledge_items WHERE status = 'ready'")
            ).scalar()
        assert "ix_knowledge_chunks_embedding" in indexes and ready == 2

    def test_auto_reembed_on_start(self, pg):
        embedder = RenamedEmbedder("nomic-embed-text:latest", 768)
        pipeline = IngestionPipeline(embedder, inline=True, reembed_on_model_change=True)
        app = create_app(make_settings(database_url=PG_URL), knowledge=pipeline)
        with TestClient(app) as client:
            sign_in(client)
            assert set(statuses(client).values()) == {"ready"}
            assert search(client, "what loaves do you bake")
        assert self.dims(pg) == 768
        assert models_in(pg) == {"nomic-embed-text:latest"}
        assert isinstance(pipeline.store, PgVectorStore)
