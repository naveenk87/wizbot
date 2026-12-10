"""Tests for the Ask page and POST /api/ask (WIZ-34).

Purpose:
    Checks the page and API side of WIZ-34: login required, the page's parts (question box,
    collapsed settings, loading state, answer, Sources panel, footer with model, time and
    ratings, history), each status's own message, asking without JavaScript (post, log,
    redirect to /ask?q=<id>), reopening a logged question without calling the model, ratings,
    validation of the question and settings, business separation of the history, the nav and
    "Try Ask" links, and that the new styles only use theme variables.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). The model is a FakeOllama
    behind the real registry (or a FakeLLM swapped in), and the retriever is the fake pipeline.

Contents:
    Fixtures (pipeline, ollama, ask_app, client), helpers, and test classes per concern.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from tests.conftest import OLLAMA_MODELS_CONFIG, make_settings
from tests.fake_knowledge_pipeline import FakeKnowledgePipeline
from tests.fake_ollama import FakeOllama
from tests.test_answering import FakeLLM
from tests.test_knowledge import add_text, sign_up
from wizbot_admin import answering as ans
from wizbot_admin import knowledge as kb
from wizbot_admin.ai import LLMError, load_registry
from wizbot_admin.main import create_app
from wizbot_admin.models import KnowledgeQuestion
from wizbot_admin.templating import BASE_DIR


@pytest.fixture
def pipeline():
    """A fake retriever."""
    return FakeKnowledgePipeline()


@pytest.fixture
def ollama():
    """A fake Ollama that answers every chat with a cited sentence."""
    return FakeOllama(reply="We open at 9am on Saturdays [1].")


@pytest.fixture
def ask_app(pipeline, ollama):
    """An app with the fake retriever and the real registry on the fake Ollama."""
    settings = make_settings(models_config=OLLAMA_MODELS_CONFIG)
    app = create_app(settings, knowledge=pipeline)
    app.state.models = load_registry(settings, transport=ollama.transport)
    return app


@pytest.fixture
def client(ask_app):
    """A signed-in TestClient (not following redirects)."""
    with TestClient(ask_app, follow_redirects=False) as c:
        sign_up(c)
        yield c


def with_chunk(client, pipeline, score=0.9, text="We open at 9am on Saturdays."):
    """Add an item and make the retriever return one chunk of it."""
    item = add_text(client, "We open at 9am.", title="Opening hours").json()["id"]
    pipeline.chunks = [kb.RetrievedChunk(item, text, score, heading="Hours", chunk_id=3)]
    return item


def use_llm(app, llm):
    """Swap the registry's model for `llm` for every task."""

    class Registry:
        def tasks(self, kind):
            return ["answer", "chat_reply"]

        def llm(self, task):
            return llm

    app.state.models = Registry()


def post_ask(client, question="When do you open on Saturday?", **fields):
    """POST /ask from the form."""
    return client.post("/ask", data={"question": question, **fields})


class TestAuth:
    """Every Ask route needs a signed-in admin."""

    @pytest.mark.parametrize(
        "method,path", [("get", "/ask"), ("post", "/ask"), ("post", "/ask/x/rating")]
    )
    def test_pages_need_login(self, ask_app, method, path):
        with TestClient(ask_app, follow_redirects=False) as c:
            resp = getattr(c, method)(path)
        assert resp.status_code == 303 and resp.headers["location"].startswith("/login")

    def test_api_needs_login(self, ask_app):
        with TestClient(ask_app) as c:
            assert c.post("/api/ask", json={"question": "hi"}).status_code == 401

    def test_cross_site_post_is_blocked(self, client):
        resp = client.post(
            "/ask", data={"question": "x"}, headers={"Origin": "https://evil.example"}
        )
        assert resp.status_code == 403


