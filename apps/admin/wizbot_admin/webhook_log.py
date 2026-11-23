"""Reading the WhatsApp webhook call log for the admin's Webhook log page (WIZ-24).

Purpose:
    The API (services/api) writes one webhook_events row for every call WhatsApp makes to its
    webhook. This module reads them: a filtered, newest-first page of summaries, and one event
    in full. The admin app never writes the table and never creates it; the API's Alembic
    migration 0004 does.

How it is used:
    wizbot_admin.main builds a WebhookLogReader on the API's database
    (Settings.effective_webhook_log_database_url) and uses it for /webhook-log,
    /webhook-log/{id}, /api/webhook-events and /api/webhook-events/{id}. Tests create the table
    on SQLite with `metadata.create_all` (see tests/test_webhook_log.py).

Contents:
    metadata, webhook_events: the table, as the API's migration defines it.
    EVENT_TYPES, SIGNATURE_RESULTS, PROCESSING_RESULTS: the values its enum columns hold.
    MAX_PAGE_SIZE, DEFAULT_PAGE_SIZE: pagination limits.
    Filters, parse_filters(params): validated filters from a query string.
    WebhookLogUnavailable: the table can't be read (missing, or the database is down).
    WebhookLogReader: page(filters) and get(event_id).
    summary(row), detail(row): the JSON shapes the API returns.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    Uuid,
    func,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

EVENT_TYPES = ("message", "status", "verification", "other")
SIGNATURE_RESULTS = ("valid", "invalid", "missing", "not_configured", "not_applicable")
PROCESSING_RESULTS = ("pending", "processed", "ignored", "rejected", "failed")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

BodyJSON = JSON().with_variant(JSONB(), "postgresql")

# Kept apart from wizbot_admin.models.Base so the admin's create_all never creates it.
metadata = MetaData()
webhook_events = Table(
    "webhook_events",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("method", String(8), nullable=False),
    Column("signature_result", String(16), nullable=False),
    Column("response_code", Integer, nullable=False),
    Column("event_type", String(16), nullable=False),
    Column("processing_result", String(16), nullable=False),
    Column("processing_error", Text),
    Column("business_id", String(64)),
    Column("phone_number_id", String(64)),
    Column("display_phone_number", String(32)),
    Column("contact_number", String(32)),
    Column("wamid", String(256)),
    Column("query_params", BodyJSON),
    Column("raw_body", Text),
    Column("body", BodyJSON),
    Column("body_bytes", Integer, nullable=False, default=0),
    Column("body_truncated", Boolean, nullable=False, default=False),
)


class WebhookLogUnavailable(Exception):
    """The webhook log couldn't be read: the table is missing or the database is down."""


@dataclass(frozen=True)
class Filters:
    """Validated filters for one page of the log. Dates are inclusive, in UTC."""

    date_from: date | None = None
    date_to: date | None = None
    event_type: str | None = None
    signature: str | None = None
    status_code: int | None = None
    q: str | None = None
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE
    errors: list[str] = field(default_factory=list)

    def query(self, **changes: Any) -> dict[str, str]:
        """These filters as query parameters (for links), with `changes` applied."""
        values: dict[str, Any] = {
            "from": self.date_from.isoformat() if self.date_from else None,
            "to": self.date_to.isoformat() if self.date_to else None,
            "type": self.event_type,
            "signature": self.signature,
            "status_code": self.status_code,
            "q": self.q,
            "page": self.page if self.page != 1 else None,
            "page_size": self.page_size if self.page_size != DEFAULT_PAGE_SIZE else None,
        }
        values.update(changes)
        return {k: str(v) for k, v in values.items() if v not in (None, "")}


def _date(value: str, name: str, errors: list[str]) -> date | None:
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        errors.append(f"{name} must be a date like 2026-11-23.")
        return None


def _int(value: str, name: str, low: int, high: int, errors: list[str]) -> int | None:
    try:
        number = int(value)
    except ValueError:
        number = None
    if number is None or not low <= number <= high:
        errors.append(f"{name} must be a whole number from {low} to {high}.")
        return None
    return number


