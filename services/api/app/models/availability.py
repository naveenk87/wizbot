"""Room availability: each unit's cached nights and rates, and each contact's last check
(WIZ-47, WIZ-49).

Purpose:
    availability_feeds keeps one row per business and unit (room): the taken nights and
    nightly rates from the last good read of MeruSync's Book Now endpoint, the price terms
    (currency, adults in the price, extra adult price), when it was fetched, and how the last
    try went. A failed fetch never clears the last good copy. (WIZ-47 created it for calendar
    feeds; migration 0013 repurposed it per unit.)

    availability_checks keeps one row per contact: the last availability check an auto-reply
    made for them (dates asked, which units were free, how old the data was), for the Chats
    page's right panel. It is replaced by the next check and goes with the contact.

How it is used:
    app.services.availability reads and writes both tables; app.api.availability serves them.
    Migrations 0012, 0013 and 0016 shape them; change the model and a new migration together.

Contents:
    FEED_STATUSES, CHECK_STATUSES: the allowed status values.
    AvailabilityFeed: one cached unit.
    AvailabilityCheck: one contact's last check.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.messaging import BUSINESS_ID_LENGTH

AvailabilityJSON = JSON().with_variant(JSONB(), "postgresql")

# never: configured but not fetched yet; ok: the last try worked; error: it failed (the last
# good copy, if any, is still there).
FEED_STATUSES = ("never", "ok", "error")
# free: at least one unit free; none_free: every unit taken; unconfirmed: the data was missing
# or stale, so the guest was told the team will confirm; dates_needed: they asked without
# usable dates; too_far_ahead: the dates are months ahead or past the nights fetched, so the
# guest was told someone from the team will get back to them (WIZ-79).
CHECK_STATUSES = ("free", "none_free", "unconfirmed", "dates_needed", "too_far_ahead")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class AvailabilityFeed(Base):
    """One unit of one business, as last fetched."""

    __tablename__ = "availability_feeds"
    __table_args__ = (CheckConstraint(_in("last_status", FEED_STATUSES), name="last_status"),)

    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH), primary_key=True)
    feed_key: Mapped[str] = mapped_column(
        String(64), primary_key=True, comment="The unit's key in AVAILABILITY_PROPERTIES."
    )
    blocked_nights: Mapped[list[str]] = mapped_column(
        AvailabilityJSON,
        comment="ISO dates of the nights the unit is taken, from the last good fetch.",
    )
    nightly_rates: Mapped[dict[str, Any]] = mapped_column(
        AvailabilityJSON,
        default=dict,
        comment="ISO date -> direct-booking nightly rate, from the last good fetch.",
    )
    currency: Mapped[str] = mapped_column(String(8), default="INR")
    adults_in_price: Mapped[int | None] = mapped_column(Integer)
    max_adults: Mapped[int | None] = mapped_column(Integer)
    max_capacity: Mapped[int | None] = mapped_column(
        Integer, comment="The most people, adults and children (MeruSync's MaxCapacity)."
    )
    extra_adult_price: Mapped[float | None] = mapped_column(
        Numeric(12, 2, asdecimal=False), comment="Added per extra adult per night."
    )
    fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When blocked_nights and nightly_rates were fetched (last good fetch).",
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str] = mapped_column(String(16), default="never")
    last_error: Mapped[str | None] = mapped_column(
        String(200), comment="Why the last try failed (fixed text)."
    )
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AvailabilityCheck(Base):
    """The last availability check made for one contact's auto-reply."""

    __tablename__ = "availability_checks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_availability_checks_business_contact_contacts",
            ondelete="CASCADE",
        ),
        CheckConstraint(_in("status", CHECK_STATUSES), name="status"),
        Index("ix_availability_checks_business_id", "business_id"),
    )

    contact_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column()
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    check_in: Mapped[date | None] = mapped_column(Date)
    check_out: Mapped[date | None] = mapped_column(Date)
    result: Mapped[dict[str, Any]] = mapped_column(
        AvailabilityJSON,
        comment="Free and taken unit names, party size, year_assumed, data age; no guest text.",
    )
