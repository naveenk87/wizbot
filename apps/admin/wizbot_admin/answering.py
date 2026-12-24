"""Answers from a business's knowledge with the LLM, returned whole (WIZ-34).

Purpose:
    One shared answer service: the Ask page uses it now, and WhatsApp auto-replies (WIZ-12) will
    use exactly the same code. It searches the business's knowledge with the existing retriever,
    drops chunks under a relevance cutoff (and skips the LLM when none are left), packs at most
    top_k chunks into a token budget, asks the "answer" model with a grounded prompt, and returns
    the whole answer in one result. Nothing is streamed: a WhatsApp message is sent complete, so
    the admin sees answers the way a customer will.

    It has no web or request dependencies: it takes a database session, a business id, the
    question and the retriever, so it can move to a shared package for services/api later.

    Chat history (WIZ-36): a WhatsApp follow-up ("And for kids?") only makes sense with the
    earlier messages, so the caller can pass the conversation's recent turns as `history`
    (ChatTurn, oldest first, the current message excluded). answer_question never reads the
    messages table itself: services/api loads them with app.services.chat_history.recent_history
    (WIZ-12 wires it in). The turns are trimmed to CHAT_HISTORY_MESSAGES and CHAT_HISTORY_TOKENS
    (oldest dropped first), sent as customer/business (human/ai) messages between the system
    rules and the final question, and the retrieval query becomes the previous customer turn(s)
    plus the question. With no history (the Ask page) prompt, query and results are as before.
    Customer stages (WIZ-39): the caller can pass the customer's `stage` (enquirer, booked,
    staying, past; services/api stores it and only the admin or the date job changes it). The
    stage picks a section from ai/stages/<stage>.yaml that goes into the system message before
    the shared rules, so tone and goal change but the grounding rules can't. For enquirers with
    a customer summary (`customer`, WIZ-38) a <still_to_ask> line lists the details the
    summary lacks. No stage (the Ask page by default) leaves the prompt exactly as before; an
    unknown stage is answered as enquirer. The stage is never added to the retrieval query and
    nothing here writes it, so a customer saying "I've paid" changes nothing.
    Welcome line (WIZ-42): on a conversation's first reply to an enquirer the caller passes the
    business's welcome line as `greeting`. The code (wizbot_admin.greeting, in the caller) puts
    it in front of the reply; here it only adds answer_prompt.yaml's opening_note to the system
    message, so the model doesn't greet the customer again. "" (the default) adds nothing.
    Customer summary (WIZ-38): the caller can pass the customer's summary as `customer` (a
    customer_summary.CustomerSummary, or a dict with its fields; services/api stores it).
    build_messages renders it as a compact <customer> block (non-empty fields, one line each)
    in the final human message before the context chunks, so the system prompt stays the same
    for every customer, within CUSTOMER_SUMMARY_TOKENS (other_details, then special_requests
    items dropped from the end). With a summary the history window shrinks to
    CHAT_HISTORY_MESSAGES_WITH_SUMMARY (4): the recent turns carry the follow-up and the
    summary carries the long-lived facts. The summary is never added to the retrieval query
    (personal details aren't embedded or searched), never a source for facts about the
    business, and only the flag customer_summary_used is kept in knowledge_questions, never
    its text: summary and history are never in application logs, the webhook log or
    knowledge_questions; the LLM call log (WIZ-41) keeps the full prompt for
    LLM_CALL_LOG_RETENTION_DAYS, and the answer's llm_call_id links to that call.
    CUSTOMER_SUMMARY_ENABLED false ignores any summary passed in.
    Failures never raise: search unavailable, LLMError, an unknown model task and a timeout each
    come back as a status with a friendly message.

How it is used:
    answer = answer_question(db, business_id, question, retriever=app.state.knowledge,
                             config=AnswerConfig.from_settings(settings),
                             registry=app.state.models)
    row = save_question(db, answer, business_id=..., source="admin", admin_user_id=...)
    routers/ask.py does this for the Ask page and POST /api/ask. The prompt lives in
    ai/answer_prompt.yaml so it can be tuned without touching code.

Contents:
    STATUSES, MESSAGES, NO_ANSWER, SOURCES, RATINGS, TOP_K_RANGE: the result vocabulary.
    AnswerConfig: top_k, min_score, context_tokens, timeout_seconds, the CHAT_HISTORY_* and
        CUSTOMER_SUMMARY_* settings (from Settings).
    ChatTurn: one earlier message of the conversation (customer or business; from prompting).
    trim_history(history, ...), retrieval_query(question, history, turns): chat history helpers.
    SourceChunk: one chunk sent to the model, and whether the answer cited it.
    Answer: the result (status, text, sources, model, settings used, duration_ms).
    load_prompt(), stage_section(stage, customer), render_examples(examples) (WIZ-45),
        opening_note(greeting),
        build_messages(question, sources, history, customer, stage, greeting=): the grounded
        prompt.
    asks_which_rooms(question), wants_room_list(question, history): the guest asked which
        rooms are available, so the free rooms are named (WIZ-80).
    same_reply(text, last_reply): whether a reply only repeats our last message (WIZ-80).
    answer_question(...): the service. save_question, get_question, recent_questions,
    rate_question, answer_from_row: the knowledge_questions log.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import guest_details as gd
from . import knowledge as kb
from .ai import call_log
from .ai.llm import LLMError
from .ai.registry import ModelConfigError, get_llm
from .availability import Availability, availability_block
from .customer_summary import CustomerSummary, customer_block
from .ingestion.embeddings import ApproxTokenizer
from .llm_log import link_question
from .models import KnowledgeQuestion
from .prompting import THINK, ChatTurn, clean, invoke_with_timeout  # noqa: F401 (ChatTurn re-exported)
from .stages import load_stage_prompt, missing_details, normalise_stage, stage_label

if TYPE_CHECKING:
    from .ai.llm import ChatModel
    from .ai.registry import ModelRegistry
    from .config import Settings
    from .ingestion.embeddings import Tokenizer

log = logging.getLogger("wizbot_admin.answering")

PROMPT_FILE = Path(__file__).parent / "ai" / "answer_prompt.yaml"
STATUSES = (
    "answered",
    "no_answer",
    "nothing_relevant",
    "timeout",
    "unavailable",
    "availability_unconfirmed",
)
# What the admin (and later the customer) is told for each status other than "answered".
MESSAGES = {
    "no_answer": "Your knowledge doesn't cover this question, so WizBot said it doesn't know.",
    "nothing_relevant": (
        "Nothing in your knowledge is close enough to this question, so WizBot didn't ask the "
        "model. Add knowledge that covers it, or lower the minimum score."
    ),
    "timeout": "The model took too long to answer. Try again, or ask a shorter question.",
    "unavailable": "Answers aren't available right now. Try again in a minute.",
    "availability_unconfirmed": (
        "This asks about free rooms, but the availability calendar couldn't be read or is out "
        "of date, so WizBot didn't answer. On WhatsApp the fallback message is sent instead."
    ),
}
# The fixed phrase the prompt asks for when the context doesn't cover the question.
NO_ANSWER = "I don't know"
SOURCES = ("admin", "whatsapp")
RATINGS = ("up", "down")
TOP_K_RANGE = (1, 10)
SNIPPET_CHARS = 240
_CITATION = re.compile(r"\[(\d{1,2})\]")
# WIZ-67: citation marks taken out of WhatsApp replies: [1], [2][3], [1, 2], [availability].
_CITATION_MARKS = re.compile(r"[ \t]*\[(?:\d{1,2}(?:\s*,\s*\d{1,2})*|availability)\]", re.I)
_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([.,;:!?)])")


def strip_citations(text: str) -> str:
    """The reply with its [n] citation marks removed, for the customer (WIZ-67, Naveen).
    The Ask page keeps them; `Answer.text` and the cited sources are unchanged."""
    text = _CITATION_MARKS.sub("", text)
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


_THINK = THINK
# Chat history turn roles, and the LangChain message role each is sent as.
CHAT_ROLES = {"customer": "human", "business": "ai"}


@dataclass(frozen=True)
class AnswerConfig:
    """How answers are built: chunks sent, relevance cutoff, context budget and LLM timeout."""

    top_k: int = 5
    min_score: float = 0.5
    context_tokens: int = 2500
    timeout_seconds: float = 30.0
    # Chat history (WIZ-36): most earlier turns sent (0 = off), their token budget, how old a
    # turn may be (used by the caller that loads history), and how many previous customer
    # turns join the question in the retrieval query.
    history_messages: int = 10
    history_tokens: int = 1000
    history_max_age_hours: float = 24.0
    history_retrieval_turns: int = 1
    # Customer stages (WIZ-39): False ignores any stage passed in (no stage section).
    stages_enabled: bool = True
    # Customer summary (WIZ-38): the history window when a summary is sent, the <customer>
    # block's token budget, and False to ignore any summary passed in.
    history_messages_with_summary: int = 4
    summary_tokens: int = 300
    summary_enabled: bool = True

    @classmethod
    def from_settings(cls, settings: Settings) -> AnswerConfig:
        """ANSWER_TOP_K, ANSWER_MIN_SCORE, ANSWER_CONTEXT_TOKENS, ANSWER_TIMEOUT_SECONDS and
        CHAT_HISTORY_MESSAGES, _TOKENS, _MAX_AGE_HOURS, _RETRIEVAL_TURNS and
        CUSTOMER_STAGES_ENABLED, CHAT_HISTORY_MESSAGES_WITH_SUMMARY, CUSTOMER_SUMMARY_TOKENS
        and CUSTOMER_SUMMARY_ENABLED."""
        return cls(
            top_k=clamp_top_k(settings.answer_top_k),
            min_score=clamp_min_score(settings.answer_min_score),
            context_tokens=max(100, settings.answer_context_tokens),
            timeout_seconds=max(1.0, settings.answer_timeout_seconds),
            history_messages=max(0, settings.chat_history_messages),
            history_tokens=max(0, settings.chat_history_tokens),
            history_max_age_hours=max(0.0, settings.chat_history_max_age_hours),
            history_retrieval_turns=max(0, settings.chat_history_retrieval_turns),
            stages_enabled=settings.customer_stages_enabled,
            history_messages_with_summary=max(0, settings.chat_history_messages_with_summary),
            summary_tokens=max(0, settings.customer_summary_tokens),
            summary_enabled=settings.customer_summary_enabled,
        )


def clamp_top_k(value: int) -> int:
    """top_k kept within TOP_K_RANGE (1 to 10)."""
    return max(TOP_K_RANGE[0], min(TOP_K_RANGE[1], int(value)))


def clamp_min_score(value: float) -> float:
    """A minimum score between 0 and 1 (cosine similarity)."""
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class SourceChunk:
    """A chunk sent to the model as context [number], and whether the answer cited it."""

    number: int
    item_id: str
    title: str
    text: str
    score: float | None = None
    heading: str | None = None
    page: int | None = None
    chunk_id: int | None = None
    cited: bool = False

    @property
    def snippet(self) -> str:
        """The first SNIPPET_CHARS characters, cut at a word."""
        text = " ".join(self.text.split())
        if len(text) <= SNIPPET_CHARS:
            return text
        return text[:SNIPPET_CHARS].rsplit(" ", 1)[0] + "…"

    @property
    def truncated(self) -> bool:
        """Whether the snippet is shorter than the chunk."""
        return len(" ".join(self.text.split())) > SNIPPET_CHARS

    def to_json(self) -> dict:
        """The chunk as stored in knowledge_questions.chunks and returned by /api/ask."""
        return {
            "number": self.number,
            "chunk_id": self.chunk_id,
            "item_id": self.item_id,
            "title": self.title,
            "heading": self.heading,
            "page": self.page,
            "score": self.score,
            "text": self.text,
            "cited": self.cited,
        }


@dataclass(frozen=True)
class Answer:
    """The whole result of one question. `text` is the model's answer, or empty."""

    status: str
    question: str
    text: str = ""
    sources: tuple[SourceChunk, ...] = ()
    model: str | None = None
    model_task: str = "answer"
    top_k: int = 5
    min_score: float = 0.5
    duration_ms: int = 0
    # The best score retrieval found, kept when everything fell under min_score (for tuning).
    best_score: float | None = None
    # Chat history turns sent to the model (after trimming), and the text the knowledge was
    # searched with: the question, plus the previous customer turn(s) when there was history.
    history_count: int = 0
    retrieval_query: str | None = None
    # The customer stage the prompt was written for (WIZ-39), or None for no stage section.
    stage: str | None = None
    # Whether a <customer> block (WIZ-38) was sent; the summary itself is never kept.
    customer_summary_used: bool = False
    # The availability check sent as the <availability> block (WIZ-47): Availability.to_json(),
    # dates, unit names and numbers only. None when the question wasn't about availability.
    availability: dict | None = None
    # The LLM call log row of the model call (WIZ-41), when the model was called and logged.
    llm_call_id: str | None = field(default=None, compare=False)
    detail: str = field(default="", compare=False)  # internal reason, logged, never shown

    @property
    def message(self) -> str:
        """The friendly message for a status other than "answered" ("" when answered)."""
        return MESSAGES.get(self.status, "")

    @property
    def cited(self) -> list[SourceChunk]:
        """The sources the answer cited."""
        return [s for s in self.sources if s.cited]

    def to_json(self) -> dict:
        """The answer as JSON for POST /api/ask."""
        return {
            "status": self.status,
            "question": self.question,
            "answer": self.text,
            "message": self.message,
            "sources": [s.to_json() for s in self.sources],
            "model": self.model,
            "model_task": self.model_task,
            "top_k": self.top_k,
            "min_score": self.min_score,
            "best_score": self.best_score,
            "history_count": self.history_count,
            "retrieval_query": self.retrieval_query,
            "stage": self.stage,
            "stage_label": stage_label(self.stage) or None,
            "customer_summary_used": self.customer_summary_used,
            "availability": self.availability,
            "duration_ms": self.duration_ms,
        }


