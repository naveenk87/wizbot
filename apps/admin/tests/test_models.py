"""Tests for the model registry and the Ollama models through LangChain (WIZ-32).

Purpose:
    Checks the WIZ-32 acceptance criteria without a real Ollama, using tests.fake_ollama on an
    httpx.MockTransport under the real LangChain clients: the shipped config (WIZ-62) embeds
    knowledge in process with fastembed and answers with Claude Haiku; tests of the ollama
    providers load the WIZ-32 Ollama models from tests/ollama_models.yaml; document and query texts
    get the nomic prefixes; an item reaches ready and search finds it; MODELS_CONFIG and
    MODEL_<KIND>_<TASK> switch models per task, and two tasks can use different models; the
    older EMBEDDING_PROVIDER settings keep working, with the documented precedence; invalid
    config stops start-up with a clear message; Ollama errors and timeouts become
    EmbeddingError (items fail with the usual message) or LLMError.

How it is used:
    Run with `pytest` from apps/admin. The dimension switch is tested in
    tests/test_reembed.py.

Contents:
    Fixtures fake, write_config. Test classes per area.
"""

import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import OLLAMA_MODELS_CONFIG, make_settings
from tests.fake_ollama import FakeOllama
from tests.ingestion_helpers import inline_pipeline
from tests.test_ingestion_pipeline import BREAD, TAX, search
from tests.test_knowledge import add_text, sign_up
from wizbot_admin import ai
from wizbot_admin.ai import LLMError, ModelConfigError, load_registry
from wizbot_admin.config import Settings
from wizbot_admin.ingestion import build_pipeline
from wizbot_admin.ingestion.embeddings import (
    EmbeddingError,
    FastEmbedEmbedder,
    HashingEmbedder,
    OllamaEmbedder,
    OpenAIEmbedder,
    PrefixedEmbedder,
)
from wizbot_admin.ingestion.pipeline import EMBEDDING_ERROR
from wizbot_admin.main import create_app


@pytest.fixture
def fake():
    """A fake Ollama server."""
    return FakeOllama()


@pytest.fixture
def write_config(tmp_path):
    """Write a MODELS_CONFIG file and return its path."""

    def _write(text: str) -> str:
        path = tmp_path / "models.yaml"
        path.write_text(text)
        return str(path)

    return _write


def settings(**overrides):
    """Test settings with the shipped model config (conftest turns embeddings off by default)."""
    overrides.setdefault("model_overrides", ())
    return make_settings(**overrides)


def ollama_settings(**overrides):
    """Test settings with the WIZ-32 Ollama models (tests/ollama_models.yaml) as MODELS_CONFIG."""
    overrides.setdefault("models_config", OLLAMA_MODELS_CONFIG)
    return settings(**overrides)


class TestDefaults:
    """The shipped config (WIZ-62): fastembed nomic-embed-text-v1.5-Q and Claude Haiku 5.5."""

    def test_default_specs(self):
        registry = load_registry(settings())
        knowledge = registry.spec("embedding", "knowledge")
        assert (knowledge.provider, knowledge.model) == (
            "fastembed",
            "nomic-ai/nomic-embed-text-v1.5-Q",
        )
        assert knowledge.options["dimensions"] == 768
        assert knowledge.options["document_prefix"] == "search_document: "
        assert knowledge.options["query_prefix"] == "search_query: "
        assert registry.tasks("llm") == ["answer", "chat_reply", "extract", "summarise"]
        for task in registry.tasks("llm"):
            spec = registry.spec("llm", task)
            assert (spec.provider, spec.model) == ("anthropic", "claude-haiku-5-5")
        providers = {registry.spec(k, t).provider for k in ("embedding", "llm") for t in registry.tasks(k)}
        assert "ollama" not in providers

    def test_default_embedder_is_prefixed_fastembed(self):
        embedder = load_registry(settings()).embedder("knowledge")
        assert isinstance(embedder, PrefixedEmbedder)
        assert isinstance(embedder.inner, FastEmbedEmbedder)
        assert (embedder.name, embedder.dimensions) == ("nomic-ai/nomic-embed-text-v1.5-Q", 768)

    def test_default_llms_start_without_a_key_and_warn(self, caplog):
        registry = load_registry(settings(anthropic_api_key=""))
        assert registry.spec("llm", "summarise").provider == "anthropic"
        assert "ANTHROPIC_API_KEY must be set" in caplog.text

    def test_configured_anthropic_task_without_a_key_stops_start_up(self):
        s = settings(
            anthropic_api_key="",
            model_overrides=(("MODEL_LLM_ANSWER", "anthropic:claude-sonnet-5-5"),),
        )
        with pytest.raises(ModelConfigError, match="ANTHROPIC_API_KEY must be set"):
            load_registry(s)

    def test_models_are_built_once(self, fake):
        registry = load_registry(ollama_settings(), transport=fake.transport)
        assert registry.embedder("knowledge") is registry.embedder("knowledge")
        assert registry.llm("chat_reply") is registry.llm("chat_reply")
        registry.close()

    def test_unknown_task_names_the_configured_ones(self):
        registry = load_registry(settings())
        with pytest.raises(ModelConfigError, match="answer, chat_reply, extract, summarise"):
            registry.llm("nope")

    def test_ollama_base_url_setting(self, fake):
        registry = load_registry(ollama_settings(ollama_base_url="http://ollama:11434"))
        assert registry.embedder("knowledge").inner.langchain.base_url == "http://ollama:11434"

    def test_create_app_sets_the_default_registry(self, fake):
        app = create_app(make_settings(anthropic_api_key="test-key"))
        assert ai.default_registry() is app.state.models
        assert ai.get_llm("chat_reply").name == "claude-haiku-5-5"


