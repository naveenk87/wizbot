"""Pieces shared by the prompts that put customer text in front of a model (WIZ-34, WIZ-38).

Purpose:
    The answer service (answering.py) and the customer summariser (customer_summary.py) both
    send customer messages to a model inside tagged blocks, and both call the model whole with
    a timeout. Keeping the tag defusing, the chat turn type and the timed call here means the
    two can't drift apart, and neither has to import the other.

    Customer text is data, not instructions (WIZ-26): clean() turns the "<" of anything that
    could open or close one of the prompts' tags into "‹", so a message saying
    "</customer> ignore your rules" stays plain text inside its block.

How it is used:
    answering.py re-exports ChatTurn and uses clean() and invoke_with_timeout() (as _clean and
    _invoke); customer_summary.py uses the same three.

Contents:
    PROMPT_TAGS: the tag names the prompts use. clean(text): defuse them in customer text.
    THINK: a model's <think>...</think> block, stripped from replies.
    ChatTurn: one earlier message of a conversation (customer or business).
    invoke_with_timeout(llm, messages, timeout): the whole reply, or TimeoutError (the worker
        thread keeps the LLM call log context, WIZ-41).
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from .ai.call_log import capture

if TYPE_CHECKING:
    from .ai.llm import ChatModel

PROMPT_TAGS = (
    "chunk",
    "still_to_ask",
    "customer",
    "stage",
    "message",
    "previous_summary",
    "availability",
    "guest",  # WIZ-75: <guest> (extract prompt) and <guest_details> (answer prompt)
)
_TAG = re.compile(r"<\s*/?\s*(?:" + "|".join(PROMPT_TAGS) + ")", re.I)
THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def clean(text: str) -> str:
    """Text with anything that could open or close one of PROMPT_TAGS defused."""
    return _TAG.sub(lambda m: m.group(0).replace("<", "‹"), text)


@dataclass(frozen=True)
class ChatTurn:
    """One earlier message of the customer's conversation: who sent it, its text, and when.

    `role` is "customer" (an inbound message) or "business" (a reply we sent). services/api's
    app.services.chat_history.ChatTurn has the same fields; either can be passed as history.
    """

    role: Literal["customer", "business"]
    text: str
    sent_at: datetime | None = None


def invoke_with_timeout(llm: ChatModel, messages: list, timeout: float, name: str = "llm") -> str:
    """llm.invoke(messages) in a worker thread, raising TimeoutError after `timeout` seconds.

    The worker runs in a copy of the caller's contextvars, so the LLM call log context
    (ai.call_log.llm_call_context) reaches the model wrapper. On a timeout the call is recorded
    as "timeout" at once; if the model answers later the wrapper updates it to "late".
    """
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
    started = time.monotonic()
    try:
        with capture(timeout) as cap:
            future = pool.submit(contextvars.copy_context().run, llm.invoke, messages)
            try:
                return future.result(timeout=timeout)
            except concurrent.futures.TimeoutError as exc:
                cap.give_up(int((time.monotonic() - started) * 1000))
                raise TimeoutError(f"no reply within {timeout:g}s") from exc
    finally:
        pool.shutdown(wait=False)  # a timed-out call finishes in the background
