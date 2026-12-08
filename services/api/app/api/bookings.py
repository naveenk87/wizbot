"""The booking API: POST /v1/bookings, GET /v1/bookings/{id}, cancel, and availability (WIZ-48).

Purpose:
    Gives WizBot its own booking register. A caller (a channel integration, the MeruSync email
    reader, or a person) sends one booking's details; the API validates, normalises and stores
    them, and blocks the booked rooms for each night. A repeat POST with the same source and
    channel booking number updates that booking (200) instead of adding another (201). A
    room-night already held by another active booking is a 409 naming the clashing booking.
    Every route is scoped to the caller's business; another business's booking is a 404.

How it is used:
    Mounted through app.api.router under the "bookings" OpenAPI tag. Callers authenticate as
    described in app.api.auth. Logic lives in app.services.bookings.

Contents:
    router: the APIRouter, prefix /v1/bookings.
    create_booking(...), get_booking(...), cancel_booking(...), get_availability(...).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import UNAUTHORIZED, Caller, require_caller
from app.db import get_session
from app.models.booking import ROOM_CODES
from app.schemas.bookings import (
    AvailabilityNight,
    AvailabilityOut,
    BookingIn,
    BookingOut,
    ClashDetail,
    ClashError,
)
from app.services.bookings import (
    MAX_AVAILABILITY_DAYS,
    BookingClash,
    BookingNotFound,
    BookingStore,
    stay_nights,
)

router = APIRouter(prefix="/v1/bookings", tags=["bookings"])

_BAD_BODY: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body can't be parsed (not UTF-8 JSON)."}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such booking for the caller's business."}
}
_CLASH: dict[int | str, dict[str, Any]] = {
    409: {
        "model": ClashError,
        "description": "A room-night is already held by another active booking.",
    }
}


def _store(
    caller: Annotated[Caller, Depends(require_caller)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> BookingStore:
    return BookingStore(session, caller.business_id)


Store = Annotated[BookingStore, Depends(_store)]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail="Booking not found")


def _clash(exc: BookingClash) -> JSONResponse:
    body = ClashError(detail=ClashDetail.from_error(exc))
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=body.model_dump(mode="json"))


@router.post(
    "",
    response_model=BookingOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": BookingOut, "description": "Updated the booking with this channel number."},
        **UNAUTHORIZED,
        **_BAD_BODY,
        **_CLASH,
    },
)
async def create_booking(body: BookingIn, store: Store, response: Response) -> Any:
    """Store one booking, or update the one with the same source and channel booking number.

    nights is computed from the dates. FULL_HOUSE blocks R1-R6; R7 only when listed. A
    cancelled booking holds no room-nights.
    """
    try:
        result = await store.save(body.to_input())
    except BookingClash as exc:
        return _clash(exc)
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return BookingOut.from_row(result.booking, result.rooms)


@router.get(
    "/availability",
    response_model=AvailabilityOut,
    responses={**UNAUTHORIZED, 400: {"description": "to is not after from, or too long a range."}},
)
async def get_availability(
    store: Store,
    start: Annotated[date, Query(alias="from", description="The first night.")],
    end: Annotated[
        date, Query(alias="to", description="The day after the last night (like check-out).")
    ],
) -> AvailabilityOut:
    """Which booking holds each room on each night, from stored bookings (null = free)."""
    if end <= start or (end - start).days > MAX_AVAILABILITY_DAYS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"to must be after from, at most {MAX_AVAILABILITY_DAYS} days later",
        )
    held = await store.availability(start, end)
    return AvailabilityOut(
        start=start,
        end=end,
        nights=[
            AvailabilityNight(night=night, rooms={r: held.get((r, night)) for r in ROOM_CODES})
            for night in stay_nights(start, end)
        ],
    )


@router.get("/{booking_id}", response_model=BookingOut, responses={**UNAUTHORIZED, **_NOT_FOUND})
async def get_booking(booking_id: uuid.UUID, store: Store) -> BookingOut:
    """One booking."""
    try:
        booking = await store.get(booking_id)
    except BookingNotFound as exc:
        raise _not_found() from exc
    return BookingOut.from_row(booking, await store.rooms_held(booking))


@router.post(
    "/{booking_id}/cancel", response_model=BookingOut, responses={**UNAUTHORIZED, **_NOT_FOUND}
)
async def cancel_booking(booking_id: uuid.UUID, store: Store) -> BookingOut:
    """Cancel the booking and free its room-nights. Cancelling again changes nothing."""
    try:
        booking = await store.cancel(booking_id)
    except BookingNotFound as exc:
        raise _not_found() from exc
    return BookingOut.from_row(booking, [])
