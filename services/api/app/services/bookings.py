"""Storing bookings and the room-nights they hold, and reading availability (WIZ-48).

Purpose:
    The rules from the WIZ-48 ticket, in one place:

    * nights = check_out - check_in, in days; never sent by the caller.
    * Rooms: block exactly the rooms listed. FULL_HOUSE blocks R1..R6 only; R7 only when the
      booking lists it ([FULL_HOUSE, R7] blocks all seven, [R6, R7] is fine).
    * Source spellings from the sheet (BookingCom, AirBnB, Go Ibibo, MakeMyTrip, Walk In...)
      normalise to one BookingSource.
    * Idempotency: a booking with the same (source, channel_booking_number) for the business
      is updated, with its room-nights, instead of stored twice.
    * Clash: a room-night held by another active booking is refused (BookingClash, a 409 that
      names the clashing bookings). The database's unique constraint backs the check up.
    * Cancelled bookings hold no room-nights, so cancelling frees them.

    Every query filters on the caller's business_id: another business's booking looks the
    same as one that doesn't exist. Guest names and phones are personal data; nothing here
    logs them.

How it is used:
    app.api.bookings builds a BookingStore on the request's session. Availability readers
    (the WIZ-47 lookup for replies) can call booked_nights() with any session. Tested in
    tests/test_bookings.py (SQLite) and tests/api/test_bookings.py (Postgres).

Contents:
    MAX_NIGHTS, MAX_AVAILABILITY_DAYS: limits on one booking and one availability query.
    normalise_source(value), normalise_room(value), expand_rooms(listed), count_nights(...),
        stay_nights(...), render_notes(...): the pure rules above.
    BookingInput: a validated booking to store.
    Clash, BookingClash, BookingNotFound: the errors the routes turn into 409 and 404.
    SaveResult: the stored booking, its rooms, and whether it was created.
    BookingStore: save, get, cancel, availability.
    booked_nights(session, business_id, start, end): {(room, night): booking_id}.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.booking import (
    FULL_HOUSE,
    FULL_HOUSE_ROOMS,
    ROOM_CODES,
    SOURCE_LABELS,
    Booking,
    BookingRoomNight,
    BookingSource,
    BookingStatus,
)

# One booking holds at most this many nights, so one request writes at most 7 x 180 rows.
MAX_NIGHTS = 180
# One availability query covers at most this many nights.
MAX_AVAILABILITY_DAYS = 366

_NOT_ALNUM = re.compile(r"[^a-z0-9]")

# Spellings seen in the SBG - Accounts sheet and the MeruSync emails, lower-cased with
# everything but letters and digits removed. The enum keys and labels are added below.
_SOURCE_ALIASES: dict[str, BookingSource] = {
    "bookingcom": BookingSource.BOOKING_COM,
    "booking": BookingSource.BOOKING_COM,
    "airbnb": BookingSource.AIRBNB,
    "goibibo": BookingSource.GOIBIBO,
    "mmt": BookingSource.MMT,
    "makemytrip": BookingSource.MMT,
    "walkin": BookingSource.WALK_IN,
    "direct": BookingSource.WALK_IN,
    "agoda": BookingSource.AGODA,
    "expedia": BookingSource.EXPEDIA,
}
for _source in BookingSource:
    _SOURCE_ALIASES[_NOT_ALNUM.sub("", _source.value)] = _source
    _SOURCE_ALIASES[_NOT_ALNUM.sub("", SOURCE_LABELS[_source].lower())] = _source

_FULL_HOUSE_KEY = "fullhouse"


def normalise_source(value: str) -> BookingSource:
    """The BookingSource for a source spelling, or ValueError naming the accepted ones."""
    source = _SOURCE_ALIASES.get(_NOT_ALNUM.sub("", value.lower()))
    if source is None:
        accepted = ", ".join(SOURCE_LABELS[s] for s in BookingSource)
        raise ValueError(f"Unknown booking source; use one of: {accepted}")
    return source


def normalise_room(value: str) -> str:
    """R1..R7 or FULL_HOUSE for a room spelling ('r3', 'Room 3', 'Full House'), or ValueError."""
    key = _NOT_ALNUM.sub("", value.lower())
    if key == _FULL_HOUSE_KEY:
        return FULL_HOUSE
    match = re.fullmatch(r"(?:r|room)([0-9]+)", key)
    if match:
        code = f"R{int(match.group(1))}"
        if code in ROOM_CODES:
            return code
    raise ValueError(f"Unknown room; use {', '.join(ROOM_CODES)} or {FULL_HOUSE}")


def _room_order(code: str) -> tuple[int, str]:
    return (ROOM_CODES.index(code) if code in ROOM_CODES else -1, code)


def expand_rooms(listed: Iterable[str]) -> list[str]:
    """The rooms a booking blocks, in R1..R7 order. FULL_HOUSE means R1..R6, never R7."""
    rooms: set[str] = set()
    for code in listed:
        if code == FULL_HOUSE:
            rooms.update(FULL_HOUSE_ROOMS)
        else:
            rooms.add(code)
    return sorted(rooms, key=_room_order)


def count_nights(check_in: date, check_out: date) -> int:
    """check_out - check_in in days (the sheet's =H-G)."""
    return (check_out - check_in).days


def stay_nights(check_in: date, check_out: date) -> list[date]:
    """The nights a stay holds: the check-in date up to the day before check-out."""
    return [check_in + timedelta(days=i) for i in range(count_nights(check_in, check_out))]


def render_notes(
    source: BookingSource, channel_booking_number: str | None, notes: str | None
) -> str | None:
    """The notes as the sheet keeps them: the channel's booking number first, then the notes."""
    lines = []
    if channel_booking_number:
        lines.append(f"{SOURCE_LABELS[source]} booking number: {channel_booking_number}")
    if notes:
        lines.append(notes)
    return "\n".join(lines) or None


@dataclass(frozen=True)
class BookingInput:
    """A booking to store, already validated (app.schemas.bookings.BookingIn builds it)."""

    guest_name: str
    source: BookingSource
    check_in: date
    check_out: date
    listed_rooms: list[str]
    amount: Decimal
    adults: int
    children: int = 0
    channel_booking_number: str | None = None
    phone: str | None = None
    notes: str | None = None
    status: BookingStatus = BookingStatus.CONFIRMED

    @property
    def rooms(self) -> list[str]:
        """The rooms this booking blocks."""
        return expand_rooms(self.listed_rooms)


@dataclass(frozen=True)
class Clash:
    """A room-night another active booking already holds."""

    room: str
    night: date
    booking_id: uuid.UUID


class BookingClash(Exception):  # noqa: N818 - reads as "a booking clash", like ContactNotFound
    """Some of the booking's room-nights are held by other active bookings."""

    def __init__(self, clashes: list[Clash]) -> None:
        super().__init__(f"{len(clashes)} room-night(s) already booked")
        self.clashes = clashes

    @property
    def booking_ids(self) -> list[uuid.UUID]:
        """The clashing bookings, each once, in the order first seen."""
        return list(dict.fromkeys(c.booking_id for c in self.clashes))


class BookingNotFound(LookupError):
    """The business has no booking with this id."""


@dataclass(frozen=True)
class SaveResult:
    """A stored booking and whether this call created it (False: it updated one)."""

    booking: Booking
    created: bool
    rooms: list[str] = field(default_factory=list)


def listed_rooms_of(booking: Booking) -> list[str]:
    """The rooms a stored booking listed."""
    return [code for code in booking.listed_rooms.split(",") if code]


async def booked_nights(
    session: AsyncSession, business_id: str, start: date, end: date
) -> dict[tuple[str, date], uuid.UUID]:
    """Which active booking holds each (room, night) from start up to the night before end.

    A room-night not in the result is free as far as stored bookings know. This is the
    booking-register availability source; the WIZ-47 iCal feed is the other.
    """
    stmt = select(BookingRoomNight).where(
        BookingRoomNight.business_id == business_id,
        BookingRoomNight.night >= start,
        BookingRoomNight.night < end,
    )
    rows = (await session.execute(stmt)).scalars()
    return {(row.room_code, row.night): row.booking_id for row in rows}


class BookingStore:
    """Stores and reads one business's bookings."""

    def __init__(self, session: AsyncSession, business_id: str) -> None:
        self.session = session
        self.business_id = business_id

    async def get(self, booking_id: uuid.UUID) -> Booking:
        """The booking, or BookingNotFound."""
        stmt = select(Booking).where(
            Booking.business_id == self.business_id, Booking.id == booking_id
        )
        booking = (await self.session.execute(stmt)).scalars().first()
        if booking is None:
            raise BookingNotFound(str(booking_id))
        return booking

    async def rooms_held(self, booking: Booking) -> list[str]:
        """The rooms a booking blocks (none once cancelled)."""
        if booking.status == BookingStatus.CANCELLED:
            return []
        return expand_rooms(listed_rooms_of(booking))

    async def _existing(self, data: BookingInput) -> Booking | None:
        if not data.channel_booking_number:
            return None
        stmt = select(Booking).where(
            Booking.business_id == self.business_id,
            Booking.source == data.source,
            Booking.channel_booking_number == data.channel_booking_number,
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def _clashes(
        self, rooms: list[str], nights: list[date], exclude: uuid.UUID | None
    ) -> list[Clash]:
        if not rooms or not nights:
            return []
        stmt = (
            select(BookingRoomNight)
            .where(
                BookingRoomNight.business_id == self.business_id,
                BookingRoomNight.room_code.in_(rooms),
                BookingRoomNight.night >= nights[0],
                BookingRoomNight.night <= nights[-1],
            )
            .order_by(BookingRoomNight.night, BookingRoomNight.room_code)
        )
        if exclude is not None:
            stmt = stmt.where(BookingRoomNight.booking_id != exclude)
        rows = (await self.session.execute(stmt)).scalars()
        clashes = [Clash(r.room_code, r.night, r.booking_id) for r in rows]
        return sorted(clashes, key=lambda c: (c.night, _room_order(c.room)))

    async def _hold(self, booking: Booking, rooms: list[str]) -> None:
        await self.session.execute(
            delete(BookingRoomNight).where(BookingRoomNight.booking_id == booking.id)
        )
        if booking.status == BookingStatus.CANCELLED:
            return
        self.session.add_all(
            BookingRoomNight(
                booking_id=booking.id, room_code=room, night=night, business_id=self.business_id
            )
            for night in stay_nights(booking.check_in, booking.check_out)
            for room in rooms
        )

    async def save(self, data: BookingInput) -> SaveResult:
        """Create the booking, or update the one with the same source and channel number.

        Commits. Raises BookingClash (nothing written) when a room-night it would hold is held
        by another active booking.
        """
        try:
            return await self._save(data)
        except IntegrityError:
            # Another request stored a clashing booking, or the same booking, between our
            # check and our commit. Look again: report the clash, or update what it stored.
            await self.session.rollback()
            return await self._save(data)

    async def _save(self, data: BookingInput) -> SaveResult:
        booking = await self._existing(data)
        created = booking is None
        rooms = data.rooms
        if data.status == BookingStatus.CONFIRMED:
            clashes = await self._clashes(
                rooms,
                stay_nights(data.check_in, data.check_out),
                booking.id if booking is not None else None,
            )
            if clashes:
                await self.session.rollback()
                raise BookingClash(clashes)
        if booking is None:
            booking = Booking(id=uuid.uuid4(), business_id=self.business_id)
            self.session.add(booking)
        booking.source = data.source
        booking.channel_booking_number = data.channel_booking_number
        booking.guest_name = data.guest_name
        booking.phone = data.phone
        booking.check_in = data.check_in
        booking.check_out = data.check_out
        booking.nights = count_nights(data.check_in, data.check_out)
        booking.adults = data.adults
        booking.children = data.children
        booking.listed_rooms = ",".join(data.listed_rooms)
        booking.full_house = FULL_HOUSE in data.listed_rooms
        booking.amount = data.amount
        booking.status = data.status
        booking.notes = data.notes
        await self.session.flush()
        await self._hold(booking, rooms)
        await self.session.commit()
        await self.session.refresh(booking)
        return SaveResult(booking, created, await self.rooms_held(booking))

    async def cancel(self, booking_id: uuid.UUID) -> Booking:
        """Mark the booking cancelled and free its room-nights. Commits; idempotent."""
        booking = await self.get(booking_id)
        if booking.status != BookingStatus.CANCELLED:
            booking.status = BookingStatus.CANCELLED
            await self._hold(booking, [])
            await self.session.commit()
            await self.session.refresh(booking)
        return booking

    async def availability(self, start: date, end: date) -> dict[tuple[str, date], uuid.UUID]:
        """booked_nights() for this business."""
        return await booked_nights(self.session, self.business_id, start, end)