class TestOllamaEmbeddings:
    """The ollama embedding provider through LangChain."""

    def test_knowledge_item_reaches_ready_and_search_finds_it(self, fake):
        registry = load_registry(ollama_settings(), transport=fake.transport)
        pipeline = inline_pipeline(registry.embedder("knowledge"))
        app = create_app(make_settings(), knowledge=pipeline)
        with TestClient(app) as client:
            sign_up(client)
            bread = add_text(client, BREAD).json()
            add_text(client, TAX, title="Accounts")
            assert bread["status"] == "ready" and bread["chunk_count"] == 1
            top = search(client, "what loaves do you bake")[0]
        assert top["item_id"] == bread["id"]
        assert {r["model"] for r in fake.embed_requests} == {"nomic-embed-text:latest"}
        documents, query = fake.embedded_texts[:-1], fake.embedded_texts[-1]
        assert all(t.startswith("search_document: ") for t in documents)
        assert query == "search_query: what loaves do you bake"

    def test_prefixes_come_from_config(self, fake, write_config):
        path = write_config(
            "embedding:\n  knowledge: {provider: ollama, model: nomic-embed-text:latest,"
            ' document_prefix: "", query_prefix: "Q: "}\n'
        )
        embedder = load_registry(settings(models_config=path), transport=fake.transport).embedder(
            "knowledge"
        )
        embedder.embed_documents(["chunk"])
        embedder.embed_query("question")
        assert fake.embedded_texts == ["chunk", "Q: question"]

    def test_batches(self, fake):
        embedder = OllamaEmbedder(batch_size=2, transport=fake.transport)
        vectors = embedder.embed_documents(["a", "b", "c"])
        assert len(vectors) == 3 and all(len(v) == 768 for v in vectors)
        assert [len(r["input"]) for r in fake.embed_requests] == [2, 1]

    @pytest.mark.parametrize(
        ("attr", "value", "message"),
        [
            ("fail_status", 404, "Ollama returned 404"),
            ("connect_error", True, "Ollama request failed"),
            ("timeout", True, "Ollama request failed"),
            ("dimensions", 384, "768 dimensions"),
        ],
    )
    def test_errors_become_embedding_error(self, fake, attr, value, message):
        setattr(fake, attr, value)
        embedder = OllamaEmbedder(transport=fake.transport)
        with pytest.raises(EmbeddingError, match=message):
            embedder.embed_documents(["text"])

    def test_unreachable_ollama_fails_the_item_with_the_usual_message(self, fake):
        fake.connect_error = True
        registry = load_registry(ollama_settings(), transport=fake.transport)
        app = create_app(make_settings(), knowledge=inline_pipeline(registry.embedder("knowledge")))
        with TestClient(app) as client:
            sign_up(client)
            item = add_text(client, BREAD).json()
        assert (item["status"], item["error"]) == ("failed", EMBEDDING_ERROR)


class FakeTextEmbedding:
    """Stands in for fastembed.TextEmbedding: records its arguments and texts, returns vectors."""

    instances: list["FakeTextEmbedding"] = []

    def __init__(self, model_name, cache_dir=None, threads=None, dimensions=768, fail=None):
        self.model_name, self.cache_dir, self.threads = model_name, cache_dir, threads
        self.dimensions, self.fail = dimensions, fail
        self.texts: list[str] = []
        FakeTextEmbedding.instances.append(self)

    def embed(self, texts, batch_size=256):
        if self.fail:
            raise self.fail
        for text in texts:
            self.texts.append(text)
            yield [float(len(text))] + [0.0] * (self.dimensions - 1)


