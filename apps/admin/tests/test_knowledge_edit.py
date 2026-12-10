"""Tests for viewing and editing knowledge items (WIZ-61).

Purpose:
    Checks the item page (GET /knowledge/{id}) for text, file and URL items, saving edits from
    the form and from PATCH /api/knowledge/{id}: text items change heading and body, files and
    web addresses only their heading; a change sets the item back to pending and is re-ingested
    once, an unchanged save is not; validation errors keep the input; another business's item
    is a 404. With the real (inline) pipeline: an edit replaces the chunks and a title change
    changes the embedded text, and a run that read the item before an edit never keeps its
    chunks or reports its result.

How it is used:
    Run with `pytest` from apps/admin. The page tests use tests/fake_knowledge_pipeline.py; the
    pipeline tests use an inline IngestionPipeline on the hashing embedder and SQLite.

Contents:
    Fixtures pipeline, kb_app, kb_client. Helpers add_url, add_file.
    TestItemPage, TestFormEdit, TestApiEdit, TestPipelineEdits.
"""

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_settings
from tests.fake_knowledge_pipeline import FakeKnowledgePipeline
from tests.ingestion_helpers import RecordingEmbedder, inline_pipeline
from tests.test_knowledge import LIMIT, add_text, sign_up
from wizbot_admin import knowledge as kb
from wizbot_admin.main import create_app


@pytest.fixture
def pipeline():
    """A fake ingestion pipeline."""
    return FakeKnowledgePipeline()


@pytest.fixture
def kb_app(pipeline):
    """An admin app wired to the fake pipeline."""
    return create_app(make_settings(), knowledge=pipeline)


@pytest.fixture
def kb_client(kb_app):
    """A TestClient (not following redirects) for kb_app."""
    with TestClient(kb_app, follow_redirects=False) as c:
        yield c


def add_url(client, url="https://acme.example/hours", title=""):
    """Add a web address item through the JSON API."""
    resp = client.post("/api/knowledge", json={"type": "url", "title": title, "url": url})
    assert resp.status_code == 201, resp.text
    return resp.json()