@lru_cache(maxsize=1)
def load_prompt() -> dict[str, str]:
    """The system, stage_section, examples_section, opening_note, guest_details_section
    (WIZ-75), repeat_note (WIZ-80) and user templates from ai/answer_prompt.yaml."""
    data = yaml.safe_load(PROMPT_FILE.read_text(encoding="utf-8"))
    return {
        "system": data["system"].strip(),
        "stage_section": data["stage_section"].strip(),
        "examples_section": data["examples_section"].strip(),
        "opening_note": data["opening_note"].strip(),
        "guest_details_section": data["guest_details_section"].strip(),
        "repeat_note": data["repeat_note"].strip(),
        "user": data["user"].strip(),
    }


def _clean(text: str) -> str:
    """Text with anything that could open or close one of the prompts' tags (<chunk>,
    <customer>, <still_to_ask>, <stage>...) defused; see prompting.clean."""
    return clean(text)


def _label(s: SourceChunk) -> str:
    where = s.heading or (f"page {s.page}" if s.page else "")
    return _clean(f"{s.title} · {where}" if where else s.title).replace('"', "'")


def _history_messages(history: Sequence[Any]) -> list[tuple[str, str]]:
    """History turns as (human | ai, text) messages a chat model accepts.

    Text is defused like chunk text. Leading business turns are dropped (Claude wants the first
    message after the system prompt to be from the user) and runs of turns from the same side
    are merged into one message, so customer and business alternate.
    """
    out: list[tuple[str, str]] = []
    for turn in history:
        role = CHAT_ROLES.get(turn.role)
        text = _clean(" ".join(str(turn.text or "").split()))
        if role is None or not text or (role == "ai" and not out):
            continue
        if out and out[-1][0] == role:
            out[-1] = (role, f"{out[-1][1]}\n{text}")
        else:
            out.append((role, text))
    return out