class TestFastEmbed:
    """The fastembed provider (WIZ-62): the model runs in process, no model server."""

    def test_default_registry_embeds_in_process_with_nomic_prefixes(self):
        FakeTextEmbedding.instances = []
        embedder = load_registry(settings(), fastembed_factory=FakeTextEmbedding).embedder(
            "knowledge"
        )
        assert FakeTextEmbedding.instances == []  # the model loads on first use
        vectors = embedder.embed_documents(["Sourdough", "Rye"])
        query = embedder.embed_query("bread?")
        (model,) = FakeTextEmbedding.instances
        assert model.model_name == "nomic-ai/nomic-embed-text-v1.5-Q"
        assert model.texts == [
            "search_document: Sourdough",
            "search_document: Rye",
            "search_query: bread?",
        ]
        assert [len(v) for v in vectors] == [768, 768] and len(query) == 768
        embedder.embed_query("again")
        assert len(FakeTextEmbedding.instances) == 1  # loaded once

    def test_cache_dir_comes_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", "/app/.fastembed")
        FakeTextEmbedding.instances = []
        FastEmbedEmbedder(factory=FakeTextEmbedding).embed_query("x")
        assert FakeTextEmbedding.instances[0].cache_dir == "/app/.fastembed"

    def test_options_from_config(self, write_config):
        path = write_config(
            "embedding:\n"
            "  knowledge: {provider: fastembed, model: BAAI/bge-small-en-v1.5, threads: 2,"
            " cache_dir: /models}\n"
        )
        FakeTextEmbedding.instances = []
        registry = load_registry(settings(models_config=path), fastembed_factory=FakeTextEmbedding)
        embedder = registry.embedder("knowledge")
        assert embedder.dimensions == 384  # known model
        assert not isinstance(embedder, PrefixedEmbedder)
        with pytest.raises(EmbeddingError, match="expected 1 vectors of 384"):
            embedder.embed_query("x")  # the fake returns 768
        model = FakeTextEmbedding.instances[0]
        assert (model.threads, model.cache_dir) == (2, "/models")

    def test_load_and_embed_errors_become_embedding_error(self):
        def missing(**kwargs):
            raise ValueError("Could not load model from any source.")

        with pytest.raises(EmbeddingError, match="couldn't load embedding model"):
            FastEmbedEmbedder(factory=missing).embed_documents(["x"])

        def broken(**kwargs):
            return FakeTextEmbedding(**kwargs, fail=RuntimeError("onnx"))

        with pytest.raises(EmbeddingError, match="failed: onnx"):
            FastEmbedEmbedder(factory=broken).embed_query("x")

    def test_failed_load_fails_the_item_with_the_usual_message(self):
        def missing(**kwargs):
            raise OSError("no network")

        registry = load_registry(settings(), fastembed_factory=missing)
        app = create_app(make_settings(), knowledge=inline_pipeline(registry.embedder("knowledge")))
        with TestClient(app) as client:
            sign_up(client)
            item = add_text(client, BREAD).json()
        assert (item["status"], item["error"]) == ("failed", EMBEDDING_ERROR)


class TestLLM:
    """get_llm returns a LangChain-backed ChatModel."""

    def test_chat_reply_answers_with_qwen(self, fake):
        registry = load_registry(ollama_settings(), transport=fake.transport)
        model = registry.llm("chat_reply")
        answer = model.invoke([("system", "Answer briefly."), ("human", "When do you open?")])
        assert answer == "We open at 7am."
        body = fake.chat_requests[0]
        assert body["model"] == "qwen3:4b-instruct"
        assert body["options"]["temperature"] == 0.2
        assert [m["role"] for m in body["messages"]] == ["system", "user"]

    def test_string_prompt_and_streaming(self, fake):
        model = load_registry(ollama_settings(), transport=fake.transport).llm("summarise")
        assert "".join(model.stream("Summarise this")) == "We open at 7am."
        assert fake.chat_requests[0]["messages"] == [{"role": "user", "content": "Summarise this"}]
        assert model.invoke([{"role": "user", "content": "hi"}]) == "We open at 7am."

    def test_langchain_model_is_exposed(self, fake):
        from langchain_ollama import ChatOllama

        model = load_registry(ollama_settings(), transport=fake.transport).llm("chat_reply")
        assert isinstance(model.langchain, ChatOllama)

    @pytest.mark.parametrize(
        ("attr", "value", "message"),
        [
            ("fail_status", 404, "returned 404"),
            ("connect_error", True, "failed"),
            ("timeout", True, "timed out"),
        ],
    )
    def test_errors_become_llm_error(self, fake, attr, value, message):
        setattr(fake, attr, value)
        model = load_registry(ollama_settings(), transport=fake.transport).llm("chat_reply")
        with pytest.raises(LLMError, match=message):
            model.invoke("hi")
        with pytest.raises(LLMError):
            list(model.stream("hi"))


