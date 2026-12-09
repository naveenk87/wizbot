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

    LLM call log (WIZ-41): the wrapper is the one place every chat model call passes, so it
    records each call when it has a `recorder` (the registry gives every model it builds the
    app's LLMCallRecorder, and tags it with its `task`). It keeps LangChain's AIMessage for the
    tokens, stop reason and served model, adds the caller's context (ai/call_log.py) and
    hands a CallRecord to the recorder. Recording never changes the reply or the exception: a
    recorder failure is logged by type only, never with prompt text, and swallowed.

Contents:
    LLMError: the model failed, timed out or couldn't be reached.
    ChatModel: the interface (name, invoke, stream).
    LangChainChatModel: a ChatModel over any LangChain chat model.
    ollama_chat_model(...): a LangChainChatModel over langchain_ollama.ChatOllama.
    anthropic_chat_model(...): a LangChainChatModel over langchain_anthropic.ChatAnthropic (WIZ-35).
    safe_params(params): request options without keys, headers or clients (for the call log).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Protocol

import httpx

from . import call_log
from .call_log import CallRecord, CallRecorder

Messages = str | Sequence[Any]

log = logging.getLogger("wizbot_admin.ai")

# Never recorded with a call: credentials, headers, HTTP clients and endpoints.
_UNSAFE_PARAMS = {
    "api_key",
    "anthropic_api_key",
    "headers",
    "default_headers",
    "http_client",
    "client_kwargs",
    "transport",
    "base_url",
    "auth",
}


def safe_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """`params` without credentials, headers, clients or URLs, as JSON-friendly values."""
    out: dict[str, Any] = {}
    for key, value in params.items():
        lowered = key.lower()
        if lowered in _UNSAFE_PARAMS or "secret" in lowered or "password" in lowered:
            continue
        if lowered.endswith("_key") or lowered.endswith("header"):
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            out[key] = value
    return out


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

    def __init__(
        self,
        langchain_model: Any,
        name: str,
        provider: str = "",
        *,
        params: Mapping[str, Any] | None = None,
        task: str | None = None,
        recorder: CallRecorder | None = None,
    ):
        """`name` is the model name shown in logs and recorded with results. `params` are the
        options it was built with (recorded with each call after safe_params), `task` the
        registry task it serves, and `recorder` the LLM call log (None records nothing)."""
        self.langchain = langchain_model
        self.name = name
        self.provider = provider
        self.params = safe_params(params or {})
        self.task = task
        self.recorder = recorder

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
        call = self._start(prepared)
        try:
            result = self.langchain.invoke(prepared)
        except Exception as exc:  # noqa: BLE001 - one error type for every provider failure
            error = self._error(exc)
            self._finish(call, None, error)
            raise error from exc
        self._finish(call, result, None)
        return _text(result.content)

    def stream(self, messages: Messages) -> Iterator[str]:
        """Reply text pieces as they arrive (empty pieces skipped)."""
        prepared = self._messages(messages)
        call = self._start(prepared)
        total: Any = None
        try:
            for chunk in self.langchain.stream(prepared):
                total = chunk if total is None else total + chunk
                piece = _text(chunk.content)
                if piece:
                    yield piece
        except GeneratorExit:
            self._finish(call, total, LLMError(f"{self.name} stream closed before the end"))
            raise
        except Exception as exc:  # noqa: BLE001 - one error type for every provider failure
            error = self._error(exc)
            self._finish(call, total, error)
            raise error from exc
        self._finish(call, total, None)

    # ----- LLM call log (WIZ-41) -----

    def _start(self, prepared: list) -> CallRecord | None:
        """A CallRecord for this call, registered with the open captures; None if not logging."""
        recorder = self.recorder
        if recorder is None or not getattr(recorder, "enabled", True):
            return None
        try:
            captures = call_log.current_captures()
            params = dict(self.params)
            timeouts = [c.timeout for c in captures if c.timeout is not None]
            if timeouts:
                params["caller_timeout"] = min(timeouts)
            call = CallRecord(
                provider=self.provider,
                model=self.name,
                task=self.task,
                request_messages=[
                    {"role": str(getattr(m, "type", "")), "content": _text(m.content)}
                    for m in prepared
                ],
                request_params=params,
                context=call_log.current_context(),
                captures=captures,
            )
            for cap in captures:
                cap.add(call, recorder)
            return call
        except Exception as exc:  # noqa: BLE001 - the log must never break a reply
            log.warning("llm call log: could not start a record (%s)", type(exc).__name__)
            return None

    def _finish(self, call: CallRecord | None, message: Any, error: LLMError | None) -> None:
        """Fill in the reply, tokens and status, and hand the call to the recorder."""
        if call is None or self.recorder is None:
            return
        try:
            gave_up = any(c.gave_up for c in call.captures)
            if message is not None:
                _read_reply(call, message)
            if gave_up:
                status = "late"
            elif error is not None:
                status = "error"
            elif call_log.is_length_stop(call.stop_reason):
                status = "max_tokens"
            else:
                status = "ok"
            call.finish(status)
            if error is not None:
                call.error = str(error)
            self.recorder.record(call)
        except Exception as exc:  # noqa: BLE001 - the log must never break a reply
            log.warning("llm call log: could not record a call (%s)", type(exc).__name__)

    def close(self) -> None:
        """Close the underlying HTTP client, if the model holds one."""
        client = getattr(self.langchain, "_client", None)
        close = getattr(client, "close", None)
        if callable(close):
            close()


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _read_reply(call: CallRecord, message: Any) -> None:
    """Copy the raw text, tokens, stop reason and served model from a LangChain AIMessage."""
    call.response_text = _text(getattr(message, "content", ""))
    usage = getattr(message, "usage_metadata", None) or {}
    meta = getattr(message, "response_metadata", None) or {}
    call.input_tokens = _int_or_none(usage.get("input_tokens"))
    call.output_tokens = _int_or_none(usage.get("output_tokens"))
    call.total_tokens = _int_or_none(usage.get("total_tokens"))
    # Ollama's own counts, when LangChain didn't turn them into usage_metadata.
    if call.input_tokens is None:
        call.input_tokens = _int_or_none(meta.get("prompt_eval_count"))
    if call.output_tokens is None:
        call.output_tokens = _int_or_none(meta.get("eval_count"))
    if (
        call.total_tokens is None
        and call.input_tokens is not None
        and call.output_tokens is not None
    ):
        call.total_tokens = call.input_tokens + call.output_tokens
    details = usage.get("input_token_details") or {}
    call.cache_read_tokens = _int_or_none(details.get("cache_read"))
    call.cache_write_tokens = _int_or_none(details.get("cache_creation"))
    served = meta.get("model") or meta.get("model_name")
    call.response_model = str(served) if served else None
    stop = meta.get("stop_reason") or meta.get("done_reason") or meta.get("finish_reason")
    call.stop_reason = str(stop) if stop else None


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
    params = {"timeout": timeout, **options}
    return LangChainChatModel(chat, model, provider="ollama", params=params)


def anthropic_chat_model(
    model: str,
    *,
    api_key: str,
    timeout: float = 20.0,
    max_tokens: int = 2048,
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
    params = {"timeout": timeout, "max_tokens": max_tokens, "max_retries": max_retries, **options}
    return LangChainChatModel(chat, model, provider="anthropic", params=params)
