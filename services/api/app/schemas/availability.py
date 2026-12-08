"""Response models for the availability routes (WIZ-47).

Purpose:
    The shapes GET /v1/availability and GET /v1/contacts/{id}/availability-check return, so
    the OpenAPI document (and the Schemathesis contract tests) describe them. No feed URL
    appears in either.

How it is used:
    app.api.availability uses them as response_model; app.services.availability builds the
    snapshot dict they validate.

Contents:
    FeedOut, AvailabilityOut: the snapshot. CheckResult, CheckOut: a contact's last check.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel


class FeedOut(BaseModel):
    """One feed as last fetched. `blocked` holds [start, end) ISO date ranges."""

    key: str
    unit: str
    scope: Literal["property", "unit"]
    room_code: str | None = None
    book_url: str | None = None
    status: Literal["never", "ok", "error"]
    last_error: str | None = None
    fetched_at: datetime | None = None
    last_attempt_at: datetime | None = None
    age_seconds: int | None = None
    stale: bool
    event_count: int
    blocked_night_count: int
    blocked: list[list[str]]


class AvailabilityOut(BaseModel):
    """A business's availability feeds. status: not_configured, ok, stale or unavailable."""

    enabled: bool
    status: Literal["not_configured", "ok", "stale", "unavailable"]
    generated_at: datetime
    stale_after_minutes: int
    fetched_at: datetime | None = None
    age_seconds: int | None = None
    feeds: list[FeedOut]


class CheckResult(BaseModel):
    """What a check found: unit names, numbers and flags (never guest text)."""

    free_units: list[str] = []
    taken_units: list[str] = []
    unknown_units: list[str] = []
    nights: int | None = None
    party_size: int | None = None
    year_assumed: bool = False
    data_status: str | None = None
    data_age_seconds: int | None = None


class CheckOut(BaseModel):
    """A contact's last availability check, made for an auto-reply."""

    contact_id: uuid.UUID
    conversation_id: uuid.UUID | None = None
    checked_at: datetime
    status: Literal["free", "none_free", "unconfirmed", "dates_needed"]
    check_in: date | None = None
    check_out: date | None = None
    result: CheckResult
