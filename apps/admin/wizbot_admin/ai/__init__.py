"""Models for WizBot: embedders and chat models, chosen per task by config (WIZ-32).

Purpose:
    One place that decides which provider and model each task uses. Code asks by task name,
    get_embedder("knowledge") or get_llm("chat_reply"), and never names a provider or model.
    The default config runs everything on Ollama through LangChain (nomic-embed-text:latest
    for embeddings, qwen3:4b-instruct for chat); MODELS_CONFIG and MODEL_<KIND>_<TASK>
    environment variables change it per task.

How it is used:
    main.create_app calls load_registry(settings) at start-up (invalid config stops the app)
    and use_registry() so get_embedder/get_llm use it. See registry.py for the config format
    and precedence, and llm.py for the ChatModel interface.

Contents:
    Re-exports get_embedder, get_llm, load_registry, use_registry, default_registry,
    ModelRegistry, ModelSpec, ModelConfigError, ChatModel, LLMError.
"""

from .llm import ChatModel, LLMError
from .registry import (
    ModelConfigError,
    ModelRegistry,
    ModelSpec,
    default_registry,
    get_embedder,
    get_llm,
    load_registry,
    use_registry,
)

__all__ = [
    "ChatModel",
    "LLMError",
    "ModelConfigError",
    "ModelRegistry",
    "ModelSpec",
    "default_registry",
    "get_embedder",
    "get_llm",
    "load_registry",
    "use_registry",
]
