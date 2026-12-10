"""Tests for Claude as an LLM provider in the model registry (WIZ-35), with no real API calls.

Purpose:
    Checks the "anthropic" LLM provider: parsing MODEL_LLM_<TASK>=anthropic:<model>, the option
    checks (model required, no temperature/top_p/top_k, effort values), the start-up check for
    ANTHROPIC_API_KEY, dropping Ollama's temperature when a task switches to Claude, the request
    ChatAnthropic sends (model ID, max_tokens, effort, no sampling parameters, timeout and
    retries), errors becoming LLMError without the key, and answer_question() on a Claude model.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). Requests go to
    tests/fake_anthropic.py on an httpx2.MockTransport, so CI never needs ANTHROPIC_API_KEY.

Contents:
    Helpers (claude_settings, answer_registry) and test classes per concern.
"""

from __future__ import annotations

import time

import pytest

from tests.conftest import OLLAMA_MODELS_CONFIG, make_settings
from tests.fake_anthropic import TEST_KEY, FakeAnthropic
from tests.test_answering import add_item, app_db, chunk, pipeline  # noqa: F401 - fixtures
from wizbot_admin import answering as ans
from wizbot_admin.ai import LLMError, ModelConfigError, load_registry
from wizbot_admin.config import Settings

CLAUDE = "anthropic:claude-haiku-5-5"


def claude_settings(*overrides: tuple[str, str], key: str = TEST_KEY, **kw) -> Settings:
    """Test settings with the answer task on Claude (plus `overrides`) and an API key."""
    pairs = (("MODEL_EMBEDDING_KNOWLEDGE", "none"), ("MODEL_LLM_ANSWER", CLAUDE), *overrides)
    return make_settings(model_overrides=pairs, anthropic_api_key=key, **kw)


@pytest.fixture
def fake():
    """A fake Anthropic API."""
    return FakeAnthropic()


def answer_registry(fake, *overrides, **kw):
    """A registry whose answer task is Claude on the fake API."""
    return load_registry(claude_settings(*overrides, **kw), anthropic_transport=fake.transport)


def sent_key(fake) -> str:
    """The credential header of the first request (x-api-key, or Authorization in newer SDKs)."""
    headers = fake.headers[0]
    return headers.get("x-api-key") or headers.get("authorization", "")


