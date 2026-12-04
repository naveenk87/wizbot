"""The welcome line that opens a business's first WhatsApp reply to a new enquirer (WIZ-42).

Purpose:
    Naveen asked for the first reply to a new customer to open with exactly "Welcome to Grand
    Beach Villa. How may I assist you?". The line is added by code, never written by the model,
    so it is always word for word. Each business can change it on the Chats page; the text is
    stored in businesses.greeting. NULL (never set) means the server default, REPLY_GREETING
    (Settings.reply_greeting); an empty string means no welcome line for that business.

    A reply is a first reply when services/api has no outbound message in the conversation yet
    (it sends first_reply in POST /internal/replies). Only enquirers are greeted (or customers
    with no stage, when stages are off): a booked guest the admin set up before they wrote
    gets a normal reply.

    How the line joins the reply:
        answered: the welcome line, a blank line, then the answer.
        nothing_relevant / no_answer: the welcome line alone, status "greeted" (a first "Hi"
            finds nothing in the knowledge, and the welcome line is the right reply to it),
            instead of services/api's fallback text.
        anything else (timeout, unavailable): unchanged, so services/api retries; the retry is
            still a first reply.
    The model is told the welcome line is already there (answering.stage_section's opening
    note), so it doesn't greet the customer a second time.

How it is used:
    routers/internal.py calls business_greeting(), should_greet() and greet() around
    answering.answer_question; routers/chats.py shows and saves the setting with
    business_greeting_setting() and clean_greeting().

Contents:
    DEFAULT_GREETING, MAX_GREETING_CHARS, GREET_STATUSES: the vocabulary.
    clean_greeting(raw): one line, whitespace collapsed, cut to MAX_GREETING_CHARS.
    business_greeting(stored, default): the line to use ("" for none).
    should_greet(first_reply, stage): whether this reply opens with the line.
    greet(status, text, greeting): the reply status and text with the line added.
"""

from __future__ import annotations

DEFAULT_GREETING = "Welcome to Grand Beach Villa. How may I assist you?"
MAX_GREETING_CHARS = 300
# Answer statuses whose reply becomes the welcome line alone.
GREET_STATUSES = ("nothing_relevant", "no_answer")


def clean_greeting(raw: str | None) -> str:
    """The greeting as one line: whitespace collapsed, at most MAX_GREETING_CHARS."""
    return " ".join(str(raw or "").split())[:MAX_GREETING_CHARS]


def business_greeting(stored: str | None, default: str = DEFAULT_GREETING) -> str:
    """The welcome line for a business: its own (stored) text, the default when it has never
    set one (None), or "" when it turned the line off (stored as "")."""
    return clean_greeting(default if stored is None else stored)


def should_greet(first_reply: bool, stage: str | None) -> bool:
    """Whether the reply opens with the welcome line: the conversation's first reply, to an
    enquirer (or with no stage, when stages are off)."""
    return bool(first_reply) and stage in (None, "enquirer")


def greet(status: str, text: str, greeting: str) -> tuple[str, str]:
    """(status, reply text) with the welcome line added; unchanged when greeting is ""."""
    if not greeting:
        return status, text
    if status == "answered" and text.strip():
        return status, f"{greeting}\n\n{text.strip()}"
    if status in GREET_STATUSES:
        return "greeted", greeting
    return status, text