def stage_section(
    stage: str | None, customer: Any = None, *, still_to_ask: str | None = None
) -> str:
    """The stage's part of the system message ("" for no stage), ending in a blank line.

    Filled from answer_prompt.yaml's stage_section with ai/stages/<stage>.yaml. Enquirers
    with a customer summary get a <still_to_ask> line of the ask_for details it lacks (none
    when nothing is missing); other stages never do. `still_to_ask` gives that line's text
    instead of working it out from `customer` ("" for no line): a resent call (WIZ-66) reuses
    the line its original prompt had.
    """
    if not stage:
        return ""
    stage_prompt = load_stage_prompt(stage)
    still = ""
    if stage == "enquirer" and still_to_ask is not None:
        if still_to_ask.strip():
            still = f"<still_to_ask>{_clean(still_to_ask.strip())}</still_to_ask>"
    elif stage == "enquirer":
        missing = missing_details(customer, stage_prompt["ask_for"])
        if missing:
            still = f"<still_to_ask>{_clean(', '.join(missing))}</still_to_ask>"
    section = (
        load_prompt()["stage_section"]
        .replace("{stage_label}", stage_prompt["label"])
        .replace("{instructions}", stage_prompt["instructions"])
        .replace("{examples}", render_examples(stage_prompt["examples"]))
        .replace("{still_to_ask}", still)
    )
    lines = [line for line in section.splitlines() if line.strip()]  # drops an empty still_to_ask
    return "\n".join(lines).strip() + "\n\n"


