"""Response models for the availability routes (WIZ-47, WIZ-49).

Purpose:
    The shapes GET /v1/availability and GET /v1/contacts/{id}/availability-check return, so
    the OpenAPI document (and the Schemathesis contract tests) describe them. Each "feed" is
    one unit (room) as last read from MeruSync's Book Now endpoint, with its nightly rates.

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
    """One unit as last fetched. `blocked` holds [start, end) ISO date ranges of taken nights;
    `rates` maps ISO dates to the direct-booking nightly rate in `currency`, for up to
    `adults_in_price` adults (each extra adult adds `extra_adult_price` per night).
    `capacity` is the most people, adults and children; `covers` is the keys of the units a
    full_house unit is made of (WIZ-79)."""

    key: str
    unit: str
    scope: Literal["unit", "full_house"]
    covers: list[str] = []
    room_code: str | None = None
    book_url: str | None = None
    status: Literal["never", "ok", "error"]
    last_error: str | None = None
    fetched_at: datetime | None = None
    last_attempt_at: datetime | None = None
    age_seconds: int | None = None
    stale: bool
    blocked_night_count: int
    blocked: list[list[str]]
    currency: str
    adults_in_price: int | None = None
    max_adults: int | None = None
    capacity: int | None = None
    extra_adult_price: float | None = None
    rates: dict[str, float]


class AvailabilityOut(BaseModel):
    """A business's units. status: not_configured, ok, stale or unavailable.
    `known_until` is the first night there is no data for: a stay must check out by then to be
    checked (WIZ-79)."""

    enabled: bool
    status: Literal["not_configured", "ok", "stale", "unavailable"]
    source: Literal["merusync"]
    generated_at: datetime
    stale_after_minutes: int
    book_url: str | None = None
    fetched_at: datetime | None = None
    age_seconds: int | None = None
    known_until: date | None = None
    feeds: list[FeedOut]


class CheckResult(BaseModel):
    """What a check found: unit names, numbers and flags (never guest text)."""

    free_units: list[str] = []
    taken_units: list[str] = []
    unknown_units: list[str] = []
    prices: dict[str, float] = {}
    currency: str | None = None
    price_from: bool = False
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
    status: Literal["free", "none_free", "unconfirmed", "dates_needed", "too_far_ahead"]
    check_in: date | None = None
    check_out: date | None = None
    result: CheckResult