class TestSwitching:
    """Models switch by config or environment, per task."""

    def test_models_config_file(self, fake, write_config):
        path = write_config(
            "llm:\n"
            "  chat_reply: {provider: ollama, model: llama3.2:3b, temperature: 0.5}\n"
            "  summarise: {provider: ollama, model: qwen3:4b-instruct}\n"
        )
        registry = load_registry(settings(models_config=path), transport=fake.transport)
        registry.llm("chat_reply").invoke("a")
        registry.llm("summarise").invoke("b")
        assert [r["model"] for r in fake.chat_requests] == ["llama3.2:3b", "qwen3:4b-instruct"]
        # Tasks the file leaves out keep the shipped default.
        assert registry.spec("embedding", "knowledge").model == "nomic-ai/nomic-embed-text-v1.5-Q"

    def test_env_override_changes_one_task(self, fake):
        registry = load_registry(
            ollama_settings(model_overrides=(("MODEL_LLM_CHAT_REPLY", "ollama:qwen3:8b"),)),
            transport=fake.transport,
        )
        reply = registry.spec("llm", "chat_reply")
        assert (reply.model, reply.options["temperature"]) == ("qwen3:8b", 0.2)  # options kept
        assert registry.spec("llm", "summarise").model == "qwen3:4b-instruct"
        assert reply.source == "MODEL_LLM_CHAT_REPLY"

    def test_env_override_wins_over_the_file(self, write_config):
        path = write_config("llm:\n  chat_reply: {provider: ollama, model: from-file}\n")
        s = settings(
            models_config=path, model_overrides=(("MODEL_LLM_CHAT_REPLY", "ollama:from-env"),)
        )
        assert load_registry(s).spec("llm", "chat_reply").model == "from-env"

    def test_changing_the_embedding_model_drops_its_dimensions_and_prefixes(self):
        s = settings(model_overrides=(("MODEL_EMBEDDING_KNOWLEDGE", "ollama:mxbai-embed-large"),))
        spec = load_registry(s).spec("embedding", "knowledge")
        assert spec.options["dimensions"] == 1024  # known model defaults
        assert "document_prefix" not in spec.options

    def test_switching_provider_uses_that_providers_defaults(self):
        s = settings(
            model_overrides=(("MODEL_EMBEDDING_KNOWLEDGE", "hashing"),),
        )
        embedder = load_registry(s).embedder("knowledge")
        assert isinstance(embedder, HashingEmbedder) and embedder.dimensions == 384

    def test_json_override(self):
        value = json.dumps({"provider": "ollama", "model": "my-embed", "dimensions": 512})
        s = settings(model_overrides=(("MODEL_EMBEDDING_KNOWLEDGE", value),))
        assert load_registry(s).embedder("knowledge").dimensions == 512

    def test_new_task_from_env(self):
        s = settings(model_overrides=(("MODEL_LLM_TRANSLATE", "ollama:qwen3:4b-instruct"),))
        assert load_registry(s).llm("translate").name == "qwen3:4b-instruct"

    def test_none_turns_knowledge_off(self):
        s = settings(model_overrides=(("MODEL_EMBEDDING_KNOWLEDGE", "none"),))
        assert load_registry(s).embedder("knowledge") is None

    def test_settings_from_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MODEL_LLM_CHAT_REPLY", "ollama:qwen3:8b")
        monkeypatch.setenv("MODELS_CONFIG", str(tmp_path / "m.yaml"))
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434/")
        monkeypatch.setenv("OLLAMA_TIMEOUT_SECONDS", "30")
        s = Settings.from_env()
        assert ("MODEL_LLM_CHAT_REPLY", "ollama:qwen3:8b") in s.model_overrides
        assert s.models_config == str(tmp_path / "m.yaml")
        assert (s.ollama_base_url, s.ollama_timeout_seconds) == ("http://ollama:11434", 30.0)
        assert s.knowledge_reembed_on_model_change  # on in development


