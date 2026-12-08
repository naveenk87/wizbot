"""The business's own booking register: bookings and the room-nights they hold (WIZ-48).

Purpose:
    Bookings arrive through POST /v1/bookings (an OTA, the MeruSync email reader or a person
    sends the details; nothing here parses emails). Booking is one row per booking, as in the
    "Booking Register" tab of the property's sheet. BookingRoomNight is the "Availability" tab
    as rows: one per booked room per night (check-in night up to the night before check-out).

    Only active (confirmed) bookings hold room-nights: cancelling deletes them, so a room-night
    is free when no row holds it. The unique (business_id, room_code, night) constraint is the
    clash rule (one active booking per room per night), enforced by the database as well as
    checked first by app.services.bookings to name the clashing booking.

    Amounts are what the caller says was received (INR, 2 dp): no commission or tax maths.
    Guest name and phone are personal data; nothing logs them.

How it is used:
    Read and written by app.services.bookings; re-exported from app.models. Migration 0013
    creates the tables; change the two together. booking_room_nights is also an availability
    source next to the MeruSync iCal feed (WIZ-47): see app.services.bookings.booked_nights.

Contents:
    ROOM_CODES: R1..R7. FULL_HOUSE_ROOMS: what FULL_HOUSE blocks (R1..R6, never R7).
    BookingSource: the channels, with SOURCE_LABELS for display.
    BookingStatus: confirmed or cancelled.
    Booking: one booking. BookingRoomNight: one room held for one night.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.messaging import BUSINESS_ID_LENGTH

ROOM_CODES: tuple[str, ...] = ("R1", "R2", "R3", "R4", "R5", "R6", "R7")
FULL_HOUSE = "FULL_HOUSE"
# Naveen, 2026-12-08: "Full House" is the six rooms of the house; R7 is separate and is only
# blocked when a booking lists it.
FULL_HOUSE_ROOMS: tuple[str, ...] = ("R1", "R2", "R3", "R4", "R5", "R6")


class BookingSource(StrEnum):
    """Where a booking came from. Keys are stable; labels live in SOURCE_LABELS."""

    WALK_IN = "walk_in"
    BOOKING_COM = "booking_com"
    MMT = "mmt"
    GOIBIBO = "goibibo"
    AIRBNB = "airbnb"
    AGODA = "agoda"
    EXPEDIA = "expedia"


SOURCE_LABELS: dict[BookingSource, str] = {
    BookingSource.WALK_IN: "Walk-in",
    BookingSource.BOOKING_COM: "Booking.com",
    BookingSource.MMT: "MMT",
    BookingSource.GOIBIBO: "Goibibo",
    BookingSource.AIRBNB: "Airbnb",
    BookingSource.AGODA: "Agoda",
    BookingSource.EXPEDIA: "Expedia",
}


class BookingStatus(StrEnum):
    """A confirmed booking holds its room-nights; a cancelled one holds none."""

    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


def _enum(enum: type[StrEnum], name: str) -> Enum:
    # A checked VARCHAR, like the other models, so adding a value is a plain migration.
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=16,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class Booking(Base):
    """One booking: guest, channel, dates, rooms and the amount received."""

    __tablename__ = "bookings"
    __table_args__ = (
        # Idempotency: the same channel booking number from the same source is one booking.
        Index(
            "uq_bookings_business_source_channel_number",
            "business_id",
            "source",
            "channel_booking_number",
            unique=True,
            postgresql_where=text("channel_booking_number IS NOT NULL"),
            sqlite_where=text("channel_booking_number IS NOT NULL"),
        ),
        Index("ix_bookings_business_id_check_in", "business_id", "check_in"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    source: Mapped[BookingSource] = mapped_column(_enum(BookingSource, "source"))
    channel_booking_number: Mapped[str | None] = mapped_column(
        String(64), comment="The channel's reservation number; null for most walk-ins."
    )
    guest_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(32))
    check_in: Mapped[date] = mapped_column(Date, comment="Property-local (IST) check-in date.")
    check_out: Mapped[date] = mapped_column(Date, comment="Property-local (IST) check-out date.")
    nights: Mapped[int] = mapped_column(Integer, comment="check_out - check_in, in days.")
    adults: Mapped[int] = mapped_column(Integer)
    children: Mapped[int] = mapped_column(Integer)
    listed_rooms: Mapped[str] = mapped_column(
        String(64), comment="The rooms the booking listed, comma-separated (R1..R7, FULL_HOUSE)."
    )
    full_house: Mapped[bool] = mapped_column(Boolean, comment="The booking listed FULL_HOUSE.")
    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), comment="Amount received (grand total), INR, as sent: no commission/tax."
    )
    status: Mapped[BookingStatus] = mapped_column(_enum(BookingStatus, "status"))
    notes: Mapped[str | None] = mapped_column(Text, comment="Notes / special requests as sent.")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BookingRoomNight(Base):
    """One room held by an active booking for one night (the Availability tab, as rows)."""

    __tablename__ = "booking_room_nights"
    __table_args__ = (
        # The clash rule: one active booking per room per night.
        UniqueConstraint(
            "business_id", "room_code", "night", name="uq_booking_room_nights_room_night"
        ),
        Index("ix_booking_room_nights_business_id_night", "business_id", "night"),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE"), primary_key=True
    )
    room_code: Mapped[str] = mapped_column(String(8), primary_key=True)
    night: Mapped[date] = mapped_column(
        Date, primary_key=True, comment="The night of this date (check-in up to check-out - 1)."
    )
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
