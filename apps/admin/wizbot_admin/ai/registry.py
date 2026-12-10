"""The model registry: which provider and model each task uses (WIZ-32).

Purpose:
    Code never names a provider or model. It asks for a model by task, get_embedder("knowledge")
    or get_llm("chat_reply"), and the registry builds it from config. Each task has its own
    entry, so two tasks can use different models at once, and switching a model is a config
    change. The config is read and checked once at start-up: an unknown provider, an unknown
    or mistyped option, a missing required option or a missing required task stops the app
    with a ModelConfigError that says which task and setting is wrong.

    Where a task's entry comes from, highest priority first:
    1. MODEL_<KIND>_<TASK> environment variables, e.g. MODEL_LLM_CHAT_REPLY=ollama:qwen3:4b-instruct
       ("provider:model", just "provider", "none", or a JSON object with every option).
    2. The file MODELS_CONFIG names (YAML), task by task.
    3. For embedding.knowledge only: the older EMBEDDING_PROVIDER and EMBEDDING_* settings, when
       EMBEDDING_PROVIDER is set (so deployments from before WIZ-32 keep their model).
    4. default_models.yaml next to this module (WIZ-62: fastembed nomic-embed-text-v1.5-Q in
       process for embeddings, Claude Haiku 5.5 for every LLM task).

    Embedding providers: "fastembed" (in process, the shipped default), "ollama" (an Ollama you
    run yourself), "openai", "hashing" and "none". LLM providers: "anthropic" (Claude through
    langchain-anthropic, WIZ-35, the shipped default) and "ollama". An anthropic task set by
    MODELS_CONFIG or MODEL_* needs its API key (ANTHROPIC_API_KEY, or the variable its
    api_key_env names) at start-up; the shipped defaults only log a warning without it, so the
    app starts for local work and its LLM calls fail as unavailable. Anthropic takes no
    temperature, top_p or top_k (Claude rejects them).

How it is used:
    main.create_app calls load_registry(settings), keeps it on app.state.models and makes it
    the default for get_embedder/get_llm. ingestion.build_pipeline asks it for the "knowledge"
    embedder. Scripts that run outside the app get a registry built from the environment the
    first time they call get_embedder or get_llm.

Contents:
    ModelConfigError: the model config is invalid.
    ModelSpec: one task's provider, model and options.
    ModelRegistry: spec(), tasks(), embedder(task), llm(task), use_call_log(recorder), close().
    load_registry(settings): read, merge and check the config.
    use_registry(registry), default_registry(): the process-wide registry.
    get_embedder(task), get_llm(task): models from the default registry.
    REQUIRED_TASKS, KNOWN_EMBEDDING_MODELS: tasks that must exist; per-model defaults.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from ..config import Settings
    from ..ingestion.embeddings import Embedder
    from .llm import ChatModel

log = logging.getLogger("wizbot_admin.ai")

DEFAULT_CONFIG = Path(__file__).with_name("default_models.yaml")
KINDS = ("embedding", "llm")

# Tasks the app uses; missing ones stop start-up.
REQUIRED_TASKS = {"embedding": ("knowledge",), "llm": ("chat_reply",)}

# Options each provider accepts, and their types. "model" is required where marked.
_NUM = (int, float)
_OPTIONS: dict[str, dict[str, dict[str, Any]]] = {
    "embedding": {
        "ollama": {
            "model": str,
            "dimensions": int,
            "document_prefix": str,
            "query_prefix": str,
            "base_url": str,
            "timeout": _NUM,
            "batch_size": int,
            "num_ctx": int,
        },
        "openai": {
            "model": str,
            "dimensions": int,
            "document_prefix": str,
            "query_prefix": str,
            "base_url": str,
            "api_key_env": str,
            "send_dimensions": bool,
            "timeout": _NUM,
            "batch_size": int,
        },
        # In process, ONNX on CPU (WIZ-62). cache_dir defaults to FASTEMBED_CACHE_PATH.
        "fastembed": {
            "model": str,
            "dimensions": int,
            "document_prefix": str,
            "query_prefix": str,
            "cache_dir": str,
            "threads": int,
            "batch_size": int,
        },
        "hashing": {"dimensions": int, "document_prefix": str, "query_prefix": str},
        "none": {},
    },
    "llm": {
        "ollama": {
            "model": str,
            "base_url": str,
            "timeout": _NUM,
            "temperature": _NUM,
            "top_p": _NUM,
            "top_k": int,
            "num_ctx": int,
            "num_predict": int,
            "seed": int,
            "reasoning": bool,
            "keep_alive": (int, str),
        },
        # Claude (WIZ-35). No temperature/top_p/top_k: current Claude models 400 on them.
        "anthropic": {
            "model": str,
            "max_tokens": int,
            "timeout": _NUM,
            "max_retries": int,
            "api_key_env": str,
            "effort": str,
            "base_url": str,
        },
    },
}
_REQUIRES_MODEL = {
    ("embedding", "ollama"),
    ("embedding", "fastembed"),
    ("llm", "ollama"),
    ("llm", "anthropic"),
}
ANTHROPIC_KEY_ENV = "ANTHROPIC_API_KEY"
ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# A retry budget for anthropic tasks that fits ANSWER_TIMEOUT_SECONDS. max_tokens comes from
# ANTHROPIC_MAX_TOKENS and chat_reply's effort from ANTHROPIC_CHAT_REPLY_EFFORT (Settings).
ANTHROPIC_DEFAULT_MAX_RETRIES = 1

# Defaults filled in for well-known embedding models (by name before the ":tag").
KNOWN_EMBEDDING_MODELS: dict[str, dict[str, Any]] = {
    "nomic-embed-text": {
        "dimensions": 768,
        "document_prefix": "search_document: ",
        "query_prefix": "search_query: ",
    },
    # fastembed names (WIZ-62): the same model family, so the same prefixes.
    **{
        name: {
            "dimensions": 768,
            "document_prefix": "search_document: ",
            "query_prefix": "search_query: ",
        }
        for name in ("nomic-ai/nomic-embed-text-v1.5", "nomic-ai/nomic-embed-text-v1.5-Q")
    },
    "BAAI/bge-small-en-v1.5": {"dimensions": 384},
    "BAAI/bge-base-en-v1.5": {"dimensions": 768},
    "mxbai-embed-large": {
        "dimensions": 1024,
        "query_prefix": "Represent this sentence for searching relevant passages: ",
    },
    "all-minilm": {"dimensions": 384},
    "text-embedding-3-small": {"dimensions": 1536},
    "text-embedding-3-large": {"dimensions": 3072},
    "text-embedding-ada-002": {"dimensions": 1536},
}
# Options that describe a particular model; dropped when an override changes the model.
_MODEL_SPECIFIC = ("dimensions", "document_prefix", "query_prefix")
_PROVIDER_DEFAULT_DIMENSIONS = {"openai": 1536, "hashing": 384}


class ModelConfigError(RuntimeError):
    """The model config is invalid (unknown task, provider or option, or a missing one)."""


@dataclass(frozen=True)
class ModelSpec:
    """One task's model: kind ("embedding" or "llm"), task, provider, model and options."""

    kind: str
    task: str
    provider: str
    model: str | None = None
    options: Mapping[str, Any] = field(default_factory=dict)
    source: str = ""

    def describe(self) -> str:
        """e.g. "llm.chat_reply = ollama:qwen3:4b-instruct (default_models.yaml)"."""
        target = f"{self.provider}:{self.model}" if self.model else self.provider
        return f"{self.kind}.{self.task} = {target} ({self.source})"