class TestRegistry:
    """Config parsing and checks for provider "anthropic"."""

    def test_override_parses(self):
        spec = load_registry(claude_settings()).spec("llm", "answer")
        assert (spec.provider, spec.model, spec.source) == (
            "anthropic",
            "claude-haiku-5-5",
            "MODEL_LLM_ANSWER",
        )

    def test_chat_reply_defaults_to_low_effort(self):
        registry = load_registry(claude_settings(("MODEL_LLM_CHAT_REPLY", CLAUDE)))
        assert registry.spec("llm", "chat_reply").options["effort"] == "low"
        assert "effort" not in registry.spec("llm", "answer").options

    def test_chat_reply_effort_can_be_overridden(self):
        value = '{"provider": "anthropic", "model": "claude-haiku-5-5", "effort": "high"}'
        spec = load_registry(claude_settings(("MODEL_LLM_CHAT_REPLY", value))).spec(
            "llm", "chat_reply"
        )
        assert spec.options["effort"] == "high"

    def test_chat_reply_sends_low_effort(self, fake):
        registry = answer_registry(fake, ("MODEL_LLM_CHAT_REPLY", CLAUDE))
        registry.llm("chat_reply").invoke("hi")
        assert fake.requests[0]["output_config"] == {"effort": "low"}

    def test_switching_from_ollama_drops_temperature(self):
        # An ollama answer task with temperature 0.1 (tests/ollama_models.yaml); Claude 400s on
        # temperature.
        spec = load_registry(claude_settings(models_config=OLLAMA_MODELS_CONFIG)).spec(
            "llm", "answer"
        )
        assert "temperature" not in spec.options and dict(spec.options) == {}

    def test_other_tasks_keep_their_defaults(self):
        registry = load_registry(claude_settings())
        assert registry.spec("llm", "chat_reply").source == "default_models.yaml"
        assert registry.spec("embedding", "knowledge").provider == "none"

    def test_model_is_required(self):
        with pytest.raises(ModelConfigError, match="'model' is required for provider 'anthropic'"):
            load_registry(claude_settings(("MODEL_LLM_ANSWER", "anthropic")))

    @pytest.mark.parametrize("option", ["temperature", "top_p", "top_k"])
    def test_sampling_options_are_rejected(self, option):
        value = f'{{"provider": "anthropic", "model": "claude-haiku-5-5", "{option}": 1}}'
        with pytest.raises(ModelConfigError, match=f"unknown option.*{option}"):
            load_registry(claude_settings(("MODEL_LLM_ANSWER", value)))

    def test_bad_effort_is_rejected(self):
        value = '{"provider": "anthropic", "model": "claude-haiku-5-5", "effort": "extreme"}'
        with pytest.raises(ModelConfigError, match="'effort' must be one of"):
            load_registry(claude_settings(("MODEL_LLM_ANSWER", value)))

    def test_missing_key_stops_start_up(self):
        with pytest.raises(ModelConfigError, match="ANTHROPIC_API_KEY must be set") as err:
            load_registry(claude_settings(key=""))
        assert "llm.answer" in str(err.value)

    def test_custom_key_variable(self, monkeypatch, fake):
        value = (
            '{"provider": "anthropic", "model": "claude-haiku-5-5", "api_key_env": "CLAUDE_KEY"}'
        )
        monkeypatch.delenv("CLAUDE_KEY", raising=False)
        with pytest.raises(ModelConfigError, match="CLAUDE_KEY must be set"):
            load_registry(claude_settings(("MODEL_LLM_ANSWER", value), key=""))
        monkeypatch.setenv("CLAUDE_KEY", "sk-ant-other")
        registry = answer_registry(fake, ("MODEL_LLM_ANSWER", value), key="")
        registry.llm("answer").invoke("hi")
        assert "sk-ant-other" in sent_key(fake)

    def test_no_key_needed_without_anthropic_tasks(self):
        load_registry(make_settings(anthropic_api_key=""))

    def test_key_is_not_in_settings_repr(self):
        assert TEST_KEY not in repr(claude_settings())

    def test_settings_from_env(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", f" {TEST_KEY} ")
        monkeypatch.setenv("ANTHROPIC_TIMEOUT_SECONDS", "12")
        settings = Settings.from_env()
        assert settings.anthropic_api_key == TEST_KEY
        assert settings.anthropic_timeout_seconds == 12.0

    def test_max_tokens_and_effort_from_env(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_MAX_TOKENS", "4096")
        monkeypatch.setenv("ANTHROPIC_CHAT_REPLY_EFFORT", " Medium ")
        settings = Settings.from_env()
        assert (settings.anthropic_max_tokens, settings.anthropic_chat_reply_effort) == (
            4096,
            "medium",
        )

    def test_max_tokens_and_effort_defaults(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_MAX_TOKENS", raising=False)
        monkeypatch.delenv("ANTHROPIC_CHAT_REPLY_EFFORT", raising=False)
        settings = Settings.from_env()
        assert (settings.anthropic_max_tokens, settings.anthropic_chat_reply_effort) == (
            2048,
            "low",
        )

    def test_bad_chat_reply_effort_stops_start_up(self):
        with pytest.raises(ModelConfigError, match="ANTHROPIC_CHAT_REPLY_EFFORT must be one of"):
            load_registry(claude_settings(anthropic_chat_reply_effort="extreme"))

    def test_non_positive_max_tokens_stops_start_up(self):
        with pytest.raises(ModelConfigError, match="ANTHROPIC_MAX_TOKENS must be positive"):
            load_registry(claude_settings(anthropic_max_tokens=0))

    def test_empty_chat_reply_effort_uses_model_default(self):
        settings = claude_settings(("MODEL_LLM_CHAT_REPLY", CLAUDE), anthropic_chat_reply_effort="")
        assert "effort" not in load_registry(settings).spec("llm", "chat_reply").options

    def test_timeout_defaults_below_the_answer_timeout(self):
        settings = Settings()
        assert settings.anthropic_timeout_seconds == 20.0
        assert settings.anthropic_timeout_seconds < settings.answer_timeout_seconds


class TestRequest:
    """What ChatAnthropic sends, and what comes back."""

    def test_reply_text(self, fake):
        model = answer_registry(fake).llm("answer")
        reply = model.invoke([("system", "Answer briefly."), ("human", "When is checkout?")])
        assert reply == "Checkout is at 11am [1]."
        assert model.name == "claude-haiku-5-5" and model.provider == "anthropic"

    def test_body_has_model_and_max_tokens_and_no_sampling(self, fake):
        answer_registry(fake).llm("answer").invoke(
            [("system", "Answer briefly."), ("human", "When is checkout?")]
        )
        body = fake.requests[0]
        assert body["model"] == "claude-haiku-5-5"
        assert body["max_tokens"] == 2048
        assert body["system"] == "Answer briefly."
        assert [m["role"] for m in body["messages"]] == ["user"]
        for name in ("temperature", "top_p", "top_k", "stream"):
            assert name not in body or body[name] in (None, False)

    def test_key_is_sent_as_header(self, fake):
        answer_registry(fake).llm("answer").invoke("hi")
        assert TEST_KEY in sent_key(fake)

    def test_max_tokens_from_settings(self, fake):
        answer_registry(fake, anthropic_max_tokens=3000).llm("answer").invoke("hi")
        assert fake.requests[0]["max_tokens"] == 3000

    def test_options_reach_the_request(self, fake):
        value = (
            '{"provider": "anthropic", "model": "claude-sonnet-5-5", "max_tokens": 300,'
            ' "effort": "low", "timeout": 7, "max_retries": 0}'
        )
        model = answer_registry(fake, ("MODEL_LLM_ANSWER", value)).llm("answer")
        model.invoke("hi")
        body = fake.requests[0]
        assert (body["model"], body["max_tokens"]) == ("claude-sonnet-5-5", 300)
        assert body["output_config"] == {"effort": "low"}
        assert model.langchain.default_request_timeout == 7
        assert model.langchain.max_retries == 0

    def test_timeout_and_retries_default_from_settings(self, fake):
        model = answer_registry(fake, anthropic_timeout_seconds=15).llm("answer")
        assert model.langchain.default_request_timeout == 15
        assert model.langchain.max_retries == 1


class TestErrors:
    """Anthropic failures become LLMError, and the messages never contain the key."""

    @pytest.mark.parametrize(
        ("status", "message"),
        [
            (401, "rejected the API key"),
            (403, "refused the request"),
            (429, "rate limited"),
            (500, "returned 500"),
            (529, "returned 529"),
            (400, "returned 400: fake invalid_request_error"),
        ],
    )
    def test_status_errors(self, fake, status, message):
        fake.fail_status = status
        model = answer_registry(fake).llm("answer")
        with pytest.raises(LLMError, match=message) as err:
            model.invoke("hi")
        assert TEST_KEY not in str(err.value)
        assert len(fake.requests) == 1  # x-should-retry: false, no retry

    def test_timeout(self, fake):
        fake.timeout = True
        value = '{"provider": "anthropic", "model": "claude-haiku-5-5", "max_retries": 0}'
        model = answer_registry(fake, ("MODEL_LLM_ANSWER", value)).llm("answer")
        with pytest.raises(LLMError, match="timed out") as err:
            model.invoke("hi")
        assert TEST_KEY not in str(err.value)


class TestAnswering:
    """answer_question() on a Claude answer model."""

    def test_answered(self, app_db, pipeline, fake):  # noqa: F811 - fixtures
        client, business, db = app_db
        pipeline.chunks = [chunk(add_item(client), text="Checkout is at 11am.")]
        registry = answer_registry(fake)
        answer = ans.answer_question(
            db, business, "When is checkout time?", retriever=pipeline, registry=registry
        )
        assert answer.status == "answered" and answer.text == "Checkout is at 11am [1]."
        assert answer.model == "claude-haiku-5-5"
        assert len(fake.requests) == 1
        assert "Checkout is at 11am." in str(fake.requests[0]["messages"])

    def test_slow_call_is_a_timeout(self, app_db, pipeline, fake):  # noqa: F811 - fixtures
        client, business, db = app_db
        pipeline.chunks = [chunk(add_item(client))]
        fake.delay = 2
        started = time.monotonic()
        answer = ans.answer_question(
            db,
            business,
            "When is checkout time?",
            retriever=pipeline,
            registry=answer_registry(fake),
            config=ans.AnswerConfig(timeout_seconds=1),
        )
        assert time.monotonic() - started < 1.9
        assert answer.status == "timeout" and "took too long" in answer.message

    def test_api_error_is_unavailable(self, app_db, pipeline, fake):  # noqa: F811 - fixtures
        client, business, db = app_db
        pipeline.chunks = [chunk(add_item(client))]
        fake.fail_status = 401
        answer = ans.answer_question(
            db, business, "q", retriever=pipeline, registry=answer_registry(fake)
        )
        assert answer.status == "unavailable" and TEST_KEY not in answer.message