def render_examples(examples: list[list[dict[str, str]]]) -> str:
    """A stage's few-shot examples (WIZ-45) as an <examples> block, or "" when it has none.

    Filled from answer_prompt.yaml's examples_section. The examples are trusted admin text
    from the stage file, kept in the system message so they never mix with the real chat."""
    if not examples:
        return ""
    blocks = []
    for n, turns in enumerate(examples, 1):
        lines = [f"Example {n}:"]
        for turn in turns:
            lines.append(f"Customer: {turn['customer']}")
            if turn["still_to_ask"]:
                lines.append(f"Still to ask: {turn['still_to_ask']}")
            lines.append(f"Assistant: {turn['reply']}")
        blocks.append("\n".join(lines))
    return load_prompt()["examples_section"].replace("{examples}", "\n".join(blocks))


def opening_note(greeting: str) -> str:
    """The system message's note that the reply already opens with `greeting` (WIZ-42),
    ending in a blank line; "" for no greeting."""
    if not greeting.strip():
        return ""
    return load_prompt()["opening_note"].replace("{greeting}", _clean(greeting.strip())) + "\n\n"


def build_messages(
    question: str,
    sources: list[SourceChunk],
    history: Sequence[Any] = (),
    customer: Any = None,
    stage: str | None = None,
    *,
    greeting: str = "",
    availability: Availability | None = None,
    discount: str = "",
    customer_tokens: int = 300,
    tokenizer: Tokenizer | None = None,
    guest_details: gd.GuestDetails | None = None,
) -> list[tuple[str, str]]:
    """The grounded prompt: system rules (after the stage section, if any), the earlier chat
    turns (customer as human, business as ai), then the <customer> block (if there is a
    summary), the numbered <chunk> blocks and the question. No history gives the two messages;
    no stage gives the system message exactly as before; no summary gives the human message
    exactly as before. A `greeting` adds the opening note after the stage section. An
    `availability` check (WIZ-47) adds the <availability> block after the <customer> block;
    with none the human message is exactly as before. `discount` (WIZ-58/59: "first", "again" or
    "given", see discount_round) adds the discount and deposit notes to that block and drops
    the Book Now links when a price was quoted. `guest_details` (WIZ-75, WhatsApp replies:
    the stored details with this message's read merged in) adds the Guest details section to
    the system message after the stage section and opening note, every field listed ("not
    given yet" when unknown); the <customer> block then leaves those fields out and the
    enquirer's <still_to_ask> takes the stay and party from it. Without it the prompt is
    exactly as before."""
    prompt = load_prompt()
    summary = CustomerSummary.coerce(customer)
    block = customer_block(
        summary,
        customer_tokens,
        tokenizer or ApproxTokenizer(),
        exclude=guest_details.summary_fields_shown() if guest_details is not None else (),
    )
    context = "\n\n".join(
        f'<chunk n="{s.number}" source="{_label(s)}">\n{_clean(s.text.strip())}\n</chunk>'
        for s in sources
    )
    if not sources:  # availability block or discount ask: nothing in the knowledge matched
        context = "(none)"
    available = availability_block(
        availability, discount=discount, price_asked=asks_for_price(question)
    )
    user = (
        prompt["user"]
        .replace("{customer}", f"{block}\n\n" if block else "")
        .replace("{availability}", f"{available}\n\n" if available else "")
        .replace("{context}", context)
        .replace("{question}", _clean(question))
    )
    ask_view = customer if guest_details is None else guest_details.ask_view(summary)
    section = stage_section(stage, ask_view) + opening_note(greeting)
    guest = gd.guest_details_section(guest_details) if guest_details is not None else ""
    system = (
        prompt["system"]
        .replace("{stage_instructions}", section)
        .replace("{guest_details}", guest)
    )
    return [("system", system), *_history_messages(history), ("human", user)]


def trim_history(
    history: Sequence[Any] | None, *, max_messages: int, max_tokens: int, tokenizer: Tokenizer
) -> list[Any]:
    """The last `max_messages` turns with text that fit in `max_tokens`, oldest first.

    When over the budget the oldest turns are dropped first; when the newest turn alone is
    over it, it is cut down, keeping its end (the part closest to the question).
    """
    if not history or max_messages <= 0 or max_tokens <= 0:
        return []
    turns = [t for t in history if str(t.text or "").strip()][-max_messages:]
    kept: list[Any] = []
    used = 0
    for turn in reversed(turns):
        tokens = tokenizer.count(turn.text)
        if used + tokens > max_tokens:
            if not kept:
                kept.append(replace(turn, text=_keep_end(turn.text, max_tokens, tokenizer)))
            break
        used += tokens
        kept.append(turn)
    return kept[::-1]


