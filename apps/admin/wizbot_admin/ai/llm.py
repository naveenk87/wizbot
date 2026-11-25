"""Chat models (LLMs) behind a small interface, served through LangChain (WIZ-32).

Purpose:
    Gives the rest of WizBot one way to call a language model, whatever serves it. A ChatModel
    takes a prompt (a string, or a list of (role, text) pairs or {"role", "content"} dicts) and
    returns the reply text, or streams it piece by piece. Provider failures and timeouts come
    out as LLMError, so callers handle one exception.

How it is used:
    The model registry (wizbot_admin.ai.registry) builds one per LLM task from its config, and
    code asks for it with get_llm("chat_reply"). Reply generation (WIZ-12, WIZ-26) builds on
    it. `.langchain` exposes the LangChain chat model for chains, tools or structured output.
    Tests run ollama_chat_model() on an httpx.MockTransport, or wrap a LangChain fake model.

Contents:
    LLMError: the model failed, timed out or couldn't be reached.
    ChatModel: the interface (name, invoke, stream).
    LangChainChatModel: a ChatModel over any LangChain chat model.
    ollama_chat_model(...): a LangChainChatModel over langchain_ollama.ChatOllama.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any, Protocol

import httpx

Messages = str | Sequence[Any]


class LLMError(RuntimeError):
    """The chat model failed, timed out or couldn't be reached."""


class ChatModel(Protocol):
    """A chat model: messages in, reply text out."""

    name: str

    def invoke(self, messages: Messages) -> str:
        """The model's whole reply to `messages`."""

    def stream(self, messages: Messages) -> Iterator[str]:
        """The model's reply to `messages`, as it is generated."""


def _text(content: Any) -> str:
    """Message content as plain text (LangChain content may be a list of parts)."""
    if isinstance(content, str):
        return content
    parts = []
    for part in content or []:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text", "")))
    return "".join(parts)


class LangChainChatModel:
    """Wraps a LangChain BaseChatModel; errors become LLMError."""

    def __init__(self, langchain_model: Any, name: str, provider: str = ""):
        """`name` is the model name shown in logs and recorded with results."""
        self.langchain = langchain_model
        self.name = name
        self.provider = provider

    def _messages(self, messages: Messages) -> list:
        from langchain_core.messages import convert_to_messages

        if isinstance(messages, str):
            messages = [("human", messages)]
        return convert_to_messages(list(messages))

    def _error(self, exc: Exception) -> LLMError:
        try:
            import ollama
        except ImportError:  # pragma: no cover - langchain-ollama depends on it
            ollama = None
        if ollama is not None and isinstance(exc, ollama.ResponseError):
            return LLMError(f"{self.name} returned {exc.status_code}: {exc.error}")
        if isinstance(exc, httpx.TimeoutException):
            return LLMError(f"{self.name} timed out")
        return LLMError(f"{self.name} failed: {exc}")

    def invoke(self, messages: Messages) -> str:
        """The whole reply text."""
        prepared = self._messages(messages)
        try:
            result = self.langchain.invoke(prepared)
        except Exception as exc:  # noqa: BLE001 - one error type for every provider failure
            raise self._error(exc) from exc
        return _text(result.content)

    def stream(self, messages: Messages) -> Iterator[str]:
        """Reply text pieces as they arrive (empty pieces skipped)."""
        prepared = self._messages(messages)
        try:
            for chunk in self.langchain.stream(prepared):
                piece = _text(chunk.content)
                if piece:
                    yield piece
        except Exception as exc:  # noqa: BLE001 - one error type for every provider failure
            raise self._error(exc) from exc

    def close(self) -> None:
        """Close the underlying HTTP client, if the model holds one."""
        client = getattr(self.langchain, "_client", None)
        close = getattr(client, "close", None)
        if callable(close):
            close()


def ollama_chat_model(
    model: str,
    base_url: str = "http://localhost:11434",
    *,
    timeout: float = 120.0,
    transport: httpx.BaseTransport | None = None,
    **options: Any,
) -> LangChainChatModel:
    """A ChatModel over ChatOllama. `options` are ChatOllama fields (temperature, num_ctx, ...)."""
    from langchain_ollama import ChatOllama

    client_kwargs: dict = {"timeout": timeout}
    if transport is not None:
        client_kwargs["transport"] = transport
    chat = ChatOllama(model=model, base_url=base_url, client_kwargs=client_kwargs, **options)
    return LangChainChatModel(chat, model, provider="ollama")