class TestPage:
    """The page parts: question box, settings, answer, sources, footer, history."""

    def test_empty_page_parts(self, client):
        html = client.get("/ask").text
        assert '<h1 id="ask-heading">Ask</h1>' in html
        assert 'name="question"' in html and ">Ask</button>" in html
        assert '<details class="ask-settings" >' in html  # collapsed by default
        assert 'name="top_k"' in html and 'value="5"' in html
        assert 'name="min_score"' in html and 'value="0.5"' in html
        assert '<option value="answer" selected>answer</option>' in html
        assert "Thinking..." in html and "data-ask-thinking hidden" in html
        assert "Ask a question to see WizBot's answer here." in html
        assert "Questions you ask show here." in html
        assert "/static/ask.js" in html

    def test_settings_defaults_come_from_settings(self, pipeline, ollama):
        settings = make_settings(answer_top_k=3, answer_min_score=0.35)
        app = create_app(settings, knowledge=pipeline)
        with TestClient(app) as c:
            sign_up(c)
            html = c.get("/ask").text
        assert 'name="top_k" type="number" min="1" max="10" step="1" value="3"' in html
        assert 'value="0.35"' in html

    def test_answer_sources_footer_and_history(self, client, pipeline, ollama):
        with_chunk(client, pipeline)
        resp = post_ask(client)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert re.fullmatch(r"/ask\?q=[0-9a-f-]{36}", location)
        html = client.get(location).text
        assert '<div class="ask-answer-text">We open at 9am on Saturdays [1].</div>' in html
        assert "Sources" in html and "[1]</span>" in html and "Opening hours" in html
        assert "· Hours" in html and "score 0.90" in html
        assert '<li class="is-cited">' in html and "Cited" in html
        assert "qwen3:4b-instruct" in html and " ms</span>" in html
        assert "Was this a good answer?" in html
        assert html.count('class="ask-rate"') == 2
        assert 'aria-current="page"' in html and "When do you open on Saturday?" in html
        assert len(ollama.chat_requests) == 1

    def test_reopening_does_not_call_the_model(self, client, pipeline, ollama):
        with_chunk(client, pipeline)
        location = post_ask(client).headers["location"]
        for _ in range(3):
            assert "We open at 9am" in client.get(location).text
        assert len(ollama.chat_requests) == 1

    def test_long_chunks_expand(self, client, pipeline):
        long_text = "Fresh bread daily. " * 40
        with_chunk(client, pipeline, text=long_text)
        html = client.get(post_ask(client).headers["location"]).text
        assert '<details class="ask-source-text">' in html
        assert "…</summary>" in html

    def test_settings_open_when_changed_and_are_kept(self, client, pipeline):
        with_chunk(client, pipeline)
        location = post_ask(client, top_k="3", min_score="0.2").headers["location"]
        html = client.get(location).text
        assert '<details class="ask-settings" open>' in html
        assert 'step="1" value="3"' in html and 'value="0.2"' in html
        row = client.app.state.session_factory().get(KnowledgeQuestion, location.split("=")[1])
        assert (row.top_k, row.min_score) == (3, 0.2)

    def test_unknown_question_id_is_404(self, client):
        resp = client.get("/ask?q=nope")
        assert resp.status_code == 404 and "isn&#39;t in your history" in resp.text

    def test_history_shows_status_and_rating(self, client, pipeline):
        with_chunk(client, pipeline)
        qid = post_ask(client).headers["location"].split("=")[1]
        client.post(f"/ask/{qid}/rating", data={"rating": "down"})
        html = client.get("/ask").text
        assert "chip-ask-answered" in html and "Rated bad" in html