def _keep_end(text: str, max_tokens: int, tokenizer: Tokenizer) -> str:
    """The end of `text`, at most `max_tokens` tokens, starting at a word where it can."""
    text = text.strip()
    lo, hi = 0, len(text)  # find the earliest start whose suffix fits
    while lo < hi:
        mid = (lo + hi) // 2
        if tokenizer.count(text[mid:]) <= max_tokens:
            hi = mid
        else:
            lo = mid + 1
    tail = text[lo:]
    if lo > 0 and not text[lo - 1].isspace() and " " in tail:
        tail = tail.split(" ", 1)[1]  # don't start mid-word
    return tail.strip()


def retrieval_query(question: str, history: Sequence[Any], turns: int = 1) -> str:
    """The text the knowledge is searched with: the last `turns` customer turns, then the
    question. A follow-up like "And for kids?" then still matches the earlier topic."""
    if turns <= 0:
        return question
    previous = [" ".join(t.text.split()) for t in history if t.role == "customer"][-turns:]
    return " ".join([*previous, question]) if previous else question


def _pack(results: list[dict], top_k: int, budget: int, tokenizer: Tokenizer) -> list[SourceChunk]:
    """At most top_k results, in score order, until the context token budget is used up.

    The first chunk always goes in, cut down to the budget if it is larger on its own.
    """
    out: list[SourceChunk] = []
    used = 0
    for r in results[:top_k]:
        text = r["text"]
        tokens = tokenizer.count(text)
        if used + tokens > budget:
            if out:
                break
            pieces = tokenizer.split(text, budget)
            text = pieces[0] if pieces else ""
            tokens = tokenizer.count(text)
        used += tokens
        out.append(
            SourceChunk(
                number=len(out) + 1,
                item_id=r["item_id"],
                title=r["title"],
                text=text,
                score=r.get("score"),
                heading=r.get("heading"),
                page=r.get("page"),
                chunk_id=r.get("chunk_id"),
            )
        )
    return out


_LEADING_NO_ANSWER = re.compile(r"^\s*i\s+(?:don'?t|do\s+not)\s+know[.!,:;]*\s*", re.I)


# WIZ-56 (Naveen): a guest asking for a discount gets "this is the lowest price we can offer,
# but we'll check with the team" (answer_prompt.yaml rule 10), even when nothing in the
# knowledge matches, so these skip the relevance cutoff and never open with "I don't know".
_DISCOUNT = re.compile(
    r"\b(?:discount\w*|cheaper|concessions?|negotiat\w*|bargain\w*|"
    r"(?:any|special|best)\s+(?:offers?|deals?)|"
    r"(?:best|better|final|last|lowest|lower|reduced?|less|lesser)\s+(?:the\s+)?(?:price|rate|tariff)s?|"
    r"(?:reduce|lower|bring\s+down)\s+(?:the\s+|your\s+)?(?:price|rate|tariff|cost)s?)\b",
    re.I,
)


# WIZ-70: the guest asks what a stay costs ("What's the cost?", "How much?", "rates?").
_PRICE = re.compile(
    r"\b(?:cost\w*|price\w*|rates?|tariffs?|charges?|how\s+much|rent|fees?)\b", re.I
)


def asks_for_price(question: str) -> bool:
    """Whether the guest asks for prices (WIZ-70); the block then lists the free rooms'
    prices when no room has been chosen yet."""
    return bool(_PRICE.search(question or ""))


def asks_for_discount(question: str) -> bool:
    """Whether the guest is asking for a discount or a lower price (WIZ-56)."""
    return bool(_DISCOUNT.search(question or ""))


def discount_round(question: str, history: Sequence[Any] | None = ()) -> str:
    """WIZ-58 (Naveen): "" when the message doesn't ask for a discount, "first" for the first
    ask (the block offers the total less 200, rounded down to 100), "again" when an earlier
    customer turn in the history already asked (no lower price: we'll check with the team).
    WIZ-59: "given" when this message doesn't ask but an earlier one did, so later replies
    keep the discounted total and the deposit and never show the Book Now link."""
    earlier = any(
        getattr(t, "role", "") == "customer"
        and asks_for_discount(str(getattr(t, "text", "") or ""))
        for t in history or ()
    )
    if not asks_for_discount(question):
        return "given" if earlier else ""
    return "again" if earlier else "first"


# WIZ-80 (Naveen): the guest asks which rooms are available ("Which rooms do you have
# availability?", "What rooms are free on 20 Jan?", "Show me the available rooms"), not just
# whether there is one ("Any rooms available?"). "free" counts only as "not booked", so
# "Which room has free wifi?" doesn't match.
_FREE = (
    r"(?:availab\w*|vacan\w*|unbooked|open|left|"
    r"(?<!for )free(?=\s*(?:$|[.?!,;]|\d|(?:on|for|from|in|at|to|now|right|today|tonight|"
    r"tomorrow|this|next|during|between|then|please|pls)\b)))"
)
_ASKS = r"\b(?:which|what(?!\s+time)|how\s+many|list|show|name)\b"
_WHICH_ROOMS = re.compile(
    rf"{_ASKS}[^.?!]*\brooms?\b[^.?!]*\b{_FREE}|"
    rf"{_ASKS}[^.?!]*\b(?:available|vacant|free|open)\s+rooms?\b|"
    rf"\bwhich\s+(?:ones?\s+|all\s+)?(?:are|is)\s+(?:still\s+)?{_FREE}|"
    r"\b(?:which|what)\s+(?:all\s+)?rooms?\s+(?:do\s+you\s+have|have\s+you\s+got|are\s+there)\b",
    re.I,
)
_NAMES_A_ROOM = re.compile(r"\brooms?\s*\d", re.I)
# One of our replies that already said what is free (or booked, or full).
_ROOMS_TOLD = re.compile(r"\b(?:available|booked|which\s+room|not\s+free)\b", re.I)


