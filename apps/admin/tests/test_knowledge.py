"""Tests for the Knowledge page and API (WIZ-6), with the ingestion pipeline faked.

Purpose:
    Checks the WIZ-6 acceptance criteria that the admin owns: adding text, files and URLs (each
    pending straight away and handed to the pipeline), the large text area and its limit (at,
    over, empty, CRLF line endings, characters outside the BMP), file type and size checks,
    listing with status and chunk count, the rows fragment the page polls, deleting (including
    from the vector database), test questions, auth, and that a business only sees its own items.

How it is used:
    Run with `pytest` from apps/admin. tests/fake_knowledge_pipeline.py stands in for WIZ-5.

Contents:
    Fixtures pipeline, kb_app, kb_client. Helpers sign_up, add_text, pdf_bytes, docx_bytes.
    Test classes per concern, and TestAcceptance (paste long text, see it ready with chunks).
"""

import io
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD, make_settings
from tests.fake_knowledge_pipeline import FakeKnowledgePipeline
from wizbot_admin import knowledge as kb
from wizbot_admin.main import create_app

LIMIT = 200_000


@pytest.fixture
def pipeline():
    """A fake ingestion pipeline."""
    return FakeKnowledgePipeline()


@pytest.fixture
def kb_app(pipeline):
    """An admin app wired to the fake pipeline, with a 1 KB file limit to keep tests small."""
    return create_app(make_settings(knowledge_max_file_bytes=1024), knowledge=pipeline)


@pytest.fixture
def kb_client(kb_app):
    """A TestClient (not following redirects) for kb_app."""
    with TestClient(kb_app, follow_redirects=False) as c:
        yield c


