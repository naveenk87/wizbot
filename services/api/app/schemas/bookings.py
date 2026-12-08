"""Request and response bodies of the booking API (WIZ-48).

Purpose:
    The JSON shapes for POST /v1/bookings, GET /v1/bookings/{id}, POST .../cancel and the
    room x night availability grid. BookingIn accepts the source and room spellings seen in the
    property's sheet and normalises them (app.services.bookings); nights is computed, never
    sent. Amounts are INR with 2 decimal places and are returned as strings ("12852.00") so
    no precision is lost.

How it is used:
    app.api.bookings validates BookingIn bodies and returns these as response_model.

Contents:
    BookingIn: the POST body. BookingOut: a stored booking.
    ClashOut, ClashDetail, ClashError: the 409 body.
    AvailabilityNight, AvailabilityOut: the grid.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.models.booking import (
    FULL_HOUSE,
    ROOM_CODES,
    SOURCE_LABELS,
    Booking,
    BookingSource,
    BookingStatus,
)
from app.schemas.conversations import utc
from app.services.bookings import (
    MAX_NIGHTS,
    BookingClash,
    BookingInput,
    listed_rooms_of,
    normalise_room,
    normalise_source,
    render_notes,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True)]
Amount = Annotated[Decimal, PlainSerializer(lambda v: f"{v:.2f}", return_type=str)]

_SOURCES_HELP = ", ".join(SOURCE_LABELS[s] for s in BookingSource)


class BookingIn(BaseModel):
    """POST body: one booking's details as the channel or the person sends them."""

    model_config = ConfigDict(extra="forbid")

    guest_name: Text = Field(min_length=1, max_length=200)
    source: Text = Field(
        min_length=1,
        max_length=32,
        description=(
            f"One of {_SOURCES_HELP}. Common spellings are accepted (BookingCom, AirBnB, "
            "Go Ibibo, MakeMyTrip, Walk In) and returned as the source key."
        ),
    )
    channel_booking_number: Text | None = Field(
        default=None,
        max_length=64,
        description=(
            "The channel's reservation number. Required except for walk-ins. A repeat POST with "
            "the same source and number updates that booking instead of adding another."
        ),
    )
    check_in: date = Field(description="Property-local (IST) check-in date.")
    check_out: date = Field(
        description=f"Property-local check-out date, after check_in, at most {MAX_NIGHTS} nights."
    )
    rooms: list[Annotated[str, StringConstraints(max_length=16)]] = Field(
        min_length=1,
        max_length=16,
        description=(
            f"The rooms the booking lists: any of {', '.join(ROOM_CODES)} and/or {FULL_HOUSE}. "
            f"{FULL_HOUSE} blocks R1-R6 only; R7 is blocked only when listed."
        ),
    )
    amount: Decimal = Field(
        ge=0,
        max_digits=12,
        decimal_places=2,
        description="Amount received (grand total), INR. Stored as sent: no commission or tax.",
    )
    adults: int = Field(ge=1, le=100)
    children: int = Field(default=0, ge=0, le=100)
    phone: Text | None = Field(default=None, max_length=32)
    notes: Text | None = Field(
        default=None, max_length=4000, description="Notes / special requests."
    )
    status: Literal["confirmed", "cancelled"] = Field(
        default="confirmed", description="cancelled frees the booking's room-nights."
    )

    @field_validator("source")
    @classmethod
    def _known_source(cls, value: str) -> str:
        return normalise_source(value).value

    @field_validator("rooms")
    @classmethod
    def _known_rooms(cls, value: list[str]) -> list[str]:
        codes = [normalise_room(v) for v in value]
        # Each room once, FULL_HOUSE first, then R1..R7 order.
        order = (FULL_HOUSE, *ROOM_CODES)
        return sorted(set(codes), key=order.index)

    @field_validator("channel_booking_number", "phone", "notes")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("status", mode="before")
    @classmethod
    def _lower_status(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check(self) -> BookingIn:
        if self.check_out <= self.check_in:
            raise ValueError("check_out must be after check_in")
        if (self.check_out - self.check_in).days > MAX_NIGHTS:
            raise ValueError(f"A booking can hold at most {MAX_NIGHTS} nights")
        if self.source != BookingSource.WALK_IN and not self.channel_booking_number:
            raise ValueError("channel_booking_number is required except for walk-ins")
        return self

    def to_input(self) -> BookingInput:
        """The validated booking for app.services.bookings.BookingStore.save."""
        return BookingInput(
            guest_name=self.guest_name,
            source=BookingSource(self.source),
            channel_booking_number=self.channel_booking_number,
            check_in=self.check_in,
            check_out=self.check_out,
            listed_rooms=list(self.rooms),
            amount=self.amount,
            adults=self.adults,
            children=self.children,
            phone=self.phone,
            notes=self.notes,
            status=BookingStatus(self.status),
        )


class BookingOut(BaseModel):
    """A stored booking, with computed nights, expanded rooms and rendered notes."""

    id: uuid.UUID
    source: BookingSource
    source_label: str = Field(description="Display label, such as 'Booking.com'.")
    channel_booking_number: str | None
    guest_name: str
    phone: str | None
    check_in: date
    check_out: date
    nights: int = Field(description="check_out - check_in, in days.")
    adults: int
    children: int
    listed_rooms: list[str] = Field(description="The rooms as the booking listed them.")
    full_house: bool
    rooms: list[str] = Field(
        description="The rooms the booking blocks (R1..R7); empty once cancelled."
    )
    amount: Amount = Field(description="Amount received, INR, 2 decimal places.")
    currency: Literal["INR"] = "INR"
    status: Literal["confirmed", "cancelled"]
    notes: str | None = Field(description="Notes as sent.")
    notes_rendered: str | None = Field(
        description="The channel booking number, then the notes, as the sheet keeps them."
    )
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Booking, rooms: list[str]) -> BookingOut:
        """Build from a stored booking and the rooms it holds."""
        source = BookingSource(row.source)
        return cls(
            id=row.id,
            source=source,
            source_label=SOURCE_LABELS[source],
            channel_booking_number=row.channel_booking_number,
            guest_name=row.guest_name,
            phone=row.phone,
            check_in=row.check_in,
            check_out=row.check_out,
            nights=row.nights,
            adults=row.adults,
            children=row.children,
            listed_rooms=listed_rooms_of(row),
            full_house=row.full_house,
            rooms=rooms,
            amount=row.amount,
            status=BookingStatus(row.status).value,
            notes=row.notes,
            notes_rendered=render_notes(source, row.channel_booking_number, row.notes),
            created_at=utc(row.created_at),
            updated_at=utc(row.updated_at),
        )


class ClashOut(BaseModel):
    """One room-night that another active booking already holds."""

    room: str
    night: date
    booking_id: uuid.UUID


class ClashDetail(BaseModel):
    """What clashed: the bookings, and each room-night."""

    message: str
    clashing_booking_ids: list[uuid.UUID]
    clashes: list[ClashOut]

    @classmethod
    def from_error(cls, exc: BookingClash) -> ClashDetail:
        """Build from a BookingClash."""
        return cls(
            message="Some of these room-nights are already booked.",
            clashing_booking_ids=exc.booking_ids,
            clashes=[
                ClashOut(room=c.room, night=c.night, booking_id=c.booking_id) for c in exc.clashes
            ],
        )


class ClashError(BaseModel):
    """The 409 body."""

    detail: ClashDetail


class AvailabilityNight(BaseModel):
    """One night: the booking holding each room, or null when it is free."""

    night: date
    rooms: dict[str, uuid.UUID | None] = Field(description="R1..R7 -> booking id or null.")


class AvailabilityOut(BaseModel):
    """The room x night grid (the sheet's Availability tab) from stored bookings."""

    start: date = Field(description="The first night.")
    end: date = Field(description="The day after the last night (exclusive, like check-out).")
    nights: list[AvailabilityNight]