class TestStatuses:
    """Each status gets its own clear message, never an error page."""

    def page_for(self, client, **fields):
        return client.get(post_ask(client, **fields).headers["location"]).text

    def test_nothing_relevant(self, client, pipeline, ollama):
        with_chunk(client, pipeline, score=0.2)
        html = self.page_for(client)
        assert "Nothing relevant found" in html and "didn&#39;t ask the model" in html
        assert "The closest chunk scored 0.20; the minimum is 0.50." in html
        assert ollama.chat_requests == []

    def test_no_answer(self, client, pipeline, ollama):
        ollama.reply = "I don't know."
        with_chunk(client, pipeline)
        html = self.page_for(client)
        assert "WizBot doesn&#39;t know" in html and "Sources" in html

    def test_timeout(self, client, pipeline):
        use_llm(client.app, FakeLLM(delay=1.5))
        client.app.state.settings = make_settings(answer_timeout_seconds=1)
        with_chunk(client, pipeline)
        resp = post_ask(client)
        assert resp.status_code == 303
        html = client.get(resp.headers["location"]).text
        assert "That took too long" in html and "ask-status-timeout" in html

    def test_llm_error(self, client, pipeline):
        use_llm(client.app, FakeLLM(error=LLMError("boom")))
        with_chunk(client, pipeline)
        html = self.page_for(client)
        assert "Answers aren&#39;t available" in html and "boom" not in html

    def test_ollama_down_is_friendly(self, client, pipeline, ollama):
        ollama.connect_error = True
        with_chunk(client, pipeline)
        resp = post_ask(client)
        assert resp.status_code == 303
        assert "Answers aren&#39;t available" in client.get(resp.headers["location"]).text

    def test_search_unavailable(self, client, pipeline):
        pipeline.search_unavailable = True
        html = self.page_for(client)
        assert "Answers aren&#39;t available" in html


class TestValidation:
    """Mistakes in the question or settings are shown on the form."""

    @pytest.mark.parametrize(
        "fields,field,message",
        [
            ({"question": "  "}, "question", "Type a question to ask."),
            ({"question": "x" * 1001}, "question", "1000 characters or fewer"),
            ({"top_k": "11"}, "top_k", "from 1 to 10"),
            ({"top_k": "two"}, "top_k", "from 1 to 10"),
            ({"min_score": "1.5"}, "min_score", "from 0 to 1"),
            ({"min_score": "high"}, "min_score", "from 0 to 1"),
            ({"model_task": "nope"}, "model_task", "listed model tasks"),
        ],
    )
    def test_form_errors(self, client, ollama, fields, field, message):
        data = {"question": "When?", **fields}
        resp = client.post("/ask", data=data)
        assert resp.status_code == 422
        assert message in resp.text.replace("&#39;", "'")
        assert f'id="ask-{field.replace("_", "-")}-error"' in resp.text
        assert ollama.chat_requests == []
        if field != "question":
            assert '<details class="ask-settings" open>' in resp.text

    def test_api_errors(self, client):
        assert client.post("/api/ask", content=b"nope").status_code == 422
        assert client.post("/api/ask", json=["x"]).status_code == 422
        resp = client.post("/api/ask", json={"question": "", "top_k": 3})
        assert resp.status_code == 422 and resp.json()["field"] == "question"


