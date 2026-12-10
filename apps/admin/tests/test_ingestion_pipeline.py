"""Tests for the knowledge ingestion pipeline through the admin app (WIZ-5).

Purpose:
    Runs the real pipeline (extraction, chunking, the SQL vector store) with the offline
    hashing embedder standing in for the embedding model, and checks the WIZ-5 acceptance
    criteria end to end: status moves pending -> processing -> ready (or failed with a
    message); text, PDF, DOCX, TXT and URL sources are chunked and embedded with their heading
    or page; 200,000 characters of pasted text are accepted and chunked, more are rejected and
    nothing is stored; search finds the related item and never another business's chunks;
    deleting removes the vectors; re-ingesting replaces them; and items left pending are
    resumed on start-up by the background workers.

How it is used:
    Run with `pytest` from apps/admin. tests/test_ingestion_pgvector.py runs the store tests
    against Postgres with pgvector when KNOWLEDGE_TEST_DATABASE_URL is set.

Contents:
    Fixtures embedder, ingestion, ing_app, ing_client. Test classes per criterion.
"""

import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_settings
from tests.ingestion_helpers import (
    RecordingEmbedder,
    fake_resolver,
    inline_pipeline,
    make_docx,
    make_pdf,
    pages_transport,
)
from tests.test_knowledge import add_text, sign_up
from wizbot_admin import knowledge as kb
from wizbot_admin.ingestion import IngestionPipeline, build_pipeline
from wizbot_admin.ingestion.fetch import UrlFetcher
from wizbot_admin.ingestion.pipeline import EMBEDDING_ERROR, IngestionError
from wizbot_admin.main import create_app

PUBLIC = "93.184.215.14"
BREAD = (
    "# Bread\n\nWe bake sourdough, rye and white loaves every morning from 6am. "
    "Sourdough uses a starter we have fed for ten years."
)
TAX = "# Accounts\n\nOur accountant files VAT returns every quarter and handles payroll."


@pytest.fixture
def embedder():
    """The hashing embedder, recording calls."""
    return RecordingEmbedder()


@pytest.fixture
def ingestion(embedder):
    """An inline pipeline with small chunks, and a fake web with one public site."""
    pages = {
        f"https://{PUBLIC}/menu": (
            200,
            {"content-type": "text/html"},
            b"<h1>Menu</h1><p>Croissants and sourdough loaves.</p><script>x()</script>",
        ),
        f"https://{PUBLIC}/menu.pdf": (
            200,
            {"content-type": "application/pdf"},
            make_pdf(["PDF menu"]),
        ),
    }
    fetcher = UrlFetcher(
        resolver=fake_resolver({"acme.example": [PUBLIC], "intranet.example": ["10.0.0.7"]}),
        transport=pages_transport(pages),
    )
    return inline_pipeline(embedder, chunk_tokens=100, overlap_tokens=15, fetcher=fetcher)


@pytest.fixture
def ing_app(ingestion):
    """An admin app on the inline pipeline."""
    return create_app(make_settings(), knowledge=ingestion)


@pytest.fixture
def ing_client(ing_app):
    """A signed-in client for ing_app."""
    with TestClient(ing_app, follow_redirects=False) as c:
        sign_up(c)
        yield c


def search(client, question):
    """Results of a test question."""
    resp = client.post("/api/knowledge/search", json={"question": question})
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


def upload(client, filename, data, content_type):
    """Add a file item."""
    return client.post(
        "/api/knowledge",
        data={"type": "file", "title": filename},
        files={"file": (filename, data, content_type)},
    )


class TestStatus:
    """Status moves pending, processing, then ready or failed."""

    def test_pending_then_processing_then_ready(self, ing_client, ing_app, embedder, monkeypatch):
        seen = []
        real = kb.record_result

        def spy(db, item_id, **kwargs):
            seen.append(kwargs["status"])
            return real(db, item_id, **kwargs)

        monkeypatch.setattr(kb, "record_result", spy)
        resp = add_text(ing_client, BREAD)
        assert resp.status_code == 201
        item = resp.json()
        assert seen == ["processing", "ready"]  # it was stored as pending first
        assert item["status"] == "ready" and item["chunk_count"] >= 1 and item["error"] is None

        # While the embedding model works, the item reads as processing.
        during = []

        def read_status():
            with ing_app.state.session_factory() as db:
                during.append(db.get(kb.KnowledgeItem, item["id"]).status)

        embedder.on_embed = read_status
        ing_app.state.knowledge.reingest(item["id"])
        assert during == ["processing"]

    def test_failure_is_shown_with_a_message(self, ing_client, embedder):
        embedder.fail = True
        item = add_text(ing_client, BREAD).json()
        assert item["status"] == "failed"
        assert item["error"] == EMBEDDING_ERROR
        assert item["chunk_count"] is None


