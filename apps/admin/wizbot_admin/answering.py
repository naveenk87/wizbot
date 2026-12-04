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
    AnswerConfig: top_k, min_score, context_tokens, timeout_seconds and the CHAT_HISTORY_*
        settings (from Settings).
    ChatTurn: one earlier message of the conversation (customer or business).
    trim_history(history, ...), retrieval_query(question, history, turns): chat history helpers.
    SourceChunk: one chunk sent to the model, and whether the answer cited it.
    Answer: the result (status, text, sources, model, settings used, duration_ms).
    load_prompt(), build_messages(question, sources, history): the grounded prompt.
    answer_question(...): the service. save_question, get_question, recent_questions,
    rate_question, answer_from_row: the knowledge_questions log.
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import knowledge as kb
from .ai.llm import LLMError
from .ai.registry import ModelConfigError, get_llm
from .ingestion.embeddings import ApproxTokenizer
from .models import KnowledgeQuestion

if TYPE_CHECKING:
    from .ai.llm import ChatModel
    from .ai.registry import ModelRegistry
    from .config import Settings
    from .ingestion.embeddings import Tokenizer

log = logging.getLogger("wizbot_admin.answering")

PROMPT_FILE = Path(__file__).parent / "ai" / "answer_prompt.yaml"
STATUSES = ("answered", "no_answer", "nothing_relevant", "timeout", "unavailable")
# What the admin (and later the customer) is told for each status other than "answered".
MESSAGES = {
    "no_answer": "Your knowledge doesn't cover this question, so WizBot said it doesn't know.",
    "nothing_relevant": (
        "Nothing in your knowledge is close enough to this question, so WizBot didn't ask the "
        "model. Add knowledge that covers it, or lower the minimum score."
    ),
    "timeout": "The model took too long to answer. Try again, or ask a shorter question.",
    "unavailable": "Answers aren't available right now. Try again in a minute.",
}
# The fixed phrase the prompt asks for when the context doesn't cover the question.
NO_ANSWER = "I don't know"
SOURCES = ("admin", "whatsapp")
RATINGS = ("up", "down")
TOP_K_RANGE = (1, 10)
SNIPPET_CHARS = 240
_CITATION = re.compile(r"\[(\d{1,2})\]")
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_CHUNK_TAG = re.compile(r"<\s*/?\s*chunk", re.I)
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

    @classmethod
    def from_settings(cls, settings: Settings) -> AnswerConfig:
        """ANSWER_TOP_K, ANSWER_MIN_SCORE, ANSWER_CONTEXT_TOKENS, ANSWER_TIMEOUT_SECONDS and
        CHAT_HISTORY_MESSAGES, _TOKENS, _MAX_AGE_HOURS and _RETRIEVAL_TURNS."""
        return cls(
            top_k=clamp_top_k(settings.answer_top_k),
            min_score=clamp_min_score(settings.answer_min_score),
            context_tokens=max(100, settings.answer_context_tokens),
            timeout_seconds=max(1.0, settings.answer_timeout_seconds),
            history_messages=max(0, settings.chat_history_messages),
            history_tokens=max(0, settings.chat_history_tokens),
            history_max_age_hours=max(0.0, settings.chat_history_max_age_hours),
            history_retrieval_turns=max(0, settings.chat_history_retrieval_turns),
        )


@dataclass(frozen=True)
class ChatTurn:
    """One earlier message of the customer's conversation: who sent it, its text, and when.

    `role` is "customer" (an inbound message) or "business" (a reply we sent). services/api's
    app.services.chat_history.ChatTurn has the same fields; either can be passed as history.
    """

    role: Literal["customer", "business"]
    text: str
    sent_at: datetime | None = None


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
            "duration_ms": self.duration_ms,
        }


@lru_cache(maxsize=1)
def load_prompt() -> dict[str, str]:
    """The system and user templates from ai/answer_prompt.yaml."""
    data = yaml.safe_load(PROMPT_FILE.read_text(encoding="utf-8"))
    return {"system": data["system"].strip(), "user": data["user"].strip()}


def _clean(text: str) -> str:
    """Chunk text with anything that could open or close a <chunk> tag defused."""
    return _CHUNK_TAG.sub(lambda m: m.group(0).replace("<", "‹"), text)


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