def parse_filters(params: Mapping[str, str]) -> Filters:
    """Read filters from query parameters; anything invalid is dropped and listed in errors.

    Parameters: from, to (dates), type, signature, status_code, q (wamid or phone number,
    partial matches allowed), page (from 1) and page_size (1 to MAX_PAGE_SIZE).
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

    date_from = _date(get("from"), "from", errors) if get("from") else None
    date_to = _date(get("to"), "to", errors) if get("to") else None
    status_code = _int(get("status_code"), "status_code", 100, 599, errors) if get("status_code") else None
    page = _int(get("page"), "page", 1, 1_000_000, errors) if get("page") else None
    page_size = (
        _int(get("page_size"), "page_size", 1, MAX_PAGE_SIZE, errors) if get("page_size") else None
    )
    return Filters(
        date_from=date_from,
        date_to=date_to,
        event_type=choice("type", EVENT_TYPES),
        signature=choice("signature", SIGNATURE_RESULTS),
        status_code=status_code,
        q=get("q")[:256] or None,
        page=page or 1,
        page_size=page_size or DEFAULT_PAGE_SIZE,
        errors=errors,
    )


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # SQLite drops the zone; the API always writes UTC.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def summary(row: Mapping[str, Any]) -> dict[str, Any]:
    """One event as a list item: everything except the bodies."""
    return {
        "id": str(row["id"]),
        "received_at": _iso(row["received_at"]),
        "method": row["method"],
        "event_type": row["event_type"],
        "signature_result": row["signature_result"],
        "response_code": row["response_code"],
        "processing_result": row["processing_result"],
        "processing_error": row["processing_error"],
        "business_id": row["business_id"],
        "phone_number_id": row["phone_number_id"],
        "display_phone_number": row["display_phone_number"],
        "contact_number": row["contact_number"],
        "wamid": row["wamid"],
        "body_bytes": row["body_bytes"],
        "body_truncated": row["body_truncated"],
    }


def detail(row: Mapping[str, Any]) -> dict[str, Any]:
    """One event in full, including the exact body received and the parsed JSON."""
    return {
        **summary(row),
        "query_params": row["query_params"],
        "raw_body": row["raw_body"],
        "body": row["body"],
    }


def pretty_json(value: Any) -> str:
    """Indented JSON for the detail page."""
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False)


class WebhookLogReader:
    """Reads webhook_events through a sync engine."""

    def __init__(self, engine: Engine) -> None:
        """A reader on `engine` (the API's database)."""
        self.engine = engine

    def _where(self, filters: Filters) -> list[Any]:
        t = webhook_events.c
        clauses: list[Any] = []
        if filters.date_from:
            clauses.append(t.received_at >= datetime.combine(filters.date_from, time.min, timezone.utc))
        if filters.date_to:
            end = datetime.combine(filters.date_to + timedelta(days=1), time.min, timezone.utc)
            clauses.append(t.received_at < end)
        if filters.event_type:
            clauses.append(t.event_type == filters.event_type)
        if filters.signature:
            clauses.append(t.signature_result == filters.signature)
        if filters.status_code is not None:
            clauses.append(t.response_code == filters.status_code)
        if filters.q:
            # Partial matches, so "+44 7700" style searches work without the plus or spaces.
            term = filters.q.replace(" ", "").lstrip("+")
            like = f"%{term.replace('%', '').replace('_', '')}%"
            clauses.append(
                or_(
                    t.wamid.ilike(like),
                    t.contact_number.ilike(like),
                    t.display_phone_number.ilike(like),
                    t.phone_number_id.ilike(like),
                )
            )
        return clauses

    def page(self, filters: Filters) -> dict[str, Any]:
        """One page of summaries, newest first, with the total count and page numbers."""
        where = self._where(filters)
        t = webhook_events.c
        columns = [c for c in webhook_events.c if c.name not in ("raw_body", "body", "query_params")]
        query = (
            select(*columns)
            .where(*where)
            .order_by(t.received_at.desc(), t.id.desc())
            .limit(filters.page_size)
            .offset((filters.page - 1) * filters.page_size)
        )
        try:
            with self.engine.connect() as conn:
                total = conn.execute(select(func.count()).select_from(webhook_events).where(*where)).scalar_one()
                rows = conn.execute(query).mappings().all()
        except SQLAlchemyError as exc:
            raise WebhookLogUnavailable(str(exc)) from exc
        pages = max(1, -(-total // filters.page_size))
        return {
            "items": [summary(r) for r in rows],
            "page": filters.page,
            "page_size": filters.page_size,
            "total": total,
            "pages": pages,
        }

    def get(self, event_id: str) -> dict[str, Any] | None:
        """One event in full, or None if there is no such event."""
        try:
            key = uuid.UUID(event_id)
        except ValueError:
            return None
        try:
            with self.engine.connect() as conn:
                row = conn.execute(select(webhook_events).where(webhook_events.c.id == key)).mappings().first()
        except SQLAlchemyError as exc:
            raise WebhookLogUnavailable(str(exc)) from exc
        return detail(row) if row else None
