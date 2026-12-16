"""Tests for the LLM call log (WIZ-41): capture in the model wrapper, coverage, pages, privacy.

Purpose:
    Checks that every chat model call is recorded once at the wrapper (ai/llm.py) with the
    exact messages, raw reply, tokens, model, task, duration and status; that the caller's
    context reaches the row through invoke_with_timeout's worker thread; that a timeout is
    recorded at once and becomes "late" when the model answers; that the Ask page,
    auto-replies and both summary refreshes produce rows with the right source, task and
    business; and that the /llm-log pages and /api/llm-calls are restricted, business-scoped,
    filtered, totalled, purged after retention and never leak prompt text into app logs.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). No real model: the real
    LangChain clients run on tests/fake_ollama.py and tests/fake_anthropic.py, or the wrapper
    wraps ScriptedChat, a LangChain chat model defined here.

Contents:
    ScriptedChat, LCRegistry, recorder_for(...): helpers. test_* functions and Test* classes.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tests.conftest import make_settings
from tests.fake_anthropic import TEST_KEY, FakeAnthropic
from tests.fake_conversations_api import FakeConversationsApi
from tests.fake_knowledge_pipeline import FakeKnowledgePipeline
from tests.fake_ollama import FakeOllama
from tests.test_knowledge import add_text, sign_up
from wizbot_admin import knowledge as kb
from wizbot_admin.ai import LLMError, load_registry
from wizbot_admin.ai.call_log import capture, llm_call_context
from wizbot_admin.ai.llm import LangChainChatModel, safe_params
from wizbot_admin.config import parse_prices
from wizbot_admin.ai.registry import ModelConfigError
from wizbot_admin.db import make_engine
from wizbot_admin.llm_log import (
    LLMCallRecorder,
    estimate_cost,
    highlight_tags,
    purge_old_calls,
)
from wizbot_admin.main import create_app
from wizbot_admin.models import Base, KnowledgeQuestion, LLMCall
from wizbot_admin.prompting import invoke_with_timeout

KEY = "internal-test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
SECRET_QUESTION = "Is the zebra-violet suite step-free for my wheelchair?"


class ScriptedChat(BaseChatModel):
    """A LangChain chat model with a fixed reply, token usage, and an optional delay or failure."""

    reply: str = "Yes, it has step-free access [1]."
    delay: float = 0.0
    fail: bool = False
    served_model: str = "claude-haiku-5-5-20261015"

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("upstream exploded")
        message = AIMessage(
            content=self.reply,
            usage_metadata={
                "input_tokens": 300,
                "output_tokens": 20,
                "total_tokens": 320,
                "input_token_details": {"cache_read": 5},
            },
            response_metadata={"model": self.served_model, "stop_reason": "end_turn"},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


class LCRegistry:
    """A registry of wrapped ScriptedChat models (one per task) that record to `recorder`."""

    def __init__(self, recorder, **chats: ScriptedChat) -> None:
        self.recorder = recorder
        self.models = {
            task: LangChainChatModel(
                chats.get(task) or ScriptedChat(),
                "claude-haiku-5-5",
                provider="anthropic",
                params={"max_tokens": 1024, "api_key": TEST_KEY},
                task=task,
                recorder=recorder,
            )
            for task in ("answer", "chat_reply", "summarise")
        }

    def tasks(self, kind):
        return list(self.models)

    def llm(self, task):
        if task not in self.models:  # like the real registry (WIZ-75 asks for "extract")
            raise ModelConfigError(f"no model for {task}")
        return self.models[task]

    def close(self):
        pass


def recorder_for(**overrides):
    """A recorder on a fresh in-memory database; returns (recorder, session factory)."""
    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    settings = make_settings(llm_prices=(("anthropic:claude-haiku-5-5", 0.10, 0.50),), **overrides)
    return LLMCallRecorder(factory, settings), factory


def rows(factory) -> list[LLMCall]:
    with factory() as db:
        return list(db.scalars(select(LLMCall).order_by(LLMCall.created_at)))


def full(factory, call_id: str) -> LLMCall:
    with factory() as db:
        row = db.get(LLMCall, call_id)
        _ = row.request_messages, row.response_text  # load the deferred columns
        return row


def wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# ----- Capture in the wrapper -----


class TestWrapper:
    """invoke() and stream() record one row each, whatever the provider."""

    def test_ollama_invoke_writes_one_row(self):
        recorder, factory = recorder_for()
        fake = FakeOllama(reply="<think>hmm</think>We open at 7am.")
        registry = load_registry(make_settings(), transport=fake.transport)
        registry.use_call_log(recorder)
        llm = registry.llm("answer")
        assert llm.invoke([("system", "Be brief."), ("human", "When do you open?")]) == (
            "<think>hmm</think>We open at 7am."
        )
        [row] = rows(factory)
        row = full(factory, row.id)
        assert row.provider == "ollama" and row.model == "qwen3:4b-instruct"
        assert row.model_task == "answer" and row.status == "ok"
        assert row.request_messages == [
            {"role": "system", "content": "Be brief."},
            {"role": "human", "content": "When do you open?"},
        ]
        assert row.response_text == "<think>hmm</think>We open at 7am."  # raw, think kept
        assert (row.input_tokens, row.output_tokens, row.total_tokens) == (42, 7, 49)
        assert row.stop_reason == "stop"
        assert row.estimated_cost_usd == 0.0
        assert row.duration_ms is not None and row.duration_ms >= 0
        assert row.request_params["temperature"] == 0.1
        assert row.preview == "When do you open?"

    def test_anthropic_invoke_records_usage_cost_and_no_key(self):
        recorder, factory = recorder_for()
        fake = FakeAnthropic(reply="Checkout is at 11am [1].")
        settings = make_settings(
            model_overrides=(
                ("MODEL_EMBEDDING_KNOWLEDGE", "none"),
                ("MODEL_LLM_ANSWER", "anthropic:claude-haiku-5-5"),
            ),
            anthropic_api_key=TEST_KEY,
        )
        registry = load_registry(settings, anthropic_transport=fake.transport)
        registry.use_call_log(recorder)
        assert registry.llm("answer").invoke("When is checkout?") == "Checkout is at 11am [1]."
        [row] = rows(factory)
        row = full(factory, row.id)
        assert (row.provider, row.model, row.status) == ("anthropic", "claude-haiku-5-5", "ok")
        assert (row.input_tokens, row.output_tokens) == (120, 12)
        assert row.stop_reason == "end_turn"
        assert row.estimated_cost_usd == pytest.approx((120 * 0.10 + 12 * 0.50) / 1e6)
        assert row.request_params["max_tokens"] == 2048
        dumped = json.dumps(
            {"params": row.request_params, "messages": row.request_messages, "error": row.error}
        )
        assert TEST_KEY not in dumped and "x-api-key" not in dumped.lower()

    def test_stream_records_once_after_the_last_chunk(self):
        recorder, factory = recorder_for()
        fake = FakeOllama(reply="We open at seven.")
        registry = load_registry(make_settings(), transport=fake.transport)
        registry.use_call_log(recorder)
        pieces = registry.llm("chat_reply").stream("When?")
        first = next(pieces)
        assert rows(factory) == []
        assert first + "".join(pieces) == "We open at seven."
        [row] = rows(factory)
        assert full(factory, row.id).response_text == "We open at seven."
        assert row.status == "ok" and row.model_task == "chat_reply"

    def test_anthropic_max_tokens_stop_is_flagged(self):
        recorder, factory = recorder_for()
        fake = FakeAnthropic(reply="Our rooms are: the Sea View suite, which")
        fake.stop_reason = "max_tokens"
        settings = make_settings(
            model_overrides=(
                ("MODEL_EMBEDDING_KNOWLEDGE", "none"),
                ("MODEL_LLM_ANSWER", "anthropic:claude-haiku-5-5"),
            ),
            anthropic_api_key=TEST_KEY,
        )
        registry = load_registry(settings, anthropic_transport=fake.transport)
        registry.use_call_log(recorder)
        # The caller still gets the partial reply; only the log marks it.
        assert registry.llm("answer").invoke("Rooms?").endswith("which")
        [row] = rows(factory)
        assert (row.status, row.stop_reason) == ("max_tokens", "max_tokens")
        assert row.error is None

    def test_ollama_length_stop_is_flagged_on_invoke_and_stream(self):
        recorder, factory = recorder_for()
        fake = FakeOllama(reply="We open at seven and")
        fake.done_reason = "length"
        registry = load_registry(make_settings(), transport=fake.transport)
        registry.use_call_log(recorder)
        registry.llm("answer").invoke("When?")
        "".join(registry.llm("chat_reply").stream("When?"))
        assert [(r.status, r.stop_reason) for r in rows(factory)] == [
            ("max_tokens", "length"),
            ("max_tokens", "length"),
        ]

    def test_provider_error_is_recorded_and_still_raised(self):
        recorder, factory = recorder_for()
        fake = FakeAnthropic()
        fake.fail_status = 500
        settings = make_settings(
            model_overrides=(
                ("MODEL_EMBEDDING_KNOWLEDGE", "none"),
                ("MODEL_LLM_ANSWER", "anthropic:claude-haiku-5-5"),
            ),
            anthropic_api_key=TEST_KEY,
        )
        registry = load_registry(settings, anthropic_transport=fake.transport)
        registry.use_call_log(recorder)
        with pytest.raises(LLMError, match="500"):
            registry.llm("answer").invoke("hi")
        [row] = rows(factory)
        assert row.status == "error" and "500" in row.error and TEST_KEY not in row.error

    def test_a_failing_recorder_never_breaks_the_reply(self, caplog):
        class Broken:
            enabled = True

            def record(self, call):
                raise RuntimeError("database is down: " + call.request_messages[0]["content"])

            def mark_timeout(self, call, elapsed_ms):
                raise RuntimeError("down")

        llm = LangChainChatModel(ScriptedChat(), "m", provider="anthropic", recorder=Broken())
        with caplog.at_level(logging.WARNING):
            assert llm.invoke(SECRET_QUESTION).startswith("Yes")
        assert "could not record" in caplog.text
        assert SECRET_QUESTION not in caplog.text and "zebra" not in caplog.text

    def test_safe_params_drop_keys_headers_and_clients(self):
        params = safe_params(
            {
                "max_tokens": 10,
                "api_key": "k",
                "anthropic_api_key": "k",
                "default_headers": {"x": "y"},
                "base_url": "https://user:pw@example.com",
                "http_client": object(),
                "temperature": 0.2,
            }
        )
        assert params == {"max_tokens": 10, "temperature": 0.2}

    def test_disabled_records_nothing(self):
        recorder, factory = recorder_for(llm_call_log_enabled=False)
        LangChainChatModel(ScriptedChat(), "m", recorder=recorder).invoke("hi")
        assert rows(factory) == []

    def test_metadata_only_without_text(self):
        recorder, factory = recorder_for(llm_call_log_store_text=False)
        LangChainChatModel(ScriptedChat(), "m", recorder=recorder).invoke(SECRET_QUESTION)
        [row] = rows(factory)
        row = full(factory, row.id)
        assert row.request_messages is None and row.response_text is None and row.preview is None
        assert row.input_tokens == 300 and row.request_chars == len(SECRET_QUESTION)
        assert row.text_stored is False

    def test_text_is_cut_at_max_chars(self):
        recorder, factory = recorder_for(llm_call_log_max_chars=50)
        chat = ScriptedChat(reply="r" * 120)
        LangChainChatModel(chat, "m", recorder=recorder).invoke("q" * 80)
        [row] = rows(factory)
        row = full(factory, row.id)
        assert row.request_messages[0]["content"].startswith("q" * 50 + "\n…[cut short: 30 more")
        assert row.response_text.startswith("r" * 50 + "\n…[cut short: 70 more")
        assert row.text_truncated and row.request_chars == 80 and row.response_chars == 120

    def test_served_model_is_kept_when_it_differs(self):
        recorder, factory = recorder_for()
        LangChainChatModel(ScriptedChat(), "claude-haiku-5-5", recorder=recorder).invoke("x")
        [row] = rows(factory)
        assert row.response_model == "claude-haiku-5-5-20261015"
        assert row.cache_read_tokens == 5


# ----- Context, timeouts and late replies -----


class TestContext:
    """llm_call_context reaches the row through the worker thread; timeouts become late."""

    def test_context_crosses_the_thread_pool(self):
        recorder, factory = recorder_for()
        llm = LangChainChatModel(ScriptedChat(), "m", recorder=recorder, task="answer")
        with llm_call_context(business_id="biz-1", source="auto_reply", stage="booked"):
            with llm_call_context(conversation_id="conv-9"):
                invoke_with_timeout(llm, [("human", "hi")], 5)
        [row] = rows(factory)
        assert (row.business_id, row.source, row.stage, row.conversation_id) == (
            "biz-1",
            "auto_reply",
            "booked",
            "conv-9",
        )
        assert row.request_params["caller_timeout"] == 5

    def test_timeout_then_late_updates_the_same_row(self):
        recorder, factory = recorder_for()
        llm = LangChainChatModel(ScriptedChat(delay=0.6), "m", recorder=recorder)
        with capture() as cap, pytest.raises(TimeoutError):
            invoke_with_timeout(llm, [("human", "slow?")], 0.1)
        [row] = rows(factory)
        assert row.status == "timeout" and row.id == cap.last_id
        assert 80 <= row.duration_ms < 600
        assert full(factory, row.id).response_text is None
        assert wait_for(lambda: rows(factory)[0].status == "late")
        [row] = rows(factory)
        row = full(factory, row.id)
        assert row.response_text.startswith("Yes") and row.input_tokens == 300
        assert row.duration_ms >= 600


# ----- Coverage: every caller produces a row -----


@pytest.fixture
def api():
    return FakeConversationsApi()


@pytest.fixture
def pipeline():
    return FakeKnowledgePipeline()


def build(api, pipeline, **settings):
    app = create_app(
        make_settings(admin_internal_keys=(KEY,), **settings),
        conversations=api.client(),
        knowledge=pipeline,
    )
    app.state.models = LCRegistry(
        app.state.models.recorder,
        summarise=ScriptedChat(reply='{"name": "Ana", "party": {"adults": 2}}'),
    )
    return app


@pytest.fixture
def client(api, pipeline):
    with TestClient(build(api, pipeline), follow_redirects=False) as c:
        c.business_id = sign_up(c)
        item = add_text(c, "Step-free ground floor suite.", title="Access").json()["id"]
        pipeline.chunks = [kb.RetrievedChunk(item, "Step-free ground floor suite.", 0.9)]
        yield c


def db_rows(client) -> list[LLMCall]:
    return rows(client.app.state.session_factory)


class TestCoverage:
    """Ask, auto-replies and both summary refreshes each write a row with their context."""

    def test_ask_page_row_links_to_its_question(self, client):
        resp = client.post("/api/ask", json={"question": SECRET_QUESTION})
        assert resp.status_code == 200, resp.text
        [row] = db_rows(client)
        assert (row.source, row.model_task, row.business_id) == (
            "ask",
            "answer",
            client.business_id,
        )
        assert row.knowledge_question_id
        with client.app.state.session_factory() as db:
            question = db.get(KnowledgeQuestion, row.knowledge_question_id)
        assert question.llm_call_id == row.id
        detail = full(client.app.state.session_factory, row.id)
        assert detail.request_messages[0]["role"] == "system"
        assert SECRET_QUESTION in detail.request_messages[-1]["content"]
        assert "<chunk" in detail.request_messages[-1]["content"]

    def test_nothing_relevant_writes_no_row(self, client, pipeline):
        pipeline.chunks = [kb.RetrievedChunk("x", "Unrelated.", 0.1)]
        assert client.post("/api/ask", json={"question": "Pets?"}).json()["status"] == (
            "nothing_relevant"
        )
        assert db_rows(client) == []

    def test_auto_reply_row_has_chat_context_and_full_prompt(self, client):
        conversation_id, contact_id = str(uuid.uuid4()), str(uuid.uuid4())
        body = {
            "business_id": "default",
            "conversation_id": conversation_id,
            "contact_id": contact_id,
            "question": SECRET_QUESTION,
            "history": [
                {"role": "customer", "text": "We arrive on the 12th", "at": None},
                {"role": "business", "text": "Lovely, welcome!", "at": None},
            ],
            "stage": "booked",
            "customer": {"data": {"name": "Ana Quokka"}},
        }
        resp = client.post("/internal/replies", json=body, headers=AUTH)
        assert resp.status_code == 200, resp.text
        # WIZ-75: every reply is read once for guest details (the extract call) before answering.
        extract, row = db_rows(client)
        assert extract.source == "availability" and extract.conversation_id == conversation_id
        assert (row.source, row.model_task, row.stage) == ("auto_reply", "chat_reply", "booked")
        assert (row.conversation_id, row.contact_id) == (conversation_id, contact_id)
        assert row.business_id == client.business_id
        assert row.knowledge_question_id == resp.json()["question_id"]
        sent = json.dumps(full(client.app.state.session_factory, row.id).request_messages)
        # The scripted extract read the name "Ana", which replaces the summary's name.
        assert "<guest_details>" in sent and "Name: Ana" in sent and "Ana Quokka" not in sent
        assert "We arrive on the 12th" in sent

    def test_post_reply_summary_refresh_row(self, client, api):
        cid = api.add_contact("default", "447700900001", "Ana")
        api.add_message(cid, "We are two adults arriving 12 March")
        contact_id = api.contact_id(cid)
        resp = client.post(
            f"/internal/contacts/{contact_id}/summary/refresh",
            json={"business_id": "default", "conversation_id": cid},
            headers=AUTH,
        )
        assert resp.status_code == 202
        [row] = db_rows(client)
        assert (row.source, row.model_task) == ("summary_refresh", "summarise")
        assert (row.business_id, row.conversation_id, row.contact_id) == (
            client.business_id,
            cid,
            contact_id,
        )

    def test_chats_refresh_button_row(self, client, api):
        cid = api.add_contact("default", "447700900002", "Bo")
        api.add_message(cid, "Two of us, from Leeds")
        assert client.post(f"/chats/{cid}/summary/refresh").status_code == 303
        [row] = db_rows(client)
        assert (row.source, row.model_task, row.conversation_id) == ("summary", "summarise", cid)
        assert row.business_id == client.business_id and row.admin_user_id

    def test_no_prompt_text_in_application_logs(self, client, api, caplog):
        with caplog.at_level(logging.DEBUG):
            client.post("/api/ask", json={"question": SECRET_QUESTION})
            client.post(
                "/internal/replies",
                json={
                    "business_id": "default",
                    "conversation_id": str(uuid.uuid4()),
                    "question": SECRET_QUESTION,
                    "customer": {"data": {"name": "Ana Quokka"}},
                },
                headers=AUTH,
            )
            client.get("/llm-log")
            client.get(f"/llm-log/{db_rows(client)[0].id}")
        assert len(db_rows(client)) == 3  # ask + the reply's extract and answer (WIZ-75)
        assert "zebra" not in caplog.text and "Quokka" not in caplog.text


# ----- Pages and API -----


def seed(factory, **values: Any) -> str:
    """Insert one call row directly; returns its id."""
    defaults: dict[str, Any] = dict(
        provider="anthropic",
        model="claude-haiku-5-5",
        model_task="answer",
        source="ask",
        status="ok",
        duration_ms=1200,
        input_tokens=300,
        output_tokens=20,
        estimated_cost_usd=0.00004,
        request_messages=[
            {"role": "system", "content": "You answer from <chunk> blocks only."},
            {"role": "human", "content": '<chunk n="1">Pool open 9-5.</chunk>\nPool hours?'},
        ],
        response_text="9 to 5 [1].",
        preview="Pool hours?",
        request_chars=80,
        response_chars=11,
        request_params={"max_tokens": 1024},
    )
    defaults.update(values)
    row = LLMCall(**defaults)
    with factory() as db:
        db.add(row)
        db.commit()
        return row.id


@pytest.fixture
def web(api, pipeline):
    """A signed-in client plus a second business, with no calls yet."""
    with TestClient(build(api, pipeline), follow_redirects=False) as c:
        c.business_id = sign_up(c)
        yield c


def other_business(app) -> str:
    with TestClient(app) as other:
        return sign_up(other, email="other@example.com", business="Other Inn")


class TestPages:
    """List, filters, totals, detail, JSON, access and scoping."""

    def test_list_shows_rows_and_totals(self, web):
        f = web.app.state.session_factory
        seed(f, business_id=web.business_id, source="ask", duration_ms=1000)
        seed(
            f,
            business_id=web.business_id,
            source="auto_reply",
            model_task="chat_reply",
            status="timeout",
            duration_ms=30000,
            conversation_id="conv-1",
        )
        seed(
            f,
            business_id=web.business_id,
            source="summary",
            model_task="summarise",
            status="error",
            error="boom",
            duration_ms=200,
        )
        page = web.get("/llm-log")
        assert page.status_code == 200
        assert "Pool hours?" in page.text and "Auto-reply" in page.text
        data = web.get("/api/llm-calls").json()
        assert data["total"] == 3
        assert data["totals"]["errors"] == 1 and data["totals"]["timeouts"] == 1
        assert data["totals"]["input_tokens"] == 900 and data["totals"]["p50_ms"] == 1000
        assert data["totals"]["p95_ms"] == 30000
        assert all("request_messages" not in item for item in data["items"])

    def test_filters(self, web):
        f = web.app.state.session_factory
        seed(f, business_id=web.business_id, source="ask", duration_ms=500)
        seed(
            f,
            business_id=web.business_id,
            source="auto_reply",
            model_task="chat_reply",
            duration_ms=9000,
            conversation_id="conv-7",
            status="late",
        )

        def count(q):
            return web.get(f"/api/llm-calls?{q}").json()["total"]

        assert count("source=auto_reply") == 1
        assert count("task=chat_reply") == 1
        assert count("status=late") == 1
        assert count("status=max_tokens") == 0
        assert count("slow=5") == 1
        assert count("conversation=conv-7") == 1
        assert count("model=claude-haiku-5-5") == 2
        today = datetime.now(UTC).date()
        assert count(f"from={today}&to={today}") == 2
        assert count(f"to={today - timedelta(days=2)}") == 0
        assert web.get("/api/llm-calls?status=weird").status_code == 422

    def test_max_tokens_rows_are_shown_counted_and_filtered(self, web):
        f = web.app.state.session_factory
        seed(f, business_id=web.business_id)
        call_id = seed(
            f,
            business_id=web.business_id,
            status="max_tokens",
            stop_reason="max_tokens",
            response_text="The Sea View suite has",
        )
        data = web.get("/api/llm-calls").json()
        assert data["totals"]["max_tokens"] == 1 and data["totals"]["errors"] == 0
        assert web.get("/api/llm-calls?status=max_tokens").json()["total"] == 1
        page = web.get("/llm-log")
        assert 'class="chip chip-llm-max-tokens"' in page.text
        assert '<option value="max_tokens" >max tokens</option>' in page.text
        assert "Hit max tokens" in page.text
        detail = web.get(f"/llm-log/{call_id}")
        assert "reached its output token limit (1,024 tokens)" in detail.text
        assert "The Sea View suite has" in detail.text

    def test_paging(self, web):
        f = web.app.state.session_factory
        for _ in range(3):
            seed(f, business_id=web.business_id)
        data = web.get("/api/llm-calls?page_size=2&page=2").json()
        assert (data["pages"], len(data["items"])) == (2, 1)
        assert "Older" in web.get("/llm-log?page_size=2").text

    def test_detail_page_and_json(self, web):
        f = web.app.state.session_factory
        call_id = seed(
            f,
            business_id=web.business_id,
            source="auto_reply",
            stage="booked",
            conversation_id="conv-42",
            knowledge_question_id="q-1",
        )
        page = web.get(f"/llm-log/{call_id}")
        assert page.status_code == 200
        assert 'href="/chats/conv-42"' in page.text and "Open chat" in page.text
        assert 'href="/ask?q=q-1"' in page.text
        assert '<details class="prompt-message prompt-system">' in page.text
        assert '<span class="prompt-tag">&lt;chunk n=' in page.text
        assert "9 to 5 [1]." in page.text and "Copy as JSON" in page.text
        data = web.get(f"/api/llm-calls/{call_id}").json()
        assert data["request_messages"][1]["content"].endswith("Pool hours?")
        assert data["response_text"] == "9 to 5 [1]." and data["stage"] == "booked"

    def test_metadata_only_rows_say_so(self, web):
        f = web.app.state.session_factory
        call_id = seed(
            f,
            business_id=web.business_id,
            request_messages=None,
            response_text=None,
            preview=None,
            text_stored=False,
        )
        assert "text not stored" in web.get("/llm-log").text
        page = web.get(f"/llm-log/{call_id}").text
        assert "wasn't stored" in page and "300" in page

    def test_other_business_is_404_and_hidden(self, web):
        f = web.app.state.session_factory
        other = other_business(web.app)
        theirs = seed(f, business_id=other, preview="Their secret question")
        seed(f, business_id=None, preview="No business")
        assert web.get(f"/llm-log/{theirs}").status_code == 404
        assert web.get(f"/api/llm-calls/{theirs}").status_code == 404
        listing = web.get("/llm-log").text
        assert "Their secret question" not in listing and "No business" in listing
        assert web.get(f"/api/llm-calls?business={other}").json()["total"] == 1  # ignored

    def test_operator_sees_every_business(self, api, pipeline):
        app = build(api, pipeline, llm_log_all_businesses_emails=frozenset({"owner@example.com"}))
        with TestClient(app, follow_redirects=False) as c:
            sign_up(c)
            other = other_business(app)
            theirs = seed(app.state.session_factory, business_id=other, preview="Theirs")
            assert c.get(f"/api/llm-calls/{theirs}").status_code == 200
            page = c.get("/llm-log").text
            assert "Theirs" in page and "Other Inn" in page and 'name="business"' in page
            assert c.get(f"/api/llm-calls?business={other}").json()["total"] == 1

    def test_production_needs_the_email_list(self, api, pipeline):
        app = build(
            api, pipeline, app_env="production", llm_log_admin_emails=frozenset({"ops@example.com"})
        )
        with TestClient(app, follow_redirects=False) as c:
            sign_up(c)
            page = c.get("/llm-log")
            assert page.status_code == 403 and "LLM_LOG_ADMIN_EMAILS" in page.text
            assert c.get("/llm-log/x").status_code == 403
            assert c.get("/api/llm-calls").status_code == 403
            assert c.get("/api/llm-calls/x").status_code == 403
            assert "/llm-log" not in c.get("/").text

    def test_production_without_a_list_is_nobody(self):
        settings = make_settings(app_env="production")
        assert not settings.can_view_llm_log("owner@example.com")
        assert make_settings().can_view_llm_log("anyone@example.com")

    def test_dashboard_links_the_log(self, web):
        assert 'href="/llm-log"' in web.get("/").text

    def test_needs_login(self, api, pipeline):
        with TestClient(build(api, pipeline), follow_redirects=False) as c:
            assert c.get("/llm-log").status_code in (302, 303)
            assert c.get("/api/llm-calls").status_code == 401


# ----- Retention, cost and helpers -----


def test_purge_deletes_only_old_rows():
    _, factory = recorder_for()
    now = datetime.now(UTC)
    old = seed(factory, created_at=now - timedelta(days=15))
    recent = seed(factory, created_at=now - timedelta(days=13))
    assert purge_old_calls(factory, 14, now=now) == 1
    assert [r.id for r in rows(factory)] == [recent]
    assert old not in [r.id for r in rows(factory)]
    assert purge_old_calls(factory, 0, now=now + timedelta(days=99)) == 0


def test_startup_purges_old_rows(api, pipeline):
    app = build(api, pipeline)
    old = seed(app.state.session_factory, created_at=datetime.now(UTC) - timedelta(days=30))
    with TestClient(app):
        assert old not in [r.id for r in rows(app.state.session_factory)]


def test_cost_estimates():
    prices = parse_prices("anthropic:claude-haiku-5-5=0.10/0.50, bad, x=1/2, ollama:qwen3:4b=9/9")
    assert prices == (("anthropic:claude-haiku-5-5", 0.10, 0.50), ("ollama:qwen3:4b", 9.0, 9.0))
    assert estimate_cost("anthropic", "claude-haiku-5-5", 1_000_000, 1_000_000, prices) == 0.6
    assert estimate_cost("ollama", "qwen3:4b", 10, 10, prices) == 0.0
    assert estimate_cost("anthropic", "claude-unknown", 10, 10, prices) is None
    assert estimate_cost("anthropic", "claude-haiku-5-5", None, None, prices) is None


def test_highlight_tags_escapes_and_marks():
    html = str(highlight_tags("<customer>\nname: <b>Ana</b>\n</customer> <script>"))
    assert '<span class="prompt-tag">&lt;customer&gt;</span>' in html
    assert '<span class="prompt-tag">&lt;/customer&gt;</span>' in html
    assert "&lt;b&gt;Ana&lt;/b&gt;" in html and "<script>" not in html