def build_messages(
    question: str, sources: list[SourceChunk], history: Sequence[Any] = ()
) -> list[tuple[str, str]]:
    """The grounded prompt: system rules, the earlier chat turns (customer as human, business
    as ai), then numbered <chunk> blocks and the question. No history gives the two messages."""
    prompt = load_prompt()
    context = "\n\n".join(
        f'<chunk n="{s.number}" source="{_label(s)}">\n{_clean(s.text.strip())}\n</chunk>'
        for s in sources
    )
    user = prompt["user"].replace("{context}", context).replace("{question}", question)
    return [("system", prompt["system"]), *_history_messages(history), ("human", user)]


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


def _is_no_answer(text: str) -> bool:
    """The model said the fixed "I don't know" phrase (and cited nothing)."""
    plain = text.replace("’", "'").strip().lower()
    if _CITATION.search(plain):
        return False
    return not plain or plain.startswith(NO_ANSWER.lower()) or plain.startswith("i do not know")


def _invoke(llm: ChatModel, messages: list, timeout: float) -> str:
    """llm.invoke(messages) in a worker thread, raising TimeoutError after `timeout` seconds."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="answer")
    try:
        future = pool.submit(llm.invoke, messages)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            raise TimeoutError(f"no answer within {timeout:g}s") from exc
    finally:
        pool.shutdown(wait=False)  # a timed-out call finishes in the background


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
) -> Answer:
    """Answer `question` from this business's knowledge, whole, in one result.

    `retriever` is the knowledge pipeline (app.state.knowledge); only its search is used.
    `top_k` and `min_score` override `config` for this question. The model is `llm` if given,
    else `registry.llm(model_task)`, else get_llm(model_task). `tokenizer` counts the context
    budget; by default the retriever's embedding tokenizer, else an approximate one.
    `history` is the conversation's earlier turns (ChatTurn, oldest first, without the message
    being answered); None or empty answers the question on its own, exactly as the Ask page.
    """
    config = config or AnswerConfig()
    top_k = clamp_top_k(config.top_k if top_k is None else top_k)
    min_score = clamp_min_score(config.min_score if min_score is None else min_score)
    question = " ".join(question.split())
    started = time.monotonic()
    if tokenizer is None:
        embedder = getattr(retriever, "embedder", None)
        tokenizer = getattr(embedder, "tokenizer", None) or ApproxTokenizer()
    turns = trim_history(
        history,
        max_messages=config.history_messages,
        max_tokens=config.history_tokens,
        tokenizer=tokenizer,
    )
    query = retrieval_query(question, turns, config.history_retrieval_turns)
    base = Answer(
        status="unavailable",
        question=question,
        model_task=model_task,
        top_k=top_k,
        min_score=min_score,
        history_count=len(turns),
        retrieval_query=query,
    )

    def done(**changes: Any) -> Answer:
        answer = replace(base, duration_ms=int((time.monotonic() - started) * 1000), **changes)
        if answer.detail:
            log.warning("answer %s for business %s: %s", answer.status, business_id, answer.detail)
        return answer

    # 1. Search this business's knowledge (kb.search drops anything from another business),
    #    with the previous customer turn(s) joined to the question when there is history.
    try:
        results = kb.search(db, retriever, business_id, query, limit=top_k)
    except kb.PipelineUnavailable as exc:
        return done(status="unavailable", detail=f"search: {exc}")

    # 2. Relevance cutoff: with nothing left, don't call the model.
    relevant = [r for r in results if r.get("score") is not None and r["score"] >= min_score]
    if not relevant:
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
    messages = build_messages(question, sources, turns)
    try:
        reply = _invoke(llm, messages, config.timeout_seconds)
    except TimeoutError as exc:
        return done(status="timeout", sources=tuple(sources), detail=str(exc))
    except LLMError as exc:
        return done(status="unavailable", sources=tuple(sources), detail=str(exc))

    # 6. The result: status, text and which sources were cited.
    text = _THINK.sub("", reply or "").strip()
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
    """Log an answer to knowledge_questions (source "admin" or "whatsapp") and commit."""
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
        duration_ms=answer.duration_ms,
    )
    db.add(row)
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
    )