def asks_which_rooms(question: str) -> bool:
    """Whether the guest asks which rooms are available (WIZ-80)."""
    return bool(_WHICH_ROOMS.search(question or ""))


def wants_room_list(question: str, history: Sequence[Any] | None = ()) -> bool:
    """Whether the free-rooms reply should name the rooms (WIZ-80): this message asks which
    are available, or an earlier one did and we have only asked for details (the dates, how
    many people) since."""
    if asks_which_rooms(question):
        return True
    for turn in reversed(list(history or ())):
        text = str(getattr(turn, "text", "") or "")
        if getattr(turn, "role", "") == "customer":
            if asks_which_rooms(text):
                return True
        elif _ROOMS_TOLD.search(text):
            return False
    return False


# WIZ-80 (Naveen): never the same answer twice in a row. services/api has its own copy
# (app.services.auto_reply.same_reply) as the last check before sending: keep them in step.
_OPENERS = ("okay", "ok", "thanks", "thank", "you", "sure")
_MIN_REPEAT_WORDS = 4


def _reply_words(text: str) -> list[str]:
    words = re.findall(r"\w+", text.lower())
    while words and words[0] in _OPENERS:
        words.pop(0)
    return words


def same_reply(text: str, last_reply: str) -> bool:
    """Whether `text` only repeats `last_reply`, our last message: the same words whatever the
    case, punctuation, citation marks or opening "Okay" / "Thanks", or the end of it (the last
    message had the welcome line, or another sentence, in front)."""
    new, last = _reply_words(strip_citations(text)), _reply_words(strip_citations(last_reply))
    if not new or not last:
        return bool(text.strip()) and text.strip() == last_reply.strip()
    if new in (last, _reply_words(last_reply.partition("\n\n")[2])):  # without the welcome
        return True
    return len(new) >= _MIN_REPEAT_WORDS and last[-len(new) :] == new


def _strip_no_answer(text: str) -> str:
    """`text` without a leading "I don't know." (WIZ-51: with an <availability> block the
    model sometimes opens with it before asking for the party size)."""
    return _LEADING_NO_ANSWER.sub("", text.replace("’", "'"), count=1).strip()


def _is_no_answer(text: str) -> bool:
    """The model said the fixed "I don't know" phrase (and cited nothing)."""
    plain = text.replace("’", "'").strip().lower()
    if _CITATION.search(plain):
        return False
    return not plain or plain.startswith(NO_ANSWER.lower()) or plain.startswith("i do not know")


def _invoke(llm: ChatModel, messages: list, timeout: float) -> str:
    """llm.invoke(messages) in a worker thread, raising TimeoutError after `timeout` seconds."""
    return invoke_with_timeout(llm, messages, timeout, name="answer")


