"""Who and what a model call was for, and how the LLM call log hears about it (WIZ-41).

Purpose:
    Every chat model call goes through LangChainChatModel (ai/llm.py), which records it to the
    LLM call log when its registry has a recorder. The wrapper knows the provider, model, task,
    the messages and the reply, but not which business, page or conversation the call was for.
    The callers set that here, once, with a contextvars context:

        with llm_call_context(business_id=..., source="ask", admin_user_id=...):
            answer_question(...)

    contextvars follow the code into threads only when the work is submitted with
    contextvars.copy_context().run, which invoke_with_timeout (prompting.py) does.

    CallCapture lets the code that runs a call watch it: invoke_with_timeout opens one so it can
    mark a call it gave up on as a timeout (and the wrapper then records the late answer as
    "late" on the same row), and answer_question opens one to learn the call id it links from
    knowledge_questions.

    Nothing here touches the database: the recorder (wizbot_admin.llm_log.LLMCallRecorder) does.

How it is used:
    Routers wrap answer_question and the summariser in llm_call_context(...);
    with_llm_call_context(fn, ...) does the same for a background task. The wrapper calls
    current_context() and current_captures() when a call starts.

Contents:
    SOURCES: where calls come from (ask, auto_reply, summary, summary_refresh, availability:
        reading stay dates for an availability check, WIZ-47; retry: an admin resent a logged
        call from its LLM call page, WIZ-66; handoff: the check for a customer who needs a
        person, WIZ-77).
    CallContext, llm_call_context(**fields), current_context(), with_llm_call_context(fn, ...).
    CallRecord: one call as the wrapper saw it (request, reply, tokens, timings, status).
    CallRecorder: what the wrapper needs from a recorder (record, mark_timeout).
    CallCapture, capture(timeout): watch the calls made inside a block.
    current_captures(): the captures open around the current code.
"""

from __future__ import annotations

import contextvars
import functools
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

SOURCES = (
    "ask",
    "auto_reply",
    "summary",
    "summary_refresh",
    "availability",
    "retry",
    "handoff",
)


@dataclass(frozen=True)
class CallContext:
    """What a model call is for: set by the caller, read by the wrapper."""

    business_id: str | None = None
    source: str | None = None
    conversation_id: str | None = None
    contact_id: str | None = None
    stage: str | None = None
    admin_user_id: str | None = None
    retry_of: str | None = None  # WIZ-66: the logged call a "retry" call resent


_context: contextvars.ContextVar[CallContext] = contextvars.ContextVar(
    "llm_call_context", default=CallContext()
)
_captures: contextvars.ContextVar[tuple[CallCapture, ...]] = contextvars.ContextVar(
    "llm_call_captures", default=()
)


@contextmanager
def llm_call_context(**fields: Any) -> Iterator[CallContext]:
    """Set fields of the call context for the block; fields left out keep the outer value."""
    values = {k: (str(v) if v is not None else None) for k, v in fields.items()}
    token = _context.set(replace(_context.get(), **values))
    try:
        yield _context.get()
    finally:
        _context.reset(token)


def current_context() -> CallContext:
    """The call context set around the current code (empty fields when none was set)."""
    return _context.get()


def with_llm_call_context(fn: Callable[..., Any], **fields: Any) -> Callable[..., Any]:
    """`fn` wrapped so it runs inside llm_call_context(**fields), e.g. for a background task."""

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        with llm_call_context(**fields):
            return fn(*args, **kwargs)

    return run


# Stop reasons that mean the model hit its output token limit and the reply was cut off:
# Anthropic "max_tokens", Ollama done_reason "length", OpenAI-style finish_reason "length".
LENGTH_STOP_REASONS = frozenset({"max_tokens", "length"})


def is_length_stop(stop_reason: str | None) -> bool:
    """True if `stop_reason` says the reply stopped at the max_tokens limit (WIZ-55)."""
    return (stop_reason or "").strip().lower() in LENGTH_STOP_REASONS


@dataclass
class CallRecord:
    """One model call as the wrapper saw it. The recorder turns it into an llm_calls row."""

    provider: str
    model: str
    task: str | None
    request_messages: list[dict[str, str]]
    request_params: dict[str, Any]
    context: CallContext
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started: float = field(default_factory=time.monotonic)
    finished_at: datetime | None = None
    duration_ms: int | None = None
    status: str = "ok"  # ok | max_tokens | error | timeout | late
    error: str | None = None
    response_text: str | None = None
    response_model: str | None = None
    stop_reason: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    captures: tuple[CallCapture, ...] = ()

    def finish(self, status: str) -> None:
        """Stamp the end time and duration (request to last token)."""
        self.status = status
        self.finished_at = datetime.now(UTC)
        self.duration_ms = int((time.monotonic() - self.started) * 1000)


class CallRecorder(Protocol):
    """Where the wrapper sends finished calls (wizbot_admin.llm_log.LLMCallRecorder)."""

    enabled: bool

    def record(self, call: CallRecord) -> None:
        """Save a finished call (insert, or update the row a timeout already wrote)."""

    def mark_timeout(self, call: CallRecord, elapsed_ms: int) -> None:
        """Save a call its caller gave up on, unless it already finished."""


class CallCapture:
    """The calls started inside one capture() block, and whether the caller gave up on them."""

    def __init__(self, timeout: float | None = None) -> None:
        """`timeout` is the caller's own limit, recorded with each call's params."""
        self.timeout = timeout
        self.calls: list[tuple[CallRecord, CallRecorder]] = []
        self.gave_up = False
        self._lock = threading.Lock()

    def add(self, call: CallRecord, recorder: CallRecorder) -> None:
        """The wrapper registers each call it starts."""
        with self._lock:
            self.calls.append((call, recorder))

    @property
    def last_id(self) -> str | None:
        """The id of the newest call started in this block, if any."""
        with self._lock:
            return self.calls[-1][0].id if self.calls else None

    def give_up(self, elapsed_ms: int) -> None:
        """The caller stopped waiting: record its unfinished calls as timeouts now."""
        with self._lock:
            self.gave_up = True
            calls = list(self.calls)
        for call, recorder in calls:
            recorder.mark_timeout(call, elapsed_ms)


@contextmanager
def capture(timeout: float | None = None) -> Iterator[CallCapture]:
    """Watch the model calls made inside the block (nested captures each see them)."""
    cap = CallCapture(timeout)
    token = _captures.set((*_captures.get(), cap))
    try:
        yield cap
    finally:
        _captures.reset(token)


def current_captures() -> tuple[CallCapture, ...]:
    """The captures open around the current code, outermost first."""
    return _captures.get()