def _read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ModelConfigError(f"can't read MODELS_CONFIG {str(path)!r}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ModelConfigError(f"MODELS_CONFIG {str(path)!r} isn't valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ModelConfigError(f"{path.name}: expected 'embedding:' and 'llm:' sections")
    unknown = set(data) - set(KINDS)
    if unknown:
        raise ModelConfigError(
            f"{path.name}: unknown section(s) {sorted(unknown)}; use 'embedding' and 'llm'"
        )
    out: dict = {}
    for kind in KINDS:
        tasks = data.get(kind) or {}
        if not isinstance(tasks, dict):
            raise ModelConfigError(f"{path.name}: '{kind}' must map task names to models")
        for task, entry in tasks.items():
            if not isinstance(entry, dict):
                raise ModelConfigError(f"{path.name}: {kind}.{task} must be a mapping")
            out[(kind, str(task))] = (dict(entry), path.name)
    return out


def _legacy_knowledge(settings: Settings) -> dict | None:
    """The embedding.knowledge entry the pre-WIZ-32 EMBEDDING_* settings describe, if any."""
    provider = settings.embedding_provider.strip().lower()
    if not provider:
        return None
    entry: dict[str, Any] = {"provider": provider}
    if settings.embedding_dimensions:
        entry["dimensions"] = settings.embedding_dimensions
    if provider == "openai":
        entry.update(
            model=settings.embedding_model,
            base_url=settings.embedding_api_base_url,
            send_dimensions=settings.embedding_send_dimensions,
        )
    elif provider == "ollama":
        # EMBEDDING_MODEL defaults to an OpenAI model name; only use it if it was changed.
        model = settings.embedding_model
        entry["model"] = "nomic-embed-text:latest" if model == "text-embedding-3-small" else model
    return entry


def _parse_override(key: str, value: str) -> tuple[str, str, dict]:
    """MODEL_<KIND>_<TASK>=value -> (kind, task, entry)."""
    rest = key[len("MODEL_") :]
    for kind in KINDS:
        prefix = kind.upper() + "_"
        if rest.startswith(prefix) and len(rest) > len(prefix):
            task = rest[len(prefix) :].lower()
            break
    else:
        raise ModelConfigError(
            f"{key}: expected MODEL_EMBEDDING_<TASK> or MODEL_LLM_<TASK>, e.g. MODEL_LLM_CHAT_REPLY"
        )
    value = value.strip()
    if not value:
        raise ModelConfigError(f"{key} is empty; use provider:model, e.g. ollama:qwen3:4b-instruct")
    if value.startswith("{"):
        try:
            entry = json.loads(value)
        except ValueError as exc:
            raise ModelConfigError(f"{key} isn't valid JSON: {exc}") from exc
        if not isinstance(entry, dict):
            raise ModelConfigError(f"{key} must be a JSON object")
        return kind, task, entry
    provider, _, model = value.partition(":")
    entry = {"provider": provider.strip().lower()}
    if model.strip():
        entry["model"] = model.strip()
    return kind, task, entry


def _merge_override(current: dict | None, override: dict) -> dict:
    """Apply a provider:model override, keeping options that still apply."""
    if current is None or "model" not in override or len(override) > 2:
        return override  # JSON object or a bare provider: the override is the whole entry
    if str(current.get("provider", "")).lower() != override["provider"]:
        return override
    merged = dict(current)
    if merged.get("model") != override["model"]:
        for name in _MODEL_SPECIFIC:
            merged.pop(name, None)
    merged["model"] = override["model"]
    return merged


def _check_type(where: str, name: str, value: Any, expected: Any) -> None:
    types = expected if isinstance(expected, tuple) else (expected,)
    # bool is an int in Python; only accept it where bool is expected.
    if (isinstance(value, bool) and bool not in types) or not isinstance(value, types):
        names = " or ".join(t.__name__ for t in types)
        raise ModelConfigError(f"{where}: '{name}' must be {names}, got {value!r}")


def _spec(
    kind: str,
    task: str,
    entry: dict,
    source: str,
    anthropic_defaults: Mapping[str, Any] | None = None,
) -> ModelSpec:
    """Check one task's entry. `anthropic_defaults` fill options an anthropic entry leaves out."""
    where = f"{kind}.{task} ({source})"
    entry = dict(entry)
    provider = str(entry.pop("provider", "") or "").strip().lower()
    providers = _OPTIONS[kind]
    if not provider:
        raise ModelConfigError(f"{where}: 'provider' is required ({', '.join(providers)})")
    if provider not in providers:
        raise ModelConfigError(
            f"{where}: unknown provider {provider!r}; use one of {', '.join(providers)}"
        )
    allowed = providers[provider]
    unknown = set(entry) - set(allowed)
    if unknown:
        raise ModelConfigError(
            f"{where}: unknown option(s) {sorted(unknown)} for provider {provider!r}; "
            f"allowed: {', '.join(sorted(allowed)) or 'none'}"
        )
    for name, value in entry.items():
        _check_type(where, name, value, allowed[name])
    model = entry.pop("model", None)
    if (kind, provider) in _REQUIRES_MODEL and not model:
        raise ModelConfigError(f"{where}: 'model' is required for provider {provider!r}")
    if provider == "anthropic":
        for name, value in (anthropic_defaults or {}).items():
            entry.setdefault(name, value)
        effort = entry.get("effort")
        if effort is not None and effort not in ANTHROPIC_EFFORTS:
            raise ModelConfigError(
                f"{where}: 'effort' must be one of {', '.join(ANTHROPIC_EFFORTS)}, got {effort!r}"
            )
        for name in ("max_tokens", "timeout"):
            if name in entry and entry[name] <= 0:
                raise ModelConfigError(f"{where}: '{name}' must be positive")
    if kind == "embedding" and provider != "none":
        known = KNOWN_EMBEDDING_MODELS.get(str(model or "").split(":", 1)[0], {})
        for name, value in known.items():
            entry.setdefault(name, value)
        if provider in _PROVIDER_DEFAULT_DIMENSIONS:
            entry.setdefault("dimensions", _PROVIDER_DEFAULT_DIMENSIONS[provider])
        if "dimensions" not in entry:
            raise ModelConfigError(
                f"{where}: 'dimensions' is required for {model!r} (the length of its vectors)"
            )
        if entry["dimensions"] <= 0:
            raise ModelConfigError(f"{where}: 'dimensions' must be positive")
    if provider == "openai" and kind == "embedding":
        model = model or "text-embedding-3-small"
    return ModelSpec(kind, task, provider, model, entry, source)


def _anthropic_key(settings: Settings, key_env: str) -> str:
    """The API key an anthropic task uses: ANTHROPIC_API_KEY from settings, or `key_env`."""
    if key_env == ANTHROPIC_KEY_ENV:
        return settings.anthropic_api_key
    return os.environ.get(key_env, "")


def _anthropic_defaults(settings: Settings) -> dict[str, dict[str, Any]]:
    """Per-task options from the ANTHROPIC_* settings, checked (names the variable when wrong).

    chat_reply thinks at ANTHROPIC_CHAT_REPLY_EFFORT (low): at the model's default (medium) it
    could spend the whole max_tokens thinking and send no reply.
    """
    if settings.anthropic_max_tokens <= 0:
        raise ModelConfigError(
            f"ANTHROPIC_MAX_TOKENS must be positive, got {settings.anthropic_max_tokens}"
        )
    effort = settings.anthropic_chat_reply_effort
    if effort and effort not in ANTHROPIC_EFFORTS:
        raise ModelConfigError(
            f"ANTHROPIC_CHAT_REPLY_EFFORT must be one of {', '.join(ANTHROPIC_EFFORTS)} or empty, "
            f"got {effort!r}"
        )
    return {"chat_reply": {"effort": effort}} if effort else {}


def _check_keys(specs: Mapping[tuple[str, str], ModelSpec], settings: Settings) -> None:
    """Stop start-up when an anthropic task has no API key (names the variable, not the key).

    Tasks left on the shipped defaults only log a warning (WIZ-62): the app starts without a
    key for local work, and their calls fail as "model unavailable".
    """
    for spec in specs.values():
        if spec.provider != "anthropic":
            continue
        key_env = spec.options.get("api_key_env") or ANTHROPIC_KEY_ENV
        if not _anthropic_key(settings, key_env).strip():
            message = (
                f"{spec.kind}.{spec.task} ({spec.source}): {key_env} must be set to use "
                f"provider 'anthropic' ({spec.model})"
            )
            if spec.source == DEFAULT_CONFIG.name:
                log.warning("%s; its model calls will fail until it is set", message)
                continue
            raise ModelConfigError(message)


def load_registry(
    settings: Settings,
    *,
    transport: Any = None,
    anthropic_transport: Any = None,
    fastembed_factory: Any = None,
) -> ModelRegistry:
    """Read the default config, EMBEDDING_*, MODELS_CONFIG and MODEL_* overrides; check them.

    `transport` (an httpx transport) is used for every Ollama request, `anthropic_transport`
    (an httpx2 transport) for every Anthropic request, and `fastembed_factory` replaces
    fastembed's TextEmbedding; tests pass fakes.
    """
    entries = _read_yaml(DEFAULT_CONFIG)
    legacy = _legacy_knowledge(settings)
    if legacy is not None:
        entries[("embedding", "knowledge")] = (legacy, "EMBEDDING_PROVIDER")
    if settings.models_config.strip():
        user = _read_yaml(Path(settings.models_config.strip()))
        if legacy is not None and ("embedding", "knowledge") in user:
            log.warning(
                "MODELS_CONFIG sets embedding.knowledge, so EMBEDDING_PROVIDER=%s is ignored",
                settings.embedding_provider,
            )
        entries.update(user)
    for key, value in settings.model_overrides:
        kind, task, override = _parse_override(key, value)
        current = entries.get((kind, task), (None, ""))[0]
        entries[(kind, task)] = (_merge_override(current, override), key)
    defaults = _anthropic_defaults(settings)
    specs = {
        (kind, task): _spec(kind, task, entry, source, defaults.get(task, {}))
        for (kind, task), (entry, source) in entries.items()
    }
    for kind, tasks in REQUIRED_TASKS.items():
        for task in tasks:
            if (kind, task) not in specs:
                raise ModelConfigError(f"no model configured for required task {kind}.{task}")
    _check_keys(specs, settings)
    registry = ModelRegistry(
        specs,
        settings,
        transport=transport,
        anthropic_transport=anthropic_transport,
        fastembed_factory=fastembed_factory,
    )
    for spec in specs.values():
        log.info("model %s", spec.describe())
    return registry


class ModelRegistry:
    """Checked model specs per task, and the models built from them (built once, on first use)."""

    def __init__(
        self,
        specs: Mapping[tuple[str, str], ModelSpec],
        settings: Settings,
        *,
        transport: Any = None,
        anthropic_transport: Any = None,
        fastembed_factory: Any = None,
    ):
        """`specs` maps (kind, task) to its ModelSpec; use load_registry() to build one."""
        self._specs = dict(specs)
        self._settings = settings
        self._transport = transport
        self._anthropic_transport = anthropic_transport
        self._fastembed_factory = fastembed_factory
        self._built: dict[tuple[str, str], Any] = {}
        self._lock = threading.Lock()
        self.recorder: Any = None  # the LLM call log (WIZ-41); set with use_call_log()

    def use_call_log(self, recorder: Any) -> None:
        """Record every chat model call to `recorder` (an LLMCallRecorder; None stops)."""
        with self._lock:
            self.recorder = recorder
            for (kind, _task), model in self._built.items():
                if kind == "llm" and hasattr(model, "recorder"):
                    model.recorder = recorder

    def spec(self, kind: str, task: str) -> ModelSpec:
        """The spec for a task; ModelConfigError naming the known tasks if it has none."""
        try:
            return self._specs[(kind, task)]
        except KeyError:
            known = ", ".join(self.tasks(kind)) or "none"
            raise ModelConfigError(
                f"no {kind} model configured for task {task!r} (configured: {known})"
            ) from None

    def tasks(self, kind: str) -> list[str]:
        """Configured task names of one kind, sorted."""
        return sorted(t for k, t in self._specs if k == kind)

    def _get(self, kind: str, task: str, build):
        spec = self.spec(kind, task)
        with self._lock:
            if (kind, task) not in self._built:
                self._built[(kind, task)] = build(spec)
            return self._built[(kind, task)]

    def embedder(self, task: str) -> Embedder | None:
        """The embedder for a task, or None when its provider is "none"."""
        return self._get("embedding", task, self._build_embedder)

    def llm(self, task: str) -> ChatModel:
        """The chat model for a task, tagged with the task and the call log (WIZ-41)."""
        return self._get("llm", task, self._build_tagged_llm)

    def _build_tagged_llm(self, spec: ModelSpec) -> ChatModel:
        model = self._build_llm(spec)
        if hasattr(model, "recorder"):
            model.task = spec.task
            model.recorder = self.recorder
        return model

    def close(self) -> None:
        """Close the HTTP clients of the models built so far."""
        with self._lock:
            built, self._built = list(self._built.values()), {}
        for model in built:
            close = getattr(model, "close", None)
            if callable(close):
                close()

    def _build_embedder(self, spec: ModelSpec) -> Embedder | None:
        from ..ingestion import embeddings as emb

        o = dict(spec.options)
        document_prefix = o.pop("document_prefix", "")
        query_prefix = o.pop("query_prefix", "")
        s = self._settings
        embedder: Embedder
        if spec.provider == "none":
            return None
        if spec.provider == "hashing":
            embedder = emb.HashingEmbedder(o["dimensions"])
        elif spec.provider == "fastembed":
            embedder = emb.FastEmbedEmbedder(
                spec.model or "",
                o["dimensions"],
                cache_dir=o.get("cache_dir"),
                threads=o.get("threads"),
                batch_size=o.get("batch_size", 32),
                factory=self._fastembed_factory,
            )
        elif spec.provider == "ollama":
            embedder = emb.OllamaEmbedder(
                spec.model or "",
                o["dimensions"],
                o.get("base_url") or s.ollama_base_url,
                timeout=float(o.get("timeout") or s.ollama_timeout_seconds),
                batch_size=o.get("batch_size", 32),
                num_ctx=o.get("num_ctx"),
                transport=self._transport,
            )
        else:  # openai
            key_env = o.get("api_key_env")
            api_key = os.environ.get(key_env, "") if key_env else s.embedding_api_key
            base_url = o.get("base_url") or s.embedding_api_base_url
            if not api_key and "api.openai.com" in base_url:
                raise ModelConfigError(
                    f"embedding.{spec.task}: {key_env or 'EMBEDDING_API_KEY'} is required for "
                    "the openai provider"
                )
            embedder = emb.OpenAIEmbedder(
                api_key,
                model=spec.model or "text-embedding-3-small",
                dimensions=o["dimensions"],
                base_url=base_url,
                send_dimensions=o.get("send_dimensions", True),
                timeout=float(o.get("timeout", 30.0)),
                batch_size=o.get("batch_size", 64),
            )
        if document_prefix or query_prefix:
            embedder = emb.PrefixedEmbedder(embedder, document_prefix, query_prefix)
        return embedder

    def _build_llm(self, spec: ModelSpec) -> ChatModel:
        if spec.provider == "anthropic":
            return self._build_anthropic(spec)
        from .llm import ollama_chat_model

        o = dict(spec.options)
        base_url = o.pop("base_url", None) or self._settings.ollama_base_url
        timeout = float(o.pop("timeout", None) or self._settings.ollama_timeout_seconds)
        return ollama_chat_model(
            spec.model or "", base_url, timeout=timeout, transport=self._transport, **o
        )


    def _build_anthropic(self, spec: ModelSpec) -> ChatModel:
        from .llm import anthropic_chat_model

        o = dict(spec.options)
        s = self._settings
        key_env = o.pop("api_key_env", None) or ANTHROPIC_KEY_ENV
        return anthropic_chat_model(
            spec.model or "",
            api_key=_anthropic_key(s, key_env),
            timeout=float(o.pop("timeout", None) or s.anthropic_timeout_seconds),
            max_tokens=o.pop("max_tokens", None) or s.anthropic_max_tokens,
            max_retries=o.pop("max_retries", ANTHROPIC_DEFAULT_MAX_RETRIES),
            transport=self._anthropic_transport,
            **o,
        )


_default: ModelRegistry | None = None
_default_lock = threading.Lock()


def use_registry(registry: ModelRegistry | None) -> None:
    """Make `registry` the one get_embedder/get_llm use (create_app calls this)."""
    global _default
    with _default_lock:
        _default = registry


def default_registry() -> ModelRegistry:
    """The registry create_app set, or one loaded from the environment on first use."""
    global _default
    with _default_lock:
        if _default is None:
            from ..config import Settings

            _default = load_registry(Settings.from_env())
        return _default


def get_embedder(task: str) -> Embedder | None:
    """The embedder configured for `task` (e.g. "knowledge"); None if its provider is "none"."""
    return default_registry().embedder(task)


def get_llm(task: str) -> ChatModel:
    """The chat model configured for `task` (e.g. "chat_reply")."""
    return default_registry().llm(task)