def answer_question(
    db: Session,
    business_id: str,
    question: str,
    *,
    retriever: kb.KnowledgePipeline,
    config: AnswerConfig | None = None,
    top_k: int | None = None,
    min_score: float | None = None,
    model_task: str = "answer",
    registry: ModelRegistry | None = None,
    llm: ChatModel | None = None,
    tokenizer: Tokenizer | None = None,
    history: Sequence[Any] | None = None,
    stage: str | None = None,
    customer: Any = None,
    greeting: str = "",
    availability: Availability | None = None,
    guest_details: gd.GuestDetails | None = None,
    last_reply: str = "",
) -> Answer:
    """Answer `question` from this business's knowledge, whole, in one result.

    `retriever` is the knowledge pipeline (app.state.knowledge); only its search is used.
    `top_k` and `min_score` override `config` for this question. The model is `llm` if given,
    else `registry.llm(model_task)`, else get_llm(model_task). `tokenizer` counts the context
    budget; by default the retriever's embedding tokenizer, else an approximate one.
    `history` is the conversation's earlier turns (ChatTurn, oldest first, without the message
    being answered); None or empty answers the question on its own, exactly as the Ask page.
    `stage` is the customer's stage as stored in services/api (the caller loads it, like
    history); None means no stage section, an unknown key is answered as enquirer, and it is
    ignored when config.stages_enabled is False. `customer` is the WIZ-38 customer summary
    (optional; the caller loads it): it is sent as the <customer> block, shrinks the history
    window to config.history_messages_with_summary and feeds the enquirer's <still_to_ask>
    line. It is ignored when config.summary_enabled is False. `greeting` (WIZ-42) is the
    welcome line the caller will put in front of the reply: the model is told not to greet
    again. It is not added to the answer text here. `availability` (WIZ-47) is the caller's
    availability check (wizbot_admin.availability.availability_for): it goes into the prompt as
    the <availability> block, and the model is asked even when no knowledge chunk passes the
    cutoff. An "unconfirmed" check (stale or missing calendar data) returns
    availability_unconfirmed at once, without searching or calling the model.
    `guest_details` (WIZ-75, the WhatsApp reply) is the guest's stored details with this
    message's read merged in (guest_details.py): the Guest details section of the system
    message. It doesn't depend on config.summary_enabled. `last_reply` (WIZ-80) is the last
    message we sent in the chat: an answer that only repeats it is asked for once more in
    other words, within the same timeout, and is "no_answer" (the caller's fallback) when that
    fails, so the same answer never goes out twice in a row. "" checks nothing.
    """
    config = config or AnswerConfig()
    top_k = clamp_top_k(config.top_k if top_k is None else top_k)
    min_score = clamp_min_score(config.min_score if min_score is None else min_score)
    question = " ".join(question.split())
    started = time.monotonic()
    if tokenizer is None:
        embedder = getattr(retriever, "embedder", None)
        tokenizer = getattr(embedder, "tokenizer", None) or ApproxTokenizer()
    if not config.summary_enabled:
        customer = None
    summary = CustomerSummary.coerce(customer)
    block = customer_block(
        summary,
        config.summary_tokens,
        tokenizer,
        exclude=guest_details.summary_fields_shown() if guest_details is not None else (),
    )
    # The history window shrinks when the summary or the guest details carry what is known.
    shrink = bool(block) or (guest_details is not None and not guest_details.is_blank())
    turns = trim_history(
        history,
        max_messages=(
            config.history_messages_with_summary if shrink else config.history_messages
        ),
        max_tokens=config.history_tokens,
        tokenizer=tokenizer,
    )
    query = retrieval_query(question, turns, config.history_retrieval_turns)
    if (
        availability is not None
        and availability.choice is not None
        and asks_which_rooms(question)
        and not _NAMES_A_ROOM.search(question)
    ):
        # WIZ-80: rooms chosen earlier don't stop "Which rooms are available?" being answered.
        availability = replace(availability, choice=None)
    if availability is not None and availability.party_fit:
        pass  # WIZ-79: a fixed reply that the party won't fit, with no catalog link
    elif availability is not None and availability.free and availability.choice is None:
        # WIZ-65: the reply names the free rooms only (no descriptions), so the search stays on
        # the guest's own words; a question about one room names it. WIZ-64: send the room catalog link from the knowledge, if there is one, and ask
        # the guest to pick from it (availability_block falls back to the room list).
        url = kb.catalog_link(db, business_id)
        listing = wants_room_list(question, history)
        if listing and url and url in last_reply:
            url = None  # WIZ-80: the guest has just had the link
        availability = replace(availability, catalog_url=url, list_rooms=listing)
    elif availability is not None and availability.status == "none_free":
        # WIZ-78: nothing free: add the "Booking full message" from the knowledge, if any.
        availability = replace(
            availability, full_message=kb.booking_full_message(db, business_id)
        )
    elif availability is not None and availability.choice and len(availability.choice.rooms) > 1:
        # WIZ-60: several chosen rooms: search for them so the reply can see their floors.
        query = f"{query} {' '.join(r.name for r in availability.choice.rooms)}"
    stage = normalise_stage(stage) if config.stages_enabled else None
    base = Answer(
        status="unavailable",
        question=question,
        model_task=model_task,
        top_k=top_k,
        min_score=min_score,
        history_count=len(turns),
        retrieval_query=query,
        stage=stage,
        customer_summary_used=bool(block),
        availability=availability.to_json() if availability is not None else None,
    )

    def done(**changes: Any) -> Answer:
        answer = replace(base, duration_ms=int((time.monotonic() - started) * 1000), **changes)
        if answer.detail:
            log.warning("answer %s for business %s: %s", answer.status, business_id, answer.detail)
        return answer

    # 0. Availability asked while the calendar data is stale or missing: the caller sends the
    #    fallback ("we'll confirm shortly") rather than a guess.
    if availability is not None and availability.status == "unconfirmed":
        return done(status="availability_unconfirmed")

    # 1. Search this business's knowledge (kb.search drops anything from another business),
    #    with the previous customer turn(s) joined to the question when there is history.
    try:
        results = kb.search(db, retriever, business_id, query, limit=top_k)
    except kb.PipelineUnavailable as exc:
        return done(status="unavailable", detail=f"search: {exc}")

    # 2. Relevance cutoff: with nothing left, don't call the model (unless there is an
    #    availability block to answer from, or the guest asks for a discount).
    relevant = [r for r in results if r.get("score") is not None and r["score"] >= min_score]
    discount = discount_round(question, history)
    asked = discount in ("first", "again")
    if asked:
        log.info("answer for business %s: discount asked (%s)", business_id, discount)
    if not relevant and availability is None and not asked:
        scores = [r["score"] for r in results if r.get("score") is not None]
        return done(status="nothing_relevant", best_score=max(scores) if scores else None)

    # 3. At most top_k chunks, within the context token budget.
    sources = _pack(relevant, top_k, config.context_tokens, tokenizer)

    # 4 and 5. Grounded prompt, one whole reply from the model, with a timeout.
    try:
        if llm is None:
            llm = registry.llm(model_task) if registry is not None else get_llm(model_task)
    except ModelConfigError as exc:
        return done(status="unavailable", sources=tuple(sources), detail=str(exc))
    base = replace(base, model=getattr(llm, "name", None))
    messages = build_messages(
        question,
        sources,
        turns,
        customer=customer,
        stage=stage,
        greeting=greeting,
        availability=availability,
        discount=discount,
        customer_tokens=config.summary_tokens,
        tokenizer=tokenizer,
        guest_details=guest_details,
    )
    asked_at = time.monotonic()
    with call_log.capture() as cap:
        try:
            reply = _invoke(llm, messages, config.timeout_seconds)
        except TimeoutError as exc:
            base = replace(base, llm_call_id=cap.last_id)
            return done(status="timeout", sources=tuple(sources), detail=str(exc))
        except LLMError as exc:
            base = replace(base, llm_call_id=cap.last_id)
            return done(status="unavailable", sources=tuple(sources), detail=str(exc))
    base = replace(base, llm_call_id=cap.last_id)

    # 6. The result: status, text and which sources were cited.
    def tidy(raw: str) -> str:
        text = _THINK.sub("", raw or "").strip()
        if availability is not None or asked:
            # WIZ-51: an availability reply never opens with "I don't know"; what follows it
            # (the free rooms, or a question for the missing details) is the answer. WIZ-56:
            # nor does a discount reply.
            rest = _strip_no_answer(text)
            if rest and rest != text.replace("’", "'").strip():
                text = rest
        return text

    text = tidy(reply)
    if last_reply and same_reply(text, last_reply):
        # WIZ-80: once more in other words, in what is left of the timeout.
        log.info("answer for business %s repeats the last reply: asking again", business_id)
        again = [*messages, ("ai", text), ("human", load_prompt()["repeat_note"])]
        left = config.timeout_seconds - (time.monotonic() - asked_at)
        with call_log.capture() as cap:
            try:
                text = tidy(_invoke(llm, again, left)) if left > 0 else ""
            except (TimeoutError, LLMError) as exc:
                log.warning("repeated answer not reworded: %s", type(exc).__name__)
                text = ""
        base = replace(base, llm_call_id=cap.last_id or base.llm_call_id)
        if not text or same_reply(text, last_reply):
            return done(
                status="no_answer",
                text=f"{NO_ANSWER}.",
                sources=tuple(sources),
                detail="the answer only repeated our last message",
            )
    if _is_no_answer(text):
        return done(status="no_answer", text=text or f"{NO_ANSWER}.", sources=tuple(sources))
    cited = {int(n) for n in _CITATION.findall(text)}
    sources = [replace(s, cited=s.number in cited) for s in sources]
    return done(status="answered", text=text, sources=tuple(sources))


