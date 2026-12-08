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

    How the line joins the reply (WIZ-52: Naveen, "say welcome to the new user, and follow
    with an answer if available"; no "How may I assist you?" when they already asked):
        answered: the welcome without its closing question (short_welcome: "Welcome to Grand
            Beach Villa."), a blank line, then the answer.
        nothing_relevant / no_answer to a bare greeting ("Hi", "Good morning"): the whole
            welcome line alone, status "greeted", instead of services/api's fallback text.
        nothing_relevant / no_answer / availability_unconfirmed to a real question: status
            unchanged, so services/api sends its fallback; fallback_greeting() gives the short
            welcome, which services/api puts in front of it.
        anything else (timeout, unavailable): unchanged, so services/api retries; the retry is
            still a first reply.
    The model is told the (short) welcome is already there (answering.opening_note), so it
    doesn't greet the customer a second time.

How it is used:
    routers/internal.py calls business_greeting(), should_greet() and greet() around
    answering.answer_question; routers/chats.py shows and saves the setting with
    business_greeting_setting() and clean_greeting().

Contents:
    DEFAULT_GREETING, MAX_GREETING_CHARS, GREET_STATUSES: the vocabulary.
    clean_greeting(raw): one line, whitespace collapsed, cut to MAX_GREETING_CHARS.
    business_greeting(stored, default): the line to use ("" for none).
    should_greet(first_reply, stage): whether this reply opens with the line.
    short_welcome(greeting): the line without a closing question.
    is_bare_greeting(question): "Hi", "Hello there!", "Good morning".
    greet(status, text, greeting, question): the reply status and text with the line added.
    fallback_greeting(status, greeting, question): the welcome to put before the fallback.
"""

from __future__ import annotations

import re

DEFAULT_GREETING = "Welcome to Grand Beach Villa. How may I assist you?"
MAX_GREETING_CHARS = 300
# Answer statuses whose reply becomes the welcome line alone (for a bare greeting).
GREET_STATUSES = ("nothing_relevant", "no_answer")
# Answer statuses services/api answers with its fallback text (the short welcome goes first).
FALLBACK_STATUSES = ("nothing_relevant", "no_answer", "availability_unconfirmed")
_SENTENCES = re.compile(r"(?<=[.!?])\s+")
_BARE_GREETING = re.compile(
    r"^(?:hi+|hello+|hey+|hiya|hai|helo|namaste|namaskar|greetings|good\s+(?:morning|"
    r"afternoon|evening|day))(?:\s+(?:there|team|all|everyone|sir|madam|guys))?$"
)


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


def short_welcome(greeting: str) -> str:
    """The welcome line without its closing question, for when something follows it:
    "Welcome to Grand Beach Villa. How may I assist you?" -> "Welcome to Grand Beach Villa."
    A line that is only a question, or has none at the end, is kept whole."""
    parts = [p for p in _SENTENCES.split(greeting.strip()) if p]
    if len(parts) > 1 and parts[-1].endswith("?"):
        return " ".join(parts[:-1])
    return greeting.strip()


def is_bare_greeting(question: str) -> bool:
    """Whether the customer only said hello ("Hi", "Hello there!", "Good morning 🙂"), so the
    whole welcome line, question included, is the right reply. "" counts as one."""
    words = " ".join(re.sub(r"[^a-z\s]", " ", str(question or "").lower()).split())
    return not words or bool(_BARE_GREETING.match(words))


def greet(status: str, text: str, greeting: str, question: str = "") -> tuple[str, str]:
    """(status, reply text) with the welcome added; unchanged when greeting is "".

    An answer gets the short welcome in front. Nothing to answer gives the whole line alone
    ("greeted") only when the customer just said hello; a real question keeps its status so
    services/api sends the fallback (with fallback_greeting() in front)."""
    if not greeting:
        return status, text
    if status == "answered" and text.strip():
        return status, f"{short_welcome(greeting)}\n\n{text.strip()}"
    if status in GREET_STATUSES and is_bare_greeting(question):
        return "greeted", greeting
    return status, text


def fallback_greeting(status: str, greeting: str, question: str = "") -> str:
    """The welcome services/api puts in front of its fallback text for this first reply, or
    "" (no greeting, not a fallback status, or a bare greeting already "greeted")."""
    if not greeting or status not in FALLBACK_STATUSES:
        return ""
    if status in GREET_STATUSES and is_bare_greeting(question):
        return ""
    return short_welcome(greeting)