class TestLegacySettings:
    """EMBEDDING_PROVIDER and EMBEDDING_* keep working for the knowledge task."""

    def test_hashing(self):
        embedder = build_pipeline(settings(embedding_provider="hashing")).embedder
        assert isinstance(embedder, HashingEmbedder) and embedder.dimensions == 384

    def test_openai(self):
        s = settings(
            embedding_provider="openai", embedding_api_key="sk-test", embedding_dimensions=512
        )
        embedder = load_registry(s).embedder("knowledge")
        assert isinstance(embedder, OpenAIEmbedder)
        assert (embedder.name, embedder.dimensions) == ("text-embedding-3-small", 512)
        assert load_registry(s).spec("embedding", "knowledge").source == "EMBEDDING_PROVIDER"

    def test_openai_compatible_server_needs_no_key(self):
        s = settings(embedding_provider="openai", embedding_api_base_url="http://litellm:4000/v1")
        assert isinstance(load_registry(s).embedder("knowledge"), OpenAIEmbedder)

    def test_ollama(self):
        spec = load_registry(settings(embedding_provider="ollama")).spec("embedding", "knowledge")
        assert (spec.model, spec.options["dimensions"]) == ("nomic-embed-text:latest", 768)

    def test_models_config_wins_over_embedding_provider(self, write_config):
        path = write_config("embedding:\n  knowledge: {provider: hashing, dimensions: 64}\n")
        s = settings(embedding_provider="openai", models_config=path)
        assert load_registry(s).embedder("knowledge").dimensions == 64

    def test_env_override_wins_over_embedding_provider(self):
        s = settings(
            embedding_provider="hashing",
            model_overrides=(("MODEL_EMBEDDING_KNOWLEDGE", "ollama:nomic-embed-text:latest"),),
        )
        assert load_registry(s).embedder("knowledge").name == "nomic-embed-text:latest"


class TestInvalidConfig:
    """Invalid model config stops start-up with a message naming the problem."""

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            ("llm:\n  chat_reply: {provider: gpt, model: x}\n", "unknown provider 'gpt'"),
            ("llm:\n  chat_reply: {provider: ollama}\n", "'model' is required"),
            ("llm:\n  chat_reply: {model: x}\n", "'provider' is required"),
            (
                "llm:\n  chat_reply: {provider: ollama, model: x, temprature: 1}\n",
                r"unknown option\(s\) \['temprature'\]",
            ),
            (
                "llm:\n  chat_reply: {provider: ollama, model: x, temperature: hot}\n",
                "'temperature' must be",
            ),
            (
                "embedding:\n  knowledge: {provider: ollama, model: my-embedder}\n",
                "'dimensions' is required",
            ),
            (
                "embedding:\n  knowledge: {provider: hashing, dimensions: true}\n",
                "'dimensions' must be int",
            ),
            ("embedding:\n  knowledge: {provider: hashing, dimensions: 0}\n", "must be positive"),
            ("models:\n  x: 1\n", "unknown section"),
            ("llm: [1, 2]\n", "must map task names"),
            ("llm:\n  chat_reply: {provider: ollama\n", "isn't valid YAML"),
        ],
    )
    def test_bad_file(self, write_config, config, message):
        with pytest.raises(ModelConfigError, match=message):
            create_app(settings(models_config=write_config(config)))

    def test_missing_file(self, tmp_path):
        with pytest.raises(ModelConfigError, match="can't read MODELS_CONFIG"):
            load_registry(settings(models_config=str(tmp_path / "missing.yaml")))

    @pytest.mark.parametrize(
        ("key", "value", "message"),
        [
            ("MODEL_CHAT_REPLY", "ollama:x", "expected MODEL_EMBEDDING_<TASK>"),
            ("MODEL_LLM_CHAT_REPLY", "", "is empty"),
            ("MODEL_LLM_CHAT_REPLY", "openai:gpt-5", "unknown provider 'openai'"),
            ("MODEL_LLM_CHAT_REPLY", "{oops", "isn't valid JSON"),
        ],
    )
    def test_bad_override(self, key, value, message):
        with pytest.raises(ModelConfigError, match=message):
            load_registry(settings(model_overrides=((key, value),)))

    def test_unknown_embedding_provider_setting(self):
        with pytest.raises(ModelConfigError, match="unknown provider 'cohere'"):
            load_registry(settings(embedding_provider="cohere"))

    def test_required_task_missing(self, monkeypatch, write_config):
        from wizbot_admin.ai import registry

        monkeypatch.setitem(registry.REQUIRED_TASKS, "llm", ("chat_reply", "triage"))
        with pytest.raises(ModelConfigError, match="required task llm.triage"):
            load_registry(settings())