# The knowledge_questions log.


def save_question(
    db: Session,
    answer: Answer,
    *,
    business_id: str,
    source: str = "admin",
    admin_user_id: str | None = None,
) -> KnowledgeQuestion:
    """Log an answer to knowledge_questions (source "admin" or "whatsapp") and commit.

    When the answer has an llm_call_id, the LLM call log row gets this question's id too."""
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}")
    row = KnowledgeQuestion(
        business_id=business_id,
        admin_user_id=admin_user_id,
        source=source,
        question=answer.question,
        status=answer.status,
        answer=answer.text or None,
        chunks=[s.to_json() for s in answer.sources],
        model=answer.model,
        model_task=answer.model_task,
        top_k=answer.top_k,
        min_score=answer.min_score,
        best_score=answer.best_score,
        history_count=answer.history_count,
        retrieval_query=answer.retrieval_query,
        stage=answer.stage,
        customer_summary_used=answer.customer_summary_used,
        availability=answer.availability,
        duration_ms=answer.duration_ms,
        llm_call_id=answer.llm_call_id,
    )
    db.add(row)
    db.flush()
    link_question(db, answer.llm_call_id, row.id)  # WIZ-41: the call points back here
    db.commit()
    return row


def get_question(db: Session, business_id: str, question_id: str) -> KnowledgeQuestion | None:
    """One logged question, only if it belongs to this business."""
    stmt = select(KnowledgeQuestion).where(
        KnowledgeQuestion.id == question_id, KnowledgeQuestion.business_id == business_id
    )
    return db.scalars(stmt).first()


def recent_questions(db: Session, business_id: str, limit: int = 20) -> list[KnowledgeQuestion]:
    """This business's latest logged questions, newest first."""
    stmt = (
        select(KnowledgeQuestion)
        .where(KnowledgeQuestion.business_id == business_id)
        .order_by(KnowledgeQuestion.created_at.desc(), KnowledgeQuestion.id)
        .limit(limit)
    )
    return list(db.scalars(stmt))


def rate_question(
    db: Session, business_id: str, question_id: str, rating: str | None
) -> KnowledgeQuestion | None:
    """Set a question's rating ("up", "down" or None to clear); None if it isn't this business's."""
    if rating is not None and rating not in RATINGS:
        raise ValueError(f"unknown rating {rating!r}")
    row = get_question(db, business_id, question_id)
    if row is None:
        return None
    row.rating = rating
    db.commit()
    return row


def answer_from_row(row: KnowledgeQuestion) -> Answer:
    """A logged question as an Answer, to show it again without calling the model."""
    sources = tuple(
        SourceChunk(
            number=c.get("number") or i,
            item_id=c.get("item_id", ""),
            title=c.get("title", ""),
            text=c.get("text", ""),
            score=c.get("score"),
            heading=c.get("heading"),
            page=c.get("page"),
            chunk_id=c.get("chunk_id"),
            cited=bool(c.get("cited")),
        )
        for i, c in enumerate(row.chunks or [], start=1)
    )
    return Answer(
        status=row.status,
        question=row.question,
        text=row.answer or "",
        sources=sources,
        model=row.model,
        model_task=row.model_task,
        top_k=row.top_k,
        min_score=row.min_score,
        duration_ms=row.duration_ms,
        best_score=row.best_score,
        history_count=row.history_count or 0,
        retrieval_query=row.retrieval_query,
        stage=row.stage,
        customer_summary_used=bool(row.customer_summary_used),
        availability=row.availability,
    )
