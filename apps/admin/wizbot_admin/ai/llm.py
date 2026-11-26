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
    Tests run ollama_chat_model() on an httpx.MockTransport and anthropic_chat_model() on an
    httpx2.MockTransport (the Anthropic SDK's HTTP client), or wrap a LangChain fake model.

Contents:
    LLMError: the model failed, timed out or couldn't be reached.
    ChatModel: the interface (name, invoke, stream).
    LangChainChatModel: a ChatModel over any LangChain chat model.
    ollama_chat_model(...): a LangChainChatModel over langchain_ollama.ChatOllama.
    anthropic_chat_model(...): a LangChainChatModel over langchain_anthropic.ChatAnthropic (WIZ-35).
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
        anthropic_error = _anthropic_error(self.name, exc)
        if anthropic_error is not None:
            return anthropic_error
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


def _anthropic_error(name: str, exc: Exception) -> LLMError | None:
    """An LLMError for an Anthropic SDK failure, or None if `exc` isn't one.

    The messages name the model and the status, never the request headers, so the API key can't
    end up in a log or on the Ask page.
    """
    try:
        import anthropic
    except ImportError:  # pragma: no cover - langchain-anthropic depends on it
        return None
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError(f"{name} timed out")
    if isinstance(exc, anthropic.AuthenticationError):
        return LLMError(f"{name} rejected the API key (401); check ANTHROPIC_API_KEY")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return LLMError(f"{name} refused the request (403); check the API key's permissions")
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError(f"{name} is rate limited (429); try again shortly")
    if isinstance(exc, anthropic.APIStatusError):
        return LLMError(f"{name} returned {exc.status_code}: {_anthropic_message(exc)}")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError(f"{name} couldn't be reached")
    return None


def _anthropic_message(exc: Any) -> str:
    """The error message from an Anthropic error response body, if it has one."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    return type(exc).__name__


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


def anthropic_chat_model(
    model: str,
    *,
    api_key: str,
    timeout: float = 20.0,
    max_tokens: int = 1024,
    max_retries: int = 1,
    transport: Any = None,
    **options: Any,
) -> LangChainChatModel:
    """A ChatModel over ChatAnthropic (WIZ-35), e.g. model="claude-haiku-5-5".

    `timeout` is per request and `max_retries` low, so the SDK gives up before the caller's own
    timeout (ANSWER_TIMEOUT_SECONDS). `options` are ChatAnthropic fields: `effort` and
    `base_url`. No temperature, top_p or top_k: current Claude models reject them with a 400.
    `transport` is an httpx2 transport for the Anthropic SDK's HTTP client; tests pass a mock.
    """
    from langchain_anthropic import ChatAnthropic

    kwargs: dict[str, Any] = dict(options)
    if transport is not None:
        import httpx2

        kwargs["http_client"] = httpx2.Client(transport=transport, timeout=timeout)
    chat = ChatAnthropic(
        model=model,
        api_key=api_key,
        timeout=timeout,
        max_tokens=max_tokens,
        max_retries=max_retries,
        **kwargs,
    )
    return LangChainChatModel(chat, model, provider="anthropic")
