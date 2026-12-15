"""The LLM call log (WIZ-41): writing one row per chat model call, purging, and reading it.

Purpose:
    When an answer is wrong, slow or times out, the admin needs to see exactly what went to the
    model and what came back. The model wrapper (ai/llm.py) hands every finished call to
    LLMCallRecorder, which writes an llm_calls row: the prompt as sent, the raw reply, tokens,
    latency, cost estimate, status and the caller's context. LLMCallReader serves the LLM call
    log page and its JSON API: filtered, newest-first pages with totals, and one call in full.

    Privacy: the prompt holds customer messages, chat history and the customer summary, which
    are never written to application logs, the webhook log or knowledge_questions. llm_calls
    is the deliberate exception, behind LLM_LOG_ADMIN_EMAILS, business scoping and a short
    retention (LLM_CALL_LOG_RETENTION_DAYS, 14 days). Nothing from it is ever logged: warnings
    here name the exception type only. LLM_CALL_LOG_STORE_TEXT false keeps only metadata.

How it is used:
    main.create_app builds LLMCallRecorder(session_factory, settings), passes it to
    ModelRegistry.use_call_log, and runs purge_loop(...) in its lifespan. routers/llm_log.py
    uses LLMCallReader for /llm-log, /llm-log/{id}, /api/llm-calls and /api/llm-calls/{id}.
    answering.save_question calls link_question(...) to link a call and its answer both ways.
    `python -m wizbot_admin.llm_log` runs one purge from the command line.

Contents:
    STATUSES, TASKS, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, TRUNCATED_MARKER.
    estimate_cost(provider, model, input, output, prices): USD estimate or None.
    LLMCallRecorder: record(call), mark_timeout(call, elapsed_ms).
    link_question(db, call_id, question_id): set llm_calls.knowledge_question_id.
    purge_old_calls(session_factory, retention_days), purge_loop(...): retention.
    Filters, parse_filters(params): validated list filters.
    LLMCallReader: page(filters, scope), get(call_id, scope), totals in page().
    summary(row, business_names), detail(row, business_names): the JSON shapes.
    highlight_tags(text): prompt text as HTML with the tagged blocks marked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from markupsafe import Markup, escape
from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker, undefer

from .ai.call_log import SOURCES, CallRecord
from .models import Business, LLMCall
from .prompting import PROMPT_TAGS

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger("wizbot_admin.llm_log")

STATUSES = ("ok", "max_tokens", "error", "timeout", "late")
TASKS = ("answer", "chat_reply", "summarise")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
PREVIEW_CHARS = 160
TRUNCATED_MARKER = "\n…[cut short: {n} more characters not stored]"
# Most latencies read to work out p50/p95 for one filtered range.
PERCENTILE_SAMPLE = 20_000


def estimate_cost(
    provider: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    prices: tuple[tuple[str, float, float], ...],
) -> float | None:
    """USD estimate from LLM_PRICES (per million tokens). Ollama is free; unknown is None."""
    if provider == "ollama":
        return 0.0
    if input_tokens is None and output_tokens is None:
        return None
    for key, per_in, per_out in prices:
        if key == f"{provider}:{model}":
            return round(((input_tokens or 0) * per_in + (output_tokens or 0) * per_out) / 1e6, 8)
    return None


def _cut(text: str | None, limit: int) -> tuple[str | None, bool]:
    if text is None or limit <= 0 or len(text) <= limit:
        return text, False
    return text[:limit] + TRUNCATED_MARKER.format(n=len(text) - limit), True


def _preview(messages: list[dict[str, str]]) -> str | None:
    for message in reversed(messages):
        if message.get("role") == "human":
            text = " ".join((message.get("content") or "").split())
            # The answer prompt puts the question last, after the tagged blocks.
            tail = text.rsplit(">", 1)[-1].strip() or text
            return tail[:PREVIEW_CHARS] or None
    return None


class LLMCallRecorder:
    """Writes llm_calls rows for the model wrapper; never raises into a reply."""

    def __init__(self, session_factory: sessionmaker, settings: Settings) -> None:
        """Rows go through `session_factory`; switches, size cap and prices from `settings`."""
        self.session_factory = session_factory
        self.enabled = settings.llm_call_log_enabled
        self.store_text = settings.llm_call_log_store_text
        self.max_chars = settings.llm_call_log_max_chars
        self.prices = settings.llm_prices
        # One writer at a time, so a timeout and its late answer can't both insert.
        self._lock = threading.Lock()

    def _values(self, call: CallRecord) -> dict[str, Any]:
        ctx = call.context
        request_chars = sum(len(m.get("content") or "") for m in call.request_messages)
        values: dict[str, Any] = {
            "created_at": call.created_at,
            "finished_at": call.finished_at,
            "duration_ms": call.duration_ms,
            "business_id": ctx.business_id,
            "admin_user_id": ctx.admin_user_id,
            "source": ctx.source,
            "model_task": call.task,
            "provider": call.provider,
            "model": call.model,
            "response_model": call.response_model if call.response_model != call.model else None,
            "request_params": call.request_params,
            "stop_reason": call.stop_reason,
            "input_tokens": call.input_tokens,
            "output_tokens": call.output_tokens,
            "total_tokens": call.total_tokens,
            "cache_read_tokens": call.cache_read_tokens,
            "cache_write_tokens": call.cache_write_tokens,
            "estimated_cost_usd": estimate_cost(
                call.provider, call.model, call.input_tokens, call.output_tokens, self.prices
            ),
            "status": call.status,
            "error": call.error,
            "conversation_id": ctx.conversation_id,
            "contact_id": ctx.contact_id,
            "stage": ctx.stage,
            "retry_of": ctx.retry_of,
            "request_chars": request_chars,
            "response_chars": len(call.response_text) if call.response_text is not None else None,
            "text_stored": self.store_text,
        }
        if self.store_text:
            truncated = False
            messages = []
            for m in call.request_messages:
                content, cut = _cut(m.get("content") or "", self.max_chars)
                truncated |= cut
                messages.append({"role": m.get("role", ""), "content": content})
            response, cut = _cut(call.response_text, self.max_chars)
            values.update(
                request_messages=messages,
                response_text=response,
                preview=_preview(call.request_messages),
                text_truncated=truncated or cut,
            )
        else:
            values.update(request_messages=None, response_text=None, preview=None)
        return values

    def _write(self, call: CallRecord, *, only_if_absent_or_timeout: bool) -> None:
        values = self._values(call)
        with self._lock, self.session_factory() as db:
            row = db.get(LLMCall, call.id)
            if row is None:
                db.add(LLMCall(id=call.id, **values))
            elif only_if_absent_or_timeout:
                return  # the call finished first; keep its real result
            else:
                for key, value in values.items():
                    setattr(row, key, value)
            db.commit()

    def record(self, call: CallRecord) -> None:
        """Save a finished call: a new row, or the timeout row of the same call, now "late"."""
        if self.enabled:
            self._write(call, only_if_absent_or_timeout=False)

    def mark_timeout(self, call: CallRecord, elapsed_ms: int) -> None:
        """Save a call its caller gave up on (status timeout, elapsed time), unless it finished."""
        if not self.enabled:
            return
        try:
            snapshot = CallRecord(
                provider=call.provider,
                model=call.model,
                task=call.task,
                request_messages=call.request_messages,
                request_params=call.request_params,
                context=call.context,
                id=call.id,
                created_at=call.created_at,
                started=call.started,
                status="timeout",
                error=f"no reply within {elapsed_ms / 1000:g}s; the caller stopped waiting",
                duration_ms=elapsed_ms,
                finished_at=datetime.now(UTC),
            )
            self._write(snapshot, only_if_absent_or_timeout=True)
        except Exception as exc:  # noqa: BLE001 - the log must never break a reply
            log.warning("llm call log: could not record a timeout (%s)", type(exc).__name__)


def link_question(db: Session, call_id: str | None, question_id: str) -> None:
    """Point the call at the knowledge_questions row it answered (caller commits)."""
    if call_id:
        db.execute(
            update(LLMCall).where(LLMCall.id == call_id).values(knowledge_question_id=question_id)
        )


# ----- Retention -----


def purge_old_calls(
    session_factory: sessionmaker, retention_days: int, now: datetime | None = None
) -> int:
    """Delete calls older than `retention_days` (0 keeps everything); returns how many."""
    if retention_days <= 0:
        return 0
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    with session_factory() as db:
        result = db.execute(delete(LLMCall).where(LLMCall.created_at < cutoff))
        db.commit()
        return result.rowcount or 0


def _purge_now(session_factory: sessionmaker, settings: Settings) -> None:
    try:
        deleted = purge_old_calls(session_factory, settings.llm_call_log_retention_days)
        if deleted:
            log.info("llm call log: purged %d old calls", deleted)
    except Exception as exc:  # noqa: BLE001 - keep purging on the next round
        log.warning("llm call log: purge failed (%s)", type(exc).__name__)


async def purge_loop(session_factory: sessionmaker, settings: Settings) -> None:
    """Purge old calls every LLM_CALL_LOG_PURGE_INTERVAL_SECONDS until cancelled."""
    interval = max(60, settings.llm_call_log_purge_interval_seconds)
    while True:
        await asyncio.sleep(interval)
        await asyncio.to_thread(_purge_now, session_factory, settings)


def start_purge(session_factory: sessionmaker, settings: Settings) -> asyncio.Task | None:
    """Purge once now (before the app serves), then start purge_loop as a task.

    Returns None when retention keeps everything (LLM_CALL_LOG_RETENTION_DAYS 0)."""
    if settings.llm_call_log_retention_days <= 0:
        return None
    _purge_now(session_factory, settings)
    return asyncio.create_task(purge_loop(session_factory, settings))


# ----- Reading -----


@dataclass(frozen=True)
class Filters:
    """Validated filters for one page of the log. Dates are inclusive, in UTC."""

    date_from: date | None = None
    date_to: date | None = None
    source: str | None = None
    task: str | None = None
    model: str | None = None
    status: str | None = None
    business: str | None = None
    slow: float | None = None  # seconds
    conversation: str | None = None
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE
    errors: list[str] = field(default_factory=list)

    def query(self, **changes: Any) -> dict[str, str]:
        """These filters as query parameters (for links), with `changes` applied."""
        values: dict[str, Any] = {
            "from": self.date_from.isoformat() if self.date_from else None,
            "to": self.date_to.isoformat() if self.date_to else None,
            "source": self.source,
            "task": self.task,
            "model": self.model,
            "status": self.status,
            "business": self.business,
            "slow": f"{self.slow:g}" if self.slow is not None else None,
            "conversation": self.conversation,
            "page": self.page if self.page != 1 else None,
            "page_size": self.page_size if self.page_size != DEFAULT_PAGE_SIZE else None,
        }
        values.update(changes)
        return {k: str(v) for k, v in values.items() if v not in (None, "")}


def parse_filters(params: Mapping[str, str]) -> Filters:
    """Read filters from query parameters; anything invalid is dropped and listed in errors.

    Parameters: from, to (dates), source, task, status (from their lists), model (exact),
    business (id; operators only), slow (seconds), conversation (id), page, page_size.
    """
    errors: list[str] = []

    def get(name: str) -> str:
        return (params.get(name) or "").strip()

    def choice(name: str, allowed: tuple[str, ...]) -> str | None:
        value = get(name)
        if value and value not in allowed:
            errors.append(f"{name} must be one of {', '.join(allowed)}.")
            return None
        return value or None

    def day(name: str) -> date | None:
        if not get(name):
            return None
        try:
            return date.fromisoformat(get(name)[:10])
        except ValueError:
            errors.append(f"{name} must be a date like 2026-12-04.")
            return None

    def number(name: str, low: float, high: float, whole: bool) -> float | None:
        if not get(name):
            return None
        try:
            value = int(get(name)) if whole else float(get(name))
        except ValueError:
            value = None
        if value is None or not low <= value <= high:
            kind = "a whole number" if whole else "a number"
            errors.append(f"{name} must be {kind} from {low:g} to {high:g}.")
            return None
        return value

    page = number("page", 1, 1_000_000, True)
    page_size = number("page_size", 1, MAX_PAGE_SIZE, True)
    return Filters(
        date_from=day("from"),
        date_to=day("to"),
        source=choice("source", SOURCES),
        task=get("task")[:64] or None,
        model=get("model")[:200] or None,
        status=choice("status", STATUSES),
        business=get("business")[:36] or None,
        slow=number("slow", 0, 3600, False),
        conversation=get("conversation")[:64] or None,
        page=int(page or 1),
        page_size=int(page_size or DEFAULT_PAGE_SIZE),
        errors=errors,
    )


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # SQLite drops the zone; we always write UTC.
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def summary(row: LLMCall, business_names: Mapping[str, str]) -> dict[str, Any]:
    """One call as a list item: metadata and the preview, no prompt or reply text."""
    return {
        "id": row.id,
        "created_at": _iso(row.created_at),
        "finished_at": _iso(row.finished_at),
        "duration_ms": row.duration_ms,
        "business_id": row.business_id,
        "business_name": business_names.get(row.business_id or ""),
        "source": row.source,
        "model_task": row.model_task,
        "provider": row.provider,
        "model": row.model,
        "response_model": row.response_model,
        "status": row.status,
        "error": row.error,
        "stop_reason": row.stop_reason,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "total_tokens": row.total_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_write_tokens": row.cache_write_tokens,
        "estimated_cost_usd": row.estimated_cost_usd,
        "conversation_id": row.conversation_id,
        "contact_id": row.contact_id,
        "stage": row.stage,
        "knowledge_question_id": row.knowledge_question_id,
        "retry_of": row.retry_of,
        "request_chars": row.request_chars,
        "response_chars": row.response_chars,
        "text_stored": row.text_stored,
        "text_truncated": row.text_truncated,
        "preview": row.preview,
    }


def detail(row: LLMCall, business_names: Mapping[str, str]) -> dict[str, Any]:
    """One call in full: the messages as sent, the params and the raw reply."""
    return {
        **summary(row, business_names),
        "admin_user_id": row.admin_user_id,
        "request_messages": row.request_messages,
        "request_params": row.request_params or {},
        "response_text": row.response_text,
    }


def _percentile(sorted_values: list[int], fraction: float) -> int | None:
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, round(fraction * (len(sorted_values) - 1))))
    return sorted_values[index]


class LLMCallReader:
    """Reads llm_calls for the page and the API. `scope` is a business id, or None for all."""

    def __init__(self, session_factory: sessionmaker) -> None:
        """A reader using sessions from `session_factory` (the admin database)."""
        self.session_factory = session_factory

    @staticmethod
    def _scope(scope: str | None) -> list[Any]:
        if scope is None:
            return []
        return [or_(LLMCall.business_id == scope, LLMCall.business_id.is_(None))]

    def _where(self, filters: Filters, scope: str | None) -> list[Any]:
        c = LLMCall
        clauses = self._scope(scope)
        if filters.date_from:
            clauses.append(c.created_at >= datetime.combine(filters.date_from, time.min, UTC))
        if filters.date_to:
            end = datetime.combine(filters.date_to + timedelta(days=1), time.min, UTC)
            clauses.append(c.created_at < end)
        if filters.source:
            clauses.append(c.source == filters.source)
        if filters.task:
            clauses.append(c.model_task == filters.task)
        if filters.model:
            clauses.append(c.model == filters.model)
        if filters.status:
            clauses.append(c.status == filters.status)
        if filters.business and scope is None:
            clauses.append(c.business_id == filters.business)
        if filters.slow is not None:
            clauses.append(c.duration_ms >= int(filters.slow * 1000))
        if filters.conversation:
            clauses.append(c.conversation_id == filters.conversation)
        return clauses

    def _names(self, db: Session, ids: set[str]) -> dict[str, str]:
        ids.discard("")
        if not ids:
            return {}
        return dict(
            db.execute(select(Business.id, Business.name).where(Business.id.in_(ids))).all()
        )

    def page(self, filters: Filters, scope: str | None) -> dict[str, Any]:
        """One page of summaries, newest first, with totals for the whole filtered range."""
        where = self._where(filters, scope)
        c = LLMCall
        with self.session_factory() as db:
            totals_row = db.execute(
                select(
                    func.count(),
                    func.sum(c.input_tokens),
                    func.sum(c.output_tokens),
                    func.sum(c.estimated_cost_usd),
                    func.sum(case((c.status == "error", 1), else_=0)),
                    func.sum(case((c.status.in_(("timeout", "late")), 1), else_=0)),
                    func.sum(case((c.status == "max_tokens", 1), else_=0)),
                ).where(*where)
            ).one()
            durations = sorted(
                d
                for d in db.scalars(
                    select(c.duration_ms)
                    .where(*where, c.duration_ms.is_not(None))
                    .order_by(c.created_at.desc())
                    .limit(PERCENTILE_SAMPLE)
                )
            )
            rows = list(
                db.scalars(
                    select(c)
                    .where(*where)
                    .order_by(c.created_at.desc(), c.id.desc())
                    .limit(filters.page_size)
                    .offset((filters.page - 1) * filters.page_size)
                )
            )
            names = self._names(db, {r.business_id or "" for r in rows})
            models = list(
                db.scalars(select(c.model).where(*self._scope(scope)).distinct().limit(50))
            )
            tasks = list(
                db.scalars(select(c.model_task).where(*self._scope(scope)).distinct().limit(50))
            )
        total = totals_row[0] or 0
        return {
            "items": [summary(r, names) for r in rows],
            "page": filters.page,
            "page_size": filters.page_size,
            "total": total,
            "pages": max(1, -(-total // filters.page_size)),
            "totals": {
                "calls": total,
                "input_tokens": int(totals_row[1] or 0),
                "output_tokens": int(totals_row[2] or 0),
                "estimated_cost_usd": round(float(totals_row[3] or 0), 6),
                "errors": int(totals_row[4] or 0),
                "timeouts": int(totals_row[5] or 0),
                "max_tokens": int(totals_row[6] or 0),
                "p50_ms": _percentile(durations, 0.5),
                "p95_ms": _percentile(durations, 0.95),
            },
            "models": sorted(m for m in models if m),
            "tasks": sorted({*TASKS, *(t for t in tasks if t)}),
        }

    def get(self, call_id: str, scope: str | None) -> dict[str, Any] | None:
        """One call in full, or None if there is none (or it belongs to another business)."""
        with self.session_factory() as db:
            row = db.scalars(
                select(LLMCall)
                .options(undefer(LLMCall.request_messages), undefer(LLMCall.response_text))
                .where(LLMCall.id == call_id[:36], *self._scope(scope))
            ).first()
            if row is None:
                return None
            return detail(row, self._names(db, {row.business_id or ""}))

    def businesses(self) -> list[tuple[str, str]]:
        """Every business (id, name), for the operator's business filter."""
        with self.session_factory() as db:
            return [
                tuple(r)
                for r in db.execute(select(Business.id, Business.name).order_by(Business.name))
            ]


_TAG_HTML = re.compile(r"&lt;/?(?:" + "|".join(PROMPT_TAGS) + r")\b.*?&gt;", re.I)


def highlight_tags(text: str | None) -> Markup:
    """Escaped prompt text with each <chunk>, <customer>, <stage>, ... tag wrapped in a span."""
    escaped = str(escape(text or ""))
    return Markup(_TAG_HTML.sub(lambda m: f'<span class="prompt-tag">{m.group(0)}</span>', escaped))


def pretty(value: Any) -> str:
    """Indented JSON for the detail page and the copy button."""
    return json.dumps(value, indent=2, ensure_ascii=False)


if __name__ == "__main__":  # pragma: no cover - `python -m wizbot_admin.llm_log`
    from .config import Settings as _Settings
    from .db import make_engine

    logging.basicConfig(level=logging.INFO)
    _settings = _Settings.from_env()
    _factory = sessionmaker(bind=make_engine(_settings.database_url))
    print(f"purged {purge_old_calls(_factory, _settings.llm_call_log_retention_days)} calls")