def sign_up(client, email="owner@example.com", business="Acme Bakery"):
    """Sign up through the JSON API (the client keeps the cookie); returns the business id."""
    resp = client.post(
        "/api/auth/signup", json={"business_name": business, "email": email, "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["business"]["id"]


def add_text(client, text="We open at 9am.", title="Opening hours"):
    """Add a text item through the JSON API."""
    return client.post("/api/knowledge", json={"type": "text", "title": title, "text": text})


def pdf_bytes():
    """The start of a real-looking PDF."""
    return b"%PDF-1.7\n1 0 obj << >> endobj\n%%EOF\n"


def docx_bytes():
    """A minimal zip with the part every .docx has."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
    return buf.getvalue()


class TestAuth:
    """Every Knowledge route needs a session."""

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("get", "/api/knowledge"),
            ("post", "/api/knowledge"),
            ("get", "/api/knowledge/x"),
            ("delete", "/api/knowledge/x"),
            ("post", "/api/knowledge/search"),
        ],
    )
    def test_api_needs_login(self, kb_client, method, path):
        assert getattr(kb_client, method)(path).status_code == 401

    @pytest.mark.parametrize("path", ["/knowledge", "/knowledge/_rows"])
    def test_pages_redirect_to_login(self, kb_client, path):
        resp = kb_client.get(path)
        assert resp.status_code == 303
        assert resp.headers[
            "location"
        ] == f"/login?next={path.replace('/', '%2F')}" or resp.headers["location"].startswith(
            "/login?next="
        )

    def test_delete_form_needs_login(self, kb_client):
        assert kb_client.post("/knowledge/x/delete").status_code == 303

    def test_cross_site_post_blocked(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post(
            "/knowledge",
            data={"type": "text", "title": "t", "text": "x"},
            headers={"Origin": "https://evil.example"},
        )
        assert resp.status_code == 403


class TestCreateText:
    """Pasted text: title, limit, empty, line endings."""

    def test_text_is_pending_and_handed_to_pipeline(self, kb_client, pipeline):
        business = sign_up(kb_client)
        resp = add_text(kb_client)
        assert resp.status_code == 201
        item = resp.json()
        assert item["status"] == "pending"
        assert item["type"] == "text"
        assert item["char_count"] == len("We open at 9am.")
        assert item["chunk_count"] is None
        assert pipeline.submitted == [
            {
                "id": item["id"],
                "business_id": business,
                "kind": "text",
                "text": "We open at 9am.",
                "url": None,
                "filename": None,
                "file_data": None,
            }
        ]

    def test_text_at_the_limit_is_one_item(self, kb_client, pipeline):
        sign_up(kb_client)
        resp = add_text(kb_client, text="a" * LIMIT)
        assert resp.status_code == 201
        assert resp.json()["char_count"] == LIMIT
        assert len(pipeline.submitted) == 1

    def test_text_over_the_limit_is_rejected(self, kb_client, pipeline):
        sign_up(kb_client)
        resp = add_text(kb_client, text="a" * (LIMIT + 1))
        assert resp.status_code == 413
        assert resp.json()["field"] == "text"
        assert "200,001 characters" in resp.json()["detail"]
        assert "200,000" in resp.json()["detail"]
        assert pipeline.submitted == []
        assert kb_client.get("/api/knowledge").json()["items"] == []

    @pytest.mark.parametrize("text", ["", "   \n\t  ", None])
    def test_empty_text_is_rejected(self, kb_client, text):
        sign_up(kb_client)
        resp = kb_client.post("/api/knowledge", json={"type": "text", "title": "t", "text": text})
        assert resp.status_code == 422
        assert resp.json() == {"detail": "Paste some text to add.", "field": "text"}

    def test_title_required_for_text(self, kb_client):
        sign_up(kb_client)
        resp = add_text(kb_client, title="  ")
        assert resp.status_code == 422
        assert resp.json()["field"] == "title"

    def test_title_too_long(self, kb_client):
        sign_up(kb_client)
        assert add_text(kb_client, title="t" * 201).status_code == 422

    def test_crlf_counts_as_one_character(self, kb_client, pipeline):
        """Browsers submit \\r\\n; the live count sees \\n. Text at the limit must still fit."""
        sign_up(kb_client)
        text = ("a" * 9 + "\r\n") * (LIMIT // 10)  # LIMIT characters once normalised
        resp = kb_client.post(
            "/knowledge",
            data={"type": "text", "title": "Lines", "text": text},
        )
        assert resp.status_code == 303
        assert pipeline.submitted[0]["text"] == text.replace("\r\n", "\n")
        assert len(pipeline.submitted[0]["text"]) == LIMIT

    def test_astral_characters_count_once(self, kb_client):
        """The limit counts code points, as the page's script does, not UTF-16 units or bytes."""
        sign_up(kb_client)
        resp = kb_client.post(
            "/knowledge", data={"type": "text", "title": "Emoji", "text": "\U0001f600" * LIMIT}
        )
        assert resp.status_code == 303  # 800 KB of UTF-8 fits the form parser's part limit

    def test_limit_comes_from_settings(self, pipeline):
        app = create_app(make_settings(knowledge_max_text_chars=10), knowledge=pipeline)
        with TestClient(app) as c:
            sign_up(c)
            assert add_text(c, text="x" * 10).status_code == 201
            assert add_text(c, text="x" * 11).status_code == 413
            assert 'data-max-chars="10"' in c.get("/knowledge").text
            # Far past the limit the form parser itself refuses; still a clear message, not a 400.
            huge = c.post("/knowledge", data={"type": "text", "title": "t", "text": "x" * 200_000})
            assert huge.status_code == 413
            assert "longer than the 10 character limit" in huge.text
            api = c.post(
                "/api/knowledge", data={"type": "text", "title": "t", "text": "x" * 200_000}
            )
            assert api.status_code == 413
            assert api.json()["field"] == "text"

    def test_form_over_limit_shows_message_and_keeps_text(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post(
            "/knowledge", data={"type": "text", "title": "Big", "text": "b" * (LIMIT + 5)}
        )
        assert resp.status_code == 413
        assert "The text is 200,005 characters. The limit is 200,000" in resp.text
        assert "b" * (LIMIT + 5) in resp.text  # nothing the admin pasted is lost
        assert 'value="Big"' in resp.text

    def test_form_empty_text_shows_message(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post("/knowledge", data={"type": "text", "title": "t", "text": ""})
        assert resp.status_code == 422
        assert "Paste some text to add." in resp.text


class TestCreateFileAndUrl:
    """Uploads (type and size checked on the server) and web addresses."""

    @pytest.mark.parametrize(
        ("name", "data", "ctype"),
        [
            ("menu.pdf", pdf_bytes(), "application/pdf"),
            (
                "Policy.DOCX",
                docx_bytes(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            ("faq.txt", "Délivery: yes\n".encode(), "text/plain"),
        ],
    )
    def test_supported_files(self, kb_client, pipeline, name, data, ctype):
        sign_up(kb_client)
        resp = kb_client.post(
            "/api/knowledge",
            data={"type": "file"},
            files={"file": (name, data, "application/octet-stream")},
        )
        assert resp.status_code == 201, resp.text
        item = resp.json()
        assert item["status"] == "pending"
        assert item["title"] == name  # file name when no title is given
        assert item["filename"] == name
        assert item["content_type"] == ctype
        assert item["size_bytes"] == len(data)
        assert pipeline.submitted[0]["file_data"] == data

    def test_path_in_filename_is_dropped(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post(
            "/api/knowledge",
            data={"type": "file", "title": "Menu"},
            files={"file": ("..\\..\\etc\\menu.pdf", pdf_bytes())},
        )
        assert resp.json()["filename"] == "menu.pdf"
        assert resp.json()["title"] == "Menu"

    @pytest.mark.parametrize(
        ("name", "data", "message"),
        [
            ("run.exe", b"MZ...", "run.exe isn't a supported file"),
            ("notes.doc", b"\xd0\xcf\x11\xe0", "isn't a supported file"),
            ("fake.pdf", b"hello", "fake.pdf doesn't look like a PDF file"),
            ("fake.docx", b"PK\x03\x04garbage", "doesn't look like a Word file"),
            ("bin.txt", b"\x00\x01\x02", "doesn't look like a Text file"),
            ("empty.txt", b"", "empty.txt is empty"),
        ],
    )
    def test_rejected_files(self, kb_client, pipeline, name, data, message):
        sign_up(kb_client)
        resp = kb_client.post("/api/knowledge", data={"type": "file"}, files={"file": (name, data)})
        assert resp.status_code == 422
        assert message in resp.json()["detail"]
        assert pipeline.submitted == []

    def test_file_over_size_limit(self, kb_client, pipeline):
        sign_up(kb_client)
        resp = kb_client.post(
            "/api/knowledge", data={"type": "file"}, files={"file": ("big.txt", b"a" * 1025)}
        )
        assert resp.status_code == 413
        assert "larger than the" in resp.json()["detail"]
        assert pipeline.submitted == []

    def test_file_at_size_limit(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post(
            "/api/knowledge", data={"type": "file"}, files={"file": ("ok.txt", b"a" * 1024)}
        )
        assert resp.status_code == 201

    def test_missing_file(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post("/api/knowledge", data={"type": "file"})
        assert resp.status_code == 422
        assert resp.json()["detail"] == "Choose a file to upload."

    def test_file_via_json_is_refused(self, kb_client):
        sign_up(kb_client)
        assert kb_client.post("/api/knowledge", json={"type": "file"}).status_code == 422

    def test_form_shows_file_error(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post("/knowledge", data={"type": "file"}, files={"file": ("x.exe", b"MZ")})
        assert resp.status_code == 422
        assert "x.exe isn&#39;t a supported file" in resp.text

    def test_url(self, kb_client, pipeline):
        sign_up(kb_client)
        resp = kb_client.post(
            "/api/knowledge", json={"type": "url", "url": " https://example.com/hours "}
        )
        assert resp.status_code == 201
        assert resp.json()["url"] == "https://example.com/hours"
        assert resp.json()["title"] == "https://example.com/hours"
        assert pipeline.submitted[0]["url"] == "https://example.com/hours"

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "example.com",
            "ftp://example.com/x",
            "javascript:alert(1)",
            "https://",
            "http://u:p@example.com/",
            "https://example.com/" + "a" * 2048,
        ],
    )
    def test_bad_url(self, kb_client, url):
        sign_up(kb_client)
        resp = kb_client.post("/api/knowledge", json={"type": "url", "url": url})
        assert resp.status_code == 422
        assert resp.json()["field"] == "url"

    @pytest.mark.parametrize("body", [{"type": "video"}, {}, [], "text"])
    def test_unknown_type(self, kb_client, body):
        sign_up(kb_client)
        assert kb_client.post("/api/knowledge", json=body).status_code == 422

    def test_pipeline_refusal_marks_item_failed(self, kb_client, pipeline):
        sign_up(kb_client)
        pipeline.fail_submit = True
        resp = add_text(kb_client)
        assert resp.status_code == 201
        assert resp.json()["status"] == "failed"
        assert "Couldn't start processing" in resp.json()["error"]


class TestListAndView:
    """The list: newest first, status, chunk count, error, and the polled fragment."""

    def test_list_newest_first_with_status_and_chunks(self, kb_app, kb_client):
        sign_up(kb_client)
        first = add_text(kb_client, title="First").json()
        second = add_text(kb_client, title="Second").json()
        FakeKnowledgePipeline.finish(kb_app, first["id"], "ready", chunk_count=12)
        FakeKnowledgePipeline.finish(
            kb_app, second["id"], "failed", error="Could not read the text."
        )
        items = kb_client.get("/api/knowledge").json()["items"]
        assert [i["title"] for i in items] == ["Second", "First"]
        assert items[0]["status"] == "failed"
        assert items[0]["error"] == "Could not read the text."
        assert items[0]["chunk_count"] is None
        assert items[1]["status"] == "ready"
        assert items[1]["chunk_count"] == 12
        assert "text" not in items[1]

    def test_view_includes_text(self, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client, text="Hello\r\nthere").json()
        got = kb_client.get(f"/api/knowledge/{item['id']}").json()
        assert got["text"] == "Hello\nthere"

    def test_view_missing(self, kb_client):
        sign_up(kb_client)
        assert kb_client.get("/api/knowledge/nope").status_code == 404

    def test_rows_fragment_follows_status(self, kb_app, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client, title="Hours").json()
        rows = kb_client.get("/knowledge/_rows")
        assert rows.headers["X-Knowledge-Fragment"] == "rows"
        assert 'data-status="pending"' in rows.text
        assert ">Pending<" in rows.text
        FakeKnowledgePipeline.finish(kb_app, item["id"], "processing")
        assert 'data-status="processing"' in kb_client.get("/knowledge/_rows").text
        FakeKnowledgePipeline.finish(kb_app, item["id"], "ready", chunk_count=1234)
        rows = kb_client.get("/knowledge/_rows").text
        assert 'data-status="ready"' in rows
        assert "1,234" in rows
        assert "<html" not in rows

    def test_rows_show_error(self, kb_app, kb_client):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        FakeKnowledgePipeline.finish(kb_app, item["id"], "failed", error="Page returned 404")
        rows = kb_client.get("/knowledge/_rows").text
        assert ">Failed<" in rows
        assert "Page returned 404" in rows

    def test_titles_are_escaped(self, kb_client):
        sign_up(kb_client)
        add_text(kb_client, title="<script>alert(1)</script>")
        page = kb_client.get("/knowledge").text
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page

    def test_record_result_rejects_unknown_status(self, kb_app):
        with pytest.raises(ValueError):
            FakeKnowledgePipeline.finish(kb_app, "x", "done")

    def test_record_result_for_deleted_item(self, kb_app):
        assert FakeKnowledgePipeline.finish(kb_app, "missing", "ready", chunk_count=1) is None


class TestPage:
    """The page itself: the large text area, the counter and the add flow without JavaScript."""

    def test_page_has_large_resizable_text_area_and_counter(self, kb_client):
        sign_up(kb_client)
        page = kb_client.get("/knowledge")
        assert page.status_code == 200
        textarea = re.search(r"<textarea[^>]*>", page.text).group(0)
        assert 'name="text"' in textarea
        assert int(re.search(r'rows="(\d+)"', textarea).group(1)) >= 15
        assert "maxlength" not in textarea  # the browser must not silently cut long pastes
        assert 'data-max-chars="200000"' in page.text
        assert "Up to 200,000 characters." in page.text
        assert 'id="kb-title"' in page.text
        assert "/static/knowledge.js" in page.text
        for kind in ("text", "file", "url"):
            assert f'name="type" value="{kind}"' in page.text

    def test_css_makes_text_area_full_width_and_resizable(self):
        from wizbot_admin.templating import BASE_DIR

        css = (BASE_DIR / "static" / "admin.css").read_text()
        rule = re.search(r"\.kb-src-text textarea \{([^}]*)\}", css).group(1)
        assert "width: 100%" in rule
        assert "resize: vertical" in rule
        assert "overflow: auto" in rule

    def test_add_from_form_redirects_and_lists_pending(self, kb_client):
        sign_up(kb_client)
        resp = kb_client.post(
            "/knowledge", data={"type": "text", "title": "Hours", "text": "9 to 5"}
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/knowledge?added=1#add"
        page = kb_client.get("/knowledge?added=1").text
        assert "Added. It shows as pending" in page
        assert "Hours" in page
        assert ">Pending<" in page

    def test_dashboard_links_to_knowledge(self, kb_client):
        sign_up(kb_client)
        assert 'href="/knowledge"' in kb_client.get("/").text


class TestDelete:
    """Deleting removes the item and its chunks; nothing is lost if the vector DB is down."""

    def test_api_delete(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client).json()
        assert kb_client.delete(f"/api/knowledge/{item['id']}").status_code == 204
        assert pipeline.removed == [item["id"]]
        assert kb_client.get("/api/knowledge").json()["items"] == []
        assert kb_client.delete(f"/api/knowledge/{item['id']}").status_code == 404

    def test_form_delete(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, title="Old menu").json()
        resp = kb_client.post(f"/knowledge/{item['id']}/delete")
        assert resp.status_code == 303
        assert resp.headers["location"] == "/knowledge?deleted=1#list"
        assert pipeline.removed == [item["id"]]
        assert "Old menu" not in kb_client.get("/knowledge?deleted=1").text

    def test_vector_db_down_keeps_item(self, kb_client, pipeline):
        sign_up(kb_client)
        item = add_text(kb_client, title="Keep me").json()
        pipeline.fail_remove = True
        assert kb_client.delete(f"/api/knowledge/{item['id']}").status_code == 503
        page = kb_client.post(f"/knowledge/{item['id']}/delete")
        assert page.status_code == 503
        assert "Couldn&#39;t delete" in page.text
        assert len(kb_client.get("/api/knowledge").json()["items"]) == 1

    def test_form_delete_missing(self, kb_client):
        sign_up(kb_client)
        assert kb_client.post("/knowledge/nope/delete").status_code == 404


class TestSearch:
    """The test question box."""

    def test_results_show_chunks_and_source(self, kb_client, pipeline):
        business = sign_up(kb_client)
        item = add_text(kb_client, title="Opening hours").json()
        pipeline.chunks = [kb.RetrievedChunk(item["id"], "We open at 9am on Saturdays.", 0.91)]
        resp = kb_client.post("/api/knowledge/search", json={"question": " When do you open? "})
        assert resp.status_code == 200
        assert resp.json()["results"] == [
            {
                "item_id": item["id"],
                "title": "Opening hours",
                "type": "text",
                "text": "We open at 9am on Saturdays.",
                "score": 0.91,
                "heading": None,
                "page": None,
                "chunk_id": None,
            }
        ]
        assert pipeline.searches == [(business, "When do you open?", kb.SEARCH_LIMIT)]
        page = kb_client.get("/knowledge", params={"question": "When do you open?"}).text
        assert "We open at 9am on Saturdays." in page
        assert "score 0.91" in page

    def test_no_matches(self, kb_client):
        sign_up(kb_client)
        assert "Nothing in your knowledge matches" in kb_client.get("/knowledge?question=hi").text

    def test_unavailable(self, kb_client, pipeline):
        sign_up(kb_client)
        pipeline.search_unavailable = True
        assert kb_client.post("/api/knowledge/search", json={"question": "hi"}).status_code == 503
        assert "Test questions work once" in kb_client.get("/knowledge?question=hi").text

    @pytest.mark.parametrize(
        "body", [{}, {"question": ""}, {"question": 3}, {"question": "x" * 1001}]
    )
    def test_bad_question(self, kb_client, body):
        sign_up(kb_client)
        assert kb_client.post("/api/knowledge/search", json=body).status_code == 422

    def test_default_pipeline_is_not_connected(self, client):
        sign_up(client)
        resp = add_text(client)
        assert resp.json()["status"] == "pending"
        assert client.post("/api/knowledge/search", json={"question": "hi"}).status_code == 503
        assert client.delete(f"/api/knowledge/{resp.json()['id']}").status_code == 204


class TestTenants:
    """An admin only ever sees, deletes or searches their own business's knowledge."""

    def test_other_business_cannot_see_or_delete(self, kb_app, pipeline):
        with (
            TestClient(kb_app, follow_redirects=False) as a,
            TestClient(kb_app, follow_redirects=False) as b,
        ):
            sign_up(a, "a@example.com", "Acme")
            sign_up(b, "b@example.com", "Bobs")
            item = add_text(a, title="Acme secret").json()
            assert b.get("/api/knowledge").json()["items"] == []
            assert b.get(f"/api/knowledge/{item['id']}").status_code == 404
            assert b.delete(f"/api/knowledge/{item['id']}").status_code == 404
            assert b.post(f"/knowledge/{item['id']}/delete").status_code == 404
            assert "Acme secret" not in b.get("/knowledge").text
            assert "Acme secret" not in b.get("/knowledge/_rows").text
            assert pipeline.removed == []
            assert len(a.get("/api/knowledge").json()["items"]) == 1

    def test_search_drops_other_business_chunks(self, kb_app, pipeline):
        with TestClient(kb_app) as a, TestClient(kb_app) as b:
            sign_up(a, "a@example.com", "Acme")
            sign_up(b, "b@example.com", "Bobs")
            item = add_text(a, title="Acme secret").json()
            # Even if retrieval wrongly returned another business's chunk, the admin drops it.
            pipeline.chunks = [kb.RetrievedChunk(item["id"], "secret", 0.5)]
            assert b.post("/api/knowledge/search", json={"question": "q"}).json() == {"results": []}
            assert (
                len(a.post("/api/knowledge/search", json={"question": "q"}).json()["results"]) == 1
            )


class TestAcceptance:
    """Paste long text, see it pending, then ready with its chunk count, then delete it."""

    def test_paste_long_text_until_ready(self, kb_app, kb_client, pipeline):
        sign_up(kb_client)
        text = "Our returns policy. " * (LIMIT // 20)
        assert len(text) == LIMIT
        resp = kb_client.post("/knowledge", data={"type": "text", "title": "Returns", "text": text})
        assert resp.status_code == 303
        [item] = kb_client.get("/api/knowledge").json()["items"]
        assert item["status"] == "pending"
        assert len(pipeline.submitted) == 1  # one item, split into chunks by the pipeline
        FakeKnowledgePipeline.finish(kb_app, item["id"], "ready", chunk_count=250)
        rows = kb_client.get("/knowledge/_rows").text
        assert ">Ready<" in rows and ">250<" in rows
        assert kb_client.post(f"/knowledge/{item['id']}/delete").status_code == 303
        assert pipeline.removed == [item["id"]]