class TestApi:
    """POST /api/ask returns the whole answer as JSON and logs it."""

    def test_whole_answer_in_one_response(self, client, pipeline, ollama):
        item = with_chunk(client, pipeline)
        resp = client.post("/api/ask", json={"question": "When do you open?", "top_k": "2"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/json")
        body = resp.json()
        assert body["status"] == "answered" and body["answer"] == "We open at 9am on Saturdays [1]."
        assert body["model"] == "qwen3:4b-instruct" and body["model_task"] == "answer"
        assert body["top_k"] == 2 and body["min_score"] == 0.5
        assert body["sources"][0]["item_id"] == item and body["sources"][0]["cited"] is True
        assert body["sources"][0]["chunk_id"] == 3
        row = client.app.state.session_factory().get(KnowledgeQuestion, body["id"])
        assert row.source == "admin" and row.admin_user_id is not None
        assert row.answer == body["answer"]

    def test_status_comes_back_with_200(self, client, pipeline):
        body = client.post("/api/ask", json={"question": "Anything?"}).json()
        assert body["status"] == "nothing_relevant" and body["message"]


class TestRating:
    """Thumbs up or down are saved to the log."""

    def test_rate_redirects_and_saves(self, client, pipeline):
        with_chunk(client, pipeline)
        qid = post_ask(client).headers["location"].split("=")[1]
        resp = client.post(f"/ask/{qid}/rating", data={"rating": "up"})
        assert resp.status_code == 303 and resp.headers["location"] == f"/ask?q={qid}"
        html = " ".join(client.get(f"/ask?q={qid}").text.split())
        assert 'value="" aria-pressed="true" data-rating="up"' in html  # pressing again clears it
        assert 'value="down" aria-pressed="false" data-rating="down"' in html

    def test_rate_json_and_clear(self, client, pipeline):
        with_chunk(client, pipeline)
        qid = post_ask(client).headers["location"].split("=")[1]
        headers = {"Accept": "application/json"}
        resp = client.post(f"/ask/{qid}/rating", data={"rating": "down"}, headers=headers)
        assert resp.json() == {"id": qid, "rating": "down"}
        resp = client.post(f"/ask/{qid}/rating", data={"rating": ""}, headers=headers)
        assert resp.json()["rating"] is None

    def test_bad_rating(self, client, pipeline):
        with_chunk(client, pipeline)
        qid = post_ask(client).headers["location"].split("=")[1]
        assert client.post(f"/ask/{qid}/rating", data={"rating": "meh"}).status_code == 422

    def test_unknown_question(self, client):
        headers = {"Accept": "application/json"}
        assert (
            client.post("/ask/nope/rating", data={"rating": "up"}, headers=headers).status_code
            == 404
        )
        resp = client.post("/ask/nope/rating", data={"rating": "up"})
        assert resp.headers["location"] == "/ask?missing=1"


class TestBusinesses:
    """One business can't see or rate another's questions."""

    def test_history_and_questions_are_per_business(self, ask_app, pipeline):
        with (
            TestClient(ask_app, follow_redirects=False) as a,
            TestClient(ask_app, follow_redirects=False) as b,
        ):
            sign_up(a, "a@example.com", "Alpha")
            sign_up(b, "b@example.com", "Beta")
            with_chunk(a, pipeline)
            qid = post_ask(a, "Alpha's secret question").headers["location"].split("=")[1]
            assert "Alpha&#39;s secret question" not in b.get("/ask").text
            assert b.get(f"/ask?q={qid}").status_code == 404
            headers = {"Accept": "application/json"}
            assert (
                b.post(f"/ask/{qid}/rating", data={"rating": "up"}, headers=headers).status_code
                == 404
            )


class TestLinks:
    """The dashboard and Try a question card link to Ask."""

    def test_dashboard_links_to_ask(self, client):
        assert '<a class="todo-title" href="/ask">Ask</a>' in client.get("/").text

    def test_try_a_question_links_to_ask(self, client):
        html = client.get("/knowledge").text
        assert 'Want a written answer? <a href="/ask">Try Ask</a>' in html

    def test_ask_links_back(self, client):
        html = client.get("/ask").text
        assert '<a href="/">Dashboard</a>' in html and '<a href="/knowledge">Knowledge</a>' in html


class TestStyles:
    """The Ask styles only use theme variables."""

    CSS = (BASE_DIR / "static" / "admin.css").read_text()

    def ask_rules(self):
        return self.CSS.split("/* Ask page (WIZ-34)", 1)[1]

    def test_no_hex_colours(self):
        assert re.findall(r"#[0-9a-fA-F]{3,8}\b", self.ask_rules()) == []

    def test_colours_use_theme_variables(self):
        for decl in re.findall(
            r"(?:^|[;{\s])(color|background|border-color)\s*:\s*([^;}]+)", self.ask_rules()
        ):
            assert "var(--" in decl[1] or decl[1].strip() in {"none", "transparent", "inherit"}, (
                decl
            )

    def test_history_moves_below_on_narrow_screens(self):
        assert "@media (max-width: 900px)" in self.ask_rules()
        assert ".ask { grid-template-columns: minmax(0, 1fr)" in self.ask_rules()


def test_answer_json_round_trip():
    """Answer.to_json carries what the page script and later tools need."""
    answer = ans.Answer(status="timeout", question="q", top_k=2, min_score=0.4)
    data = answer.to_json()
    assert data["status"] == "timeout" and data["message"] == ans.MESSAGES["timeout"]
    assert set(data) >= {"answer", "sources", "model", "duration_ms", "best_score"}