class TestSources:
    """Each source type is extracted, chunked and embedded with its heading or page."""

    def test_text_with_headings(self, ing_client, ing_app):
        item = add_text(ing_client, BREAD + "\n\n" + TAX, title="About us").json()
        assert item["status"] == "ready" and item["chunk_count"] == 2
        store = ing_app.state.knowledge.store
        assert store.count(item_id=item["id"]) == 2
        results = search(ing_client, "When do you bake sourdough?")
        assert results[0]["item_id"] == item["id"]
        assert results[0]["heading"] == "Bread"

    def test_pdf_by_page(self, ing_client):
        pdf = make_pdf(["Opening hours are 7am to 4pm.", "Sourdough costs four pounds fifty."])
        item = upload(ing_client, "menu.pdf", pdf, "application/pdf").json()
        assert item["status"] == "ready" and item["chunk_count"] == 2
        top = search(ing_client, "How much is sourdough?")[0]
        assert top["page"] == 2 and "four pounds" in top["text"]

    def test_docx_by_heading(self, ing_client):
        item = upload(
            ing_client,
            "handbook.docx",
            make_docx(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ).json()
        assert item["status"] == "ready" and item["chunk_count"] == 3
        top = search(ing_client, "croissant price")[0]
        assert top["heading"] == "Opening hours > Prices" and "Croissant | 2.20" in top["text"]

    def test_txt(self, ing_client):
        item = upload(
            ing_client, "faq.txt", b"Do you deliver?\n\nYes, within 5 miles.", "text/plain"
        ).json()
        assert item["status"] == "ready" and item["chunk_count"] == 1
        assert search(ing_client, "deliver")[0]["text"] == "Do you deliver?\n\nYes, within 5 miles."

    def test_url(self, ing_client):
        item = ing_client.post(
            "/api/knowledge", json={"type": "url", "url": "https://acme.example/menu"}
        ).json()
        assert item["status"] == "ready" and item["chunk_count"] == 1
        top = search(ing_client, "croissants")[0]
        assert top["heading"] == "Menu" and "x()" not in top["text"]

    def test_url_to_pdf(self, ing_client):
        item = ing_client.post(
            "/api/knowledge", json={"type": "url", "url": "https://acme.example/menu.pdf"}
        ).json()
        assert item["status"] == "ready"

    def test_internal_url_fails_without_fetching(self, ing_client, ingestion):
        item = ing_client.post(
            "/api/knowledge", json={"type": "url", "url": "http://intranet.example/admin"}
        ).json()
        assert item["status"] == "failed"
        assert "private or internal" in item["error"]
        assert ingestion.fetcher._transport.seen == []

    def test_scanned_pdf_without_text_fails_clearly(self, ing_client):
        item = upload(ing_client, "scan.pdf", make_pdf([""]), "application/pdf").json()
        assert item["status"] == "failed" and "OCR" in item["error"]


class TestLongText:
    """Pasted text up to the limit is chunked; over it nothing is stored."""

    def test_max_length_text_is_chunked(self, ing_app):
        pipeline = inline_pipeline()  # default 500-token chunks, 75 overlap
        app = create_app(make_settings(), knowledge=pipeline)
        sentence = "Our returns policy lets you bring back any loaf within a week. "
        text = (sentence * (200_000 // len(sentence) + 1))[:200_000]
        with TestClient(app) as client:
            sign_up(client)
            item = add_text(client, text).json()
            assert item["status"] == "ready"
            chunks = pipeline.chunker.chunk(pipeline.chunk_source("text", text=text))
            assert item["chunk_count"] == len(chunks) > 50
            assert all(c.token_count <= 505 for c in chunks)
            assert sum(c.token_count for c in chunks[:-1]) / (len(chunks) - 1) > 400
            assert pipeline.store.count(item_id=item["id"]) == len(chunks)

    def test_over_limit_is_rejected_and_nothing_stored(self, ing_client, ing_app, ingestion):
        resp = add_text(ing_client, "a" * 200_001)
        assert resp.status_code == 413 and "200,000" in resp.json()["detail"]
        assert ing_client.get("/api/knowledge").json()["items"] == []
        assert ingestion.store.count() == 0

    def test_empty_is_rejected(self, ing_client, ingestion):
        assert add_text(ing_client, " \n\t ").status_code == 422
        assert ingestion.store.count() == 0

    def test_pipeline_checks_the_limit_too(self, ingestion):
        ingestion.max_text_chars = 10
        with pytest.raises(IngestionError, match="limit is 10"):
            ingestion.chunk_source("text", text="x" * 11)
        with pytest.raises(IngestionError, match="no text"):
            ingestion.chunk_source("text", text="   ")


class TestSearchAndTenants:
    """Search finds related chunks, only from the asking business."""

    def test_related_item_ranks_first(self, ing_client):
        bread = add_text(ing_client, BREAD, title="Bread").json()
        add_text(ing_client, TAX, title="Accounts")
        assert search(ing_client, "what loaves do you bake")[0]["item_id"] == bread["id"]

    def test_never_returns_another_business(self, ing_app, ingestion):
        with TestClient(ing_app) as a, TestClient(ing_app) as b:
            sign_up(a, "a@example.com", "Acme")
            b_id = sign_up(b, "b@example.com", "Bobs")
            add_text(a, BREAD, title="Acme bread")
            assert search(b, "sourdough loaves") == []
            # The store itself filters by business, not only the admin.
            vector = ingestion.embedder.embed_query("sourdough loaves")
            assert ingestion.store.search(b_id, vector, 5) == []
            assert len(search(a, "sourdough loaves")) == 1

    def test_search_unavailable_when_embedding_fails(self, ing_client, embedder):
        add_text(ing_client, BREAD)
        embedder.fail = True
        assert ing_client.post("/api/knowledge/search", json={"question": "q"}).status_code == 503


class TestDeleteAndReingest:
    """Deleting removes vectors; re-ingesting replaces them."""

    def test_delete_removes_vectors(self, ing_client, ingestion):
        item = add_text(ing_client, BREAD + "\n\n" + TAX).json()
        keep = add_text(ing_client, TAX, title="Keep").json()
        assert ingestion.store.count(item_id=item["id"]) == 2
        assert ing_client.delete(f"/api/knowledge/{item['id']}").status_code == 204
        assert ingestion.store.count(item_id=item["id"]) == 0
        assert ingestion.store.count(item_id=keep["id"]) == 1

    def test_reingest_replaces_vectors(self, ing_client, ing_app, ingestion):
        item = add_text(ing_client, BREAD + "\n\n" + TAX).json()
        ingestion.reingest(item["id"])
        ingestion.reingest(item["id"])
        assert ingestion.store.count(item_id=item["id"]) == 2
        assert len(search(ing_client, "sourdough")) == 2

    def test_item_deleted_while_processing_leaves_nothing(
        self, ing_client, ing_app, ingestion, embedder
    ):
        item = add_text(ing_client, BREAD).json()

        def delete_item():
            with ing_app.state.session_factory() as db:
                db.delete(db.get(kb.KnowledgeItem, item["id"]))
                db.commit()

        embedder.on_embed = delete_item
        assert ingestion.process(item["id"]) is None
        assert ingestion.store.count() == 0


class TestBackground:
    """Background workers process new items and resume pending ones."""

    def test_pending_items_resume_on_start(self, tmp_path):
        url = f"sqlite:///{tmp_path / 'admin.db'}"
        # First run: no embedding provider, so the item stays pending.
        first = create_app(make_settings(database_url=url))
        with TestClient(first) as client:
            sign_up(client)
            item = add_text(client, BREAD).json()
            assert item["status"] == "pending"
        # Next start: the background pipeline picks it up.
        pipeline = IngestionPipeline(RecordingEmbedder(), workers=1)
        app = create_app(make_settings(database_url=url), knowledge=pipeline)
        with TestClient(app) as client:
            client.post(
                "/api/auth/login",
                json={"email": "owner@example.com", "password": "correct horse battery"},
            )
            deadline = time.monotonic() + 10
            status = None
            while time.monotonic() < deadline:
                status = client.get(f"/api/knowledge/{item['id']}").json()["status"]
                if status == "ready":
                    break
                time.sleep(0.05)
            assert status == "ready"
            # New items are processed in the background too.
            new = add_text(client, TAX).json()
            assert new["status"] in {"pending", "processing", "ready"}
            while time.monotonic() < deadline:
                if client.get(f"/api/knowledge/{new['id']}").json()["status"] == "ready":
                    break
                time.sleep(0.05)
            assert client.get(f"/api/knowledge/{new['id']}").json()["status"] == "ready"


class TestBuild:
    """build_pipeline and the settings that configure it."""

    def test_no_provider_outside_development_is_not_connected(self):
        assert isinstance(build_pipeline(make_settings()), kb.NotConnectedPipeline)

    def test_default_registry_embeds_in_process(self):
        pipeline = build_pipeline(make_settings(app_env="development", model_overrides=()))
        assert isinstance(pipeline, IngestionPipeline)
        # WIZ-62: the shipped registry embeds with fastembed (nomic prefixes wrap it).
        assert pipeline.embedder.name == "nomic-ai/nomic-embed-text-v1.5-Q"
        assert pipeline.embedder.dimensions == 768

    def test_settings_reach_the_chunker(self):
        pipeline = build_pipeline(
            make_settings(
                embedding_provider="hashing",
                model_overrides=(),
                knowledge_chunk_tokens=300,
                knowledge_chunk_overlap_tokens=40,
                knowledge_max_text_chars=1234,
            )
        )
        assert (pipeline.chunker.size, pipeline.chunker.overlap) == (300, 40)
        assert pipeline.max_text_chars == 1234

    def test_openai_needs_a_key(self):
        with pytest.raises(RuntimeError, match="EMBEDDING_API_KEY"):
            build_pipeline(make_settings(embedding_provider="openai", model_overrides=()))

    def test_settings_from_env(self, monkeypatch):
        from wizbot_admin.config import Settings

        monkeypatch.setenv("KNOWLEDGE_CHUNK_TOKENS", "400")
        monkeypatch.setenv("KNOWLEDGE_CHUNK_OVERLAP_TOKENS", "60")
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        monkeypatch.setenv("EMBEDDING_DIMENSIONS", "512")
        s = Settings.from_env()
        assert (s.knowledge_chunk_tokens, s.knowledge_chunk_overlap_tokens) == (400, 60)
        assert (s.embedding_provider, s.embedding_dimensions) == ("openai", 512)