def add_file(client, name="faq.txt", data=b"We deliver on Fridays.\n"):
    """Upload a text file item."""
    resp = client.post(
        "/api/knowledge", data={"type": "file"}, files={"file": (name, data, "text/plain")}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestItemPage:
    """GET /knowledge/{id}: details, body and the edit form."""

    def test_text_item_shows_heading_body_and_details(self, kb_app, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client, text="We open at 9am.\nClosed Sundays.", title="Hours").json()
        FakeKnowledgePipeline.finish(kb_app, item["id"], "ready", chunk_count=3)
        page = kb_client.get(f"/knowledge/{item['id']}")
        assert page.status_code == 200
        assert '<h1 class="kb-item-heading" id="kb-item-heading">Hours</h1>' in page.text
        assert 'name="title"' in page.text and 'value="Hours"' in page.text
        assert ">We open at 9am.\nClosed Sundays.</textarea>" in page.text
        assert ">Ready<" in page.text and ">3<" in page.text
        assert "Updated" in page.text
        assert 'href="/knowledge#list"' in page.text
        assert "/static/knowledge-item.js" in page.text

    def test_file_item_body_is_read_only(self, kb_client):
        sign_up(kb_client)
        item = add_file(kb_client)
        page = kb_client.get(f"/knowledge/{item['id']}")
        assert page.status_code == 200
        assert 'name="title"' in page.text
        assert "<textarea" not in page.text
        assert "faq.txt" in page.text
        assert "delete this item from the Knowledge list and add it again" in page.text

    def test_url_item_body_is_read_only(self, kb_client):
        sign_up(kb_client)
        item = add_url(kb_client)
        page = kb_client.get(f"/knowledge/{item['id']}")
        assert page.status_code == 200
        assert "<textarea" not in page.text
        assert 'href="https://acme.example/hours"' in page.text

    def test_list_links_to_item(self, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        rows = kb_client.get("/knowledge/_rows").text
        assert f'href="/knowledge/{item["id"]}"' in rows
        assert "View / edit" in rows

    def test_other_business_item_is_404(self, kb_app):
        with (
            TestClient(kb_app, follow_redirects=False) as a,
            TestClient(kb_app, follow_redirects=False) as b,
        ):
            sign_up(a)
            sign_up(b, email="other@example.com", business="Other")
            item = add_text(a, title="Secret").json()
            page = b.get(f"/knowledge/{item['id']}")
            assert page.status_code == 404
            assert "Secret" not in page.text
            assert b.post(f"/knowledge/{item['id']}", data={"title": "x"}).status_code == 404
            assert b.patch(f"/api/knowledge/{item['id']}", json={"title": "x"}).status_code == 404
            assert a.get(f"/api/knowledge/{item['id']}").json()["title"] == "Secret"

    def test_needs_login(self, kb_client):
        assert kb_client.get("/knowledge/x").status_code == 303
        assert kb_client.post("/knowledge/x", data={"title": "t"}).status_code == 303
        assert kb_client.patch("/api/knowledge/x", json={"title": "t"}).status_code == 401

    def test_cross_site_post_blocked(self, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        resp = kb_client.post(
            f"/knowledge/{item['id']}",
            data={"title": "t", "text": "x"},
            headers={"Origin": "https://evil.example"},
        )
        assert resp.status_code == 403


class TestFormEdit:
    """POST /knowledge/{id} from the item page."""

    def test_text_item_saves_title_and_text(self, kb_app, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, text="We open at 9am.", title="Hours").json()
        FakeKnowledgePipeline.finish(kb_app, item["id"], "ready", chunk_count=1)
        resp = kb_client.post(
            f"/knowledge/{item['id']}",
            data={"title": "  Opening   hours ", "text": "We open at 8am.\r\nClosed Sundays."},
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/knowledge?updated=1#list"
        got = kb_client.get(f"/api/knowledge/{item['id']}").json()
        assert got["title"] == "Opening hours"
        assert got["text"] == "We open at 8am.\nClosed Sundays."
        assert got["char_count"] == len("We open at 8am.\nClosed Sundays.")
        assert got["status"] == "pending"
        assert got["chunk_count"] is None
        assert got["updated_at"] > item["updated_at"]
        assert pipeline.reingested == [item["id"]]
        page = kb_client.get("/knowledge?updated=1").text
        assert "Saved. The item shows as pending" in page

    def test_unchanged_save_does_not_reingest(self, kb_app, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, text="Line one\nLine two", title="Hours").json()
        FakeKnowledgePipeline.finish(kb_app, item["id"], "ready", chunk_count=1)
        resp = kb_client.post(
            f"/knowledge/{item['id']}", data={"title": "Hours", "text": "Line one\r\nLine two"}
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/knowledge/{item['id']}?unchanged=1"
        assert pipeline.reingested == []
        got = kb_client.get(f"/api/knowledge/{item['id']}").json()
        assert got["status"] == "ready" and got["chunk_count"] == 1
        assert "Nothing changed" in kb_client.get(resp.headers["location"]).text

    def test_file_item_heading_change_is_reingested(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_file(kb_client)
        resp = kb_client.post(f"/knowledge/{item['id']}", data={"title": "Delivery FAQ"})
        assert resp.status_code == 303
        got = kb_client.get(f"/api/knowledge/{item['id']}").json()
        assert got["title"] == "Delivery FAQ"
        assert got["filename"] == "faq.txt"
        assert pipeline.reingested == [item["id"]]

    def test_file_item_empty_heading_uses_file_name(self, kb_client):
        sign_up(kb_client)
        item = add_file(kb_client)
        kb_client.post(f"/knowledge/{item['id']}", data={"title": "Delivery FAQ"})
        kb_client.post(f"/knowledge/{item['id']}", data={"title": ""})
        assert kb_client.get(f"/api/knowledge/{item['id']}").json()["title"] == "faq.txt"

    def test_url_item_body_edit_rejected(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_url(kb_client)
        resp = kb_client.post(
            f"/knowledge/{item['id']}", data={"title": "Hours", "text": "Injected"}
        )
        assert resp.status_code == 422
        assert "Only pasted text can be edited" in resp.text
        assert pipeline.reingested == []
        assert kb_client.get(f"/api/knowledge/{item['id']}").json()["title"] != "Hours"

    def test_empty_title_keeps_input(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, title="Hours").json()
        resp = kb_client.post(
            f"/knowledge/{item['id']}", data={"title": "  ", "text": "My new text"}
        )
        assert resp.status_code == 422
        assert "Give this knowledge a title." in resp.text
        assert ">My new text</textarea>" in resp.text
        assert pipeline.reingested == []

    def test_over_limit_text_keeps_input(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, title="Hours").json()
        resp = kb_client.post(
            f"/knowledge/{item['id']}", data={"title": "Big", "text": "b" * (LIMIT + 5)}
        )
        assert resp.status_code == 413
        assert "The text is 200,005 characters. The limit is 200,000" in resp.text
        assert "b" * (LIMIT + 5) in resp.text
        assert 'value="Big"' in resp.text
        assert kb_client.get(f"/api/knowledge/{item['id']}").json()["title"] == "Hours"

    def test_empty_text_rejected(self, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        resp = kb_client.post(f"/knowledge/{item['id']}", data={"title": "Hours", "text": " "})
        assert resp.status_code == 422
        assert "Paste some text to add." in resp.text

    def test_queue_failure_marks_item_failed(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        pipeline.fail_submit = True
        kb_client.post(f"/knowledge/{item['id']}", data={"title": "New", "text": "New text"})
        got = kb_client.get(f"/api/knowledge/{item['id']}").json()
        assert got["status"] == "failed"
        assert "Couldn't start processing" in got["error"]


class TestApiEdit:
    """PATCH /api/knowledge/{id}."""

    def test_patch_text_item(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, text="Old", title="Hours").json()
        resp = kb_client.patch(f"/api/knowledge/{item['id']}", json={"text": "New\r\nbody"})
        assert resp.status_code == 200, resp.text
        got = resp.json()
        assert got["title"] == "Hours"  # left out, so kept
        assert got["text"] == "New\nbody"
        assert got["char_count"] == 8
        assert got["status"] == "pending"
        assert got["editable"] == ["title", "text"]
        assert pipeline.reingested == [item["id"]]

    def test_patch_unchanged_does_not_reingest(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, text="Same", title="Hours").json()
        resp = kb_client.patch(
            f"/api/knowledge/{item['id']}", json={"title": "Hours", "text": "Same"}
        )
        assert resp.status_code == 200
        assert pipeline.reingested == []

    def test_patch_url_title_only(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_url(kb_client)
        assert item["editable"] == ["title"]
        resp = kb_client.patch(f"/api/knowledge/{item['id']}", json={"title": "Hours page"})
        assert resp.status_code == 200
        assert resp.json()["title"] == "Hours page"
        assert pipeline.reingested == [item["id"]]
        resp = kb_client.patch(f"/api/knowledge/{item['id']}", json={"text": "x"})
        assert resp.status_code == 422
        assert resp.json()["field"] == "text"

    @pytest.mark.parametrize(
        ("body", "field", "status"),
        [
            ({"title": ""}, "title", 422),
            ({"title": "t" * 201}, "title", 422),
            ({"text": ""}, "text", 422),
            ({"text": "a" * (LIMIT + 1)}, "text", 413),
            ({"title": 5}, "title", 422),
        ],
    )
    def test_patch_validation(self, kb_client, pipeline, body, field, status):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        resp = kb_client.patch(f"/api/knowledge/{item['id']}", json=body)
        assert resp.status_code == status
        assert resp.json()["field"] == field
        assert pipeline.reingested == []

    def test_patch_needs_object(self, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        assert kb_client.patch(f"/api/knowledge/{item['id']}", json=["x"]).status_code == 422


class TestPipelineEdits:
    """Edits with the real ingestion pipeline (inline, hashing embedder, SQLite store)."""

    @pytest.fixture
    def embedder(self):
        """A recording hashing embedder."""
        return RecordingEmbedder()

    @pytest.fixture
    def ingestion(self, embedder):
        """An inline pipeline."""
        return inline_pipeline(embedder, chunk_tokens=100, overlap_tokens=15)

    @pytest.fixture
    def client(self, ingestion):
        """A signed-in client on an app using the inline pipeline."""
        app = create_app(make_settings(), knowledge=ingestion)
        with TestClient(app, follow_redirects=False) as c:
            sign_up(c)
            yield c

    def test_edit_replaces_chunks(self, client, ingestion):
        item = add_text(client, text="We bake sourdough every morning.", title="Bread").json()
        assert client.get(f"/api/knowledge/{item['id']}").json()["status"] == "ready"
        resp = client.patch(
            f"/api/knowledge/{item['id']}", json={"text": "We repair bicycles on Tuesdays."}
        )
        assert resp.json()["status"] == "ready"  # inline: processed before returning
        assert ingestion.store.count(item_id=item["id"]) == 1
        results = client.post("/api/knowledge/search", json={"question": "bicycles"}).json()[
            "results"
        ]
        assert "bicycles" in results[0]["text"]
        assert all("sourdough" not in r["text"] for r in results)

    def test_title_change_changes_embedded_text(self, client, embedder):
        item = add_text(client, text="We bake sourdough every morning.", title="Bread").json()
        before = embedder.batches[-1]
        client.post(
            f"/knowledge/{item['id']}",
            data={"title": "Bakery", "text": "We bake sourdough every morning."},
        )
        after = embedder.batches[-1]
        assert before != after
        assert any("Bakery" in t for t in after)
        assert all("Bakery" not in t for t in before)

    def test_stale_run_does_not_overwrite_newer_edit(self, client, ingestion, embedder):
        item = add_text(client, text="Old content about sourdough.", title="Bread").json()
        session_factory = ingestion.session_factory
        edited = {"done": False}

        def edit_during_embedding():
            # The first run is embedding the old text when the admin saves an edit.
            if edited["done"]:
                return
            edited["done"] = True
            with session_factory() as db:
                obj = db.get(kb.KnowledgeItem, item["id"])
                kb.update_item(db, ingestion, obj, "Bread", "New content about bicycles.")

        embedder.on_embed = edit_during_embedding
        assert ingestion.process(item["id"]) is None  # the stale run drops its result
        embedder.on_embed = None
        got = client.get(f"/api/knowledge/{item['id']}").json()
        assert got["status"] == "ready"
        assert got["text"] == "New content about bicycles."
        assert ingestion.store.count(item_id=item["id"]) == 1
        results = client.post("/api/knowledge/search", json={"question": "bicycles"}).json()[
            "results"
        ]
        assert "bicycles" in results[0]["text"]
        assert all("sourdough" not in r["text"] for r in results)

    def test_edit_during_write_is_processed_again(self, client, ingestion, monkeypatch):
        item = add_text(client, text="Old content about sourdough.", title="Bread").json()
        real_replace = ingestion.store.replace
        calls = []

        def replace_then_edit(item_id, chunks, vectors):
            ok = real_replace(item_id, chunks, vectors)
            calls.append([c.text for c in chunks])
            if len(calls) == 1:
                # The edit commits just after this run's check, while it writes old chunks.
                with ingestion.session_factory() as db:
                    obj = db.get(kb.KnowledgeItem, item_id)
                    obj.text = "New content about bicycles."
                    obj.content_version = (obj.content_version or 0) + 1
                    db.commit()
            return ok

        monkeypatch.setattr(ingestion.store, "replace", replace_then_edit)
        ingestion.process(item["id"])
        assert len(calls) == 2  # processed again with the new content
        assert "bicycles" in calls[-1][0]
        assert client.get(f"/api/knowledge/{item['id']}").json()["status"] == "ready"
