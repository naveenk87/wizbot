"""API tests for the booking register (WIZ-48), on Postgres.

Covers the ticket's acceptance: FULL_HOUSE for 7-9 Dec stores 2 nights and 12 room-nights
(R1-R6, R7 free); [FULL_HOUSE, R7] blocks seven rooms and [R6, R7] two; a repeat POST with the
same source and channel booking number updates instead of duplicating; an overlapping
room-night is a 409 naming the clashing booking; cancelling frees the room-nights. Also 401
without the key, 422 on bad input, another business's booking is a 404 and doesn't clash, and
the database's unique constraint refuses a clash the service check missed.

How it is used:
    Run with `make test-api`.

Contents:
    test_*: one test per behaviour.
"""

import uuid
from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models import Booking, BookingRoomNight
from tests.support.auth import auth_headers

pytestmark = pytest.mark.asyncio

ZERO = "00000000-0000-0000-0000-000000000000"
BODY = {
    "guest_name": "Asha Rao",
    "source": "Booking.com",
    "channel_booking_number": "5012345678",
    "check_in": "2026-12-07",
    "check_out": "2026-12-09",
    "rooms": ["FULL_HOUSE"],
    "amount": 12852,
    "adults": 6,
    "children": 1,
}


async def _count(db_session, model) -> int:
    return (await db_session.execute(select(func.count()).select_from(model))).scalar_one()


async def _rooms_held(db_session, booking_id: str) -> list[str]:
    stmt = select(BookingRoomNight.room_code).where(
        BookingRoomNight.booking_id == uuid.UUID(booking_id)
    )
    return sorted(set((await db_session.execute(stmt)).scalars()))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/bookings"),
        ("GET", f"/v1/bookings/{ZERO}"),
        ("POST", f"/v1/bookings/{ZERO}/cancel"),
        ("GET", "/v1/bookings/availability?from=2026-12-07&to=2026-12-09"),
    ],
)
async def test_booking_routes_need_the_service_key(api_client, method, path):
    response = await api_client.request(method, path, json=BODY, headers={"X-Business-Id": "shop"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_acceptance_full_house_blocks_r1_to_r6_for_two_nights(auth_client, db_session):
    response = await auth_client.post("/v1/bookings", json=BODY)
    assert response.status_code == 201, response.text
    booking = response.json()
    assert booking["nights"] == 2
    assert booking["rooms"] == ["R1", "R2", "R3", "R4", "R5", "R6"]
    assert booking["listed_rooms"] == ["FULL_HOUSE"]
    assert booking["full_house"] is True
    assert (booking["amount"], booking["currency"]) == ("12852.00", "INR")
    assert (booking["source"], booking["source_label"]) == ("booking_com", "Booking.com")
    assert booking["notes_rendered"] == "Booking.com booking number: 5012345678"
    assert await _count(db_session, BookingRoomNight) == 12

    grid = await auth_client.get(
        "/v1/bookings/availability", params={"from": "2026-12-07", "to": "2026-12-09"}
    )
    for night in grid.json()["nights"]:
        assert night["rooms"]["R7"] is None
        assert night["rooms"]["R1"] == booking["id"]

    fetched = await auth_client.get(f"/v1/bookings/{booking['id']}")
    assert fetched.json() == booking


@pytest.mark.parametrize(
    ("rooms", "blocked"),
    [
        (["FULL_HOUSE", "R7"], ["R1", "R2", "R3", "R4", "R5", "R6", "R7"]),
        (["R6", "R7"], ["R6", "R7"]),
    ],
)
async def test_acceptance_r7_only_when_listed(auth_client, db_session, rooms, blocked):
    response = await auth_client.post("/v1/bookings", json={**BODY, "rooms": rooms})
    assert response.status_code == 201
    assert response.json()["rooms"] == blocked
    assert await _rooms_held(db_session, response.json()["id"]) == blocked
    assert await _count(db_session, BookingRoomNight) == 2 * len(blocked)


async def test_acceptance_repeat_post_updates_instead_of_duplicating(auth_client, db_session):
    first = (await auth_client.post("/v1/bookings", json=BODY)).json()
    changed = {**BODY, "source": "BookingCom", "rooms": ["R1", "R2"], "check_out": "2026-12-10"}
    second = await auth_client.post("/v1/bookings", json=changed)
    assert second.status_code == 200
    assert second.json()["id"] == first["id"]
    assert (second.json()["nights"], second.json()["rooms"]) == (3, ["R1", "R2"])
    assert await _count(db_session, Booking) == 1
    assert await _count(db_session, BookingRoomNight) == 6


async def test_same_number_from_another_source_is_another_booking(auth_client, db_session):
    await auth_client.post("/v1/bookings", json={**BODY, "rooms": ["R1"]})
    other = await auth_client.post(
        "/v1/bookings", json={**BODY, "source": "Airbnb", "rooms": ["R2"]}
    )
    assert other.status_code == 201
    assert await _count(db_session, Booking) == 2


async def test_acceptance_overlap_is_a_409_naming_the_booking(auth_client, db_session):
    first = (await auth_client.post("/v1/bookings", json=BODY)).json()
    clash = await auth_client.post(
        "/v1/bookings",
        json={
            **BODY,
            "channel_booking_number": "777",
            "rooms": ["R6", "R7"],
            "check_in": "2026-12-08",
            "check_out": "2026-12-11",
        },
    )
    assert clash.status_code == 409
    detail = clash.json()["detail"]
    assert detail["clashing_booking_ids"] == [first["id"]]
    assert detail["clashes"] == [{"room": "R6", "night": "2026-12-08", "booking_id": first["id"]}]
    # Nothing of the refused booking was stored.
    assert await _count(db_session, Booking) == 1
    assert await _count(db_session, BookingRoomNight) == 12


async def test_check_out_day_is_free_for_the_next_guest(auth_client):
    await auth_client.post("/v1/bookings", json=BODY)
    next_guest = await auth_client.post(
        "/v1/bookings",
        json={
            **BODY,
            "channel_booking_number": "778",
            "check_in": "2026-12-09",
            "check_out": "2026-12-10",
        },
    )
    assert next_guest.status_code == 201


async def test_acceptance_cancel_frees_the_room_nights(auth_client, db_session):
    first = (await auth_client.post("/v1/bookings", json=BODY)).json()
    cancelled = await auth_client.post(f"/v1/bookings/{first['id']}/cancel")
    assert cancelled.status_code == 200
    assert (cancelled.json()["status"], cancelled.json()["rooms"]) == ("cancelled", [])
    assert await _count(db_session, BookingRoomNight) == 0
    again = await auth_client.post(f"/v1/bookings/{first['id']}/cancel")
    assert again.status_code == 200

    taken = await auth_client.post("/v1/bookings", json={**BODY, "channel_booking_number": "779"})
    assert taken.status_code == 201


async def test_posting_status_cancelled_also_frees_the_room_nights(auth_client, db_session):
    first = (await auth_client.post("/v1/bookings", json=BODY)).json()
    cancelled = await auth_client.post("/v1/bookings", json={**BODY, "status": "Cancelled"})
    assert (cancelled.status_code, cancelled.json()["id"]) == (200, first["id"])
    assert cancelled.json()["status"] == "cancelled"
    assert await _count(db_session, BookingRoomNight) == 0
    # Re-confirming takes the rooms back.
    confirmed = await auth_client.post("/v1/bookings", json=BODY)
    assert confirmed.json()["rooms"] == ["R1", "R2", "R3", "R4", "R5", "R6"]
    assert await _count(db_session, BookingRoomNight) == 12


async def test_walk_ins_without_a_number_are_separate_bookings(auth_client, db_session):
    walk_in = {**BODY, "source": "Walk In", "channel_booking_number": None, "rooms": ["R1"]}
    assert (await auth_client.post("/v1/bookings", json=walk_in)).status_code == 201
    later = {**walk_in, "check_in": "2026-12-20", "check_out": "2026-12-21"}
    assert (await auth_client.post("/v1/bookings", json=later)).status_code == 201
    assert await _count(db_session, Booking) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"check_out": "2026-12-07"},
        {"rooms": ["R8"]},
        {"source": "Trip.com"},
        {"channel_booking_number": None},
        {"adults": 0},
        {"amount": "1.234"},
        {"nights": 2},
    ],
)
async def test_bad_bookings_are_422(auth_client, change):
    response = await auth_client.post("/v1/bookings", json={**BODY, **change})
    assert response.status_code == 422


async def test_another_business_cannot_see_or_clash(auth_client, api_client, db_session):
    first = (await auth_client.post("/v1/bookings", json=BODY)).json()
    other = auth_headers(business_id="other")
    assert (await api_client.get(f"/v1/bookings/{first['id']}", headers=other)).status_code == 404
    cancel = await api_client.post(f"/v1/bookings/{first['id']}/cancel", headers=other)
    assert cancel.status_code == 404
    theirs = await api_client.post("/v1/bookings", json=BODY, headers=other)
    assert theirs.status_code == 201
    assert theirs.json()["id"] != first["id"]


async def test_availability_range_is_checked(auth_client):
    backwards = await auth_client.get(
        "/v1/bookings/availability", params={"from": "2026-12-09", "to": "2026-12-09"}
    )
    assert backwards.status_code == 400
    too_long = await auth_client.get(
        "/v1/bookings/availability", params={"from": "2026-01-01", "to": "2027-06-01"}
    )
    assert too_long.status_code == 400


async def test_database_refuses_a_clash_the_check_missed(auth_client, db_session):
    first = (await auth_client.post("/v1/bookings", json=BODY)).json()
    second = Booking(
        id=uuid.uuid4(),
        business_id="shop",
        source="airbnb",
        channel_booking_number="X",
        guest_name="B",
        check_in=date(2026, 12, 7),
        check_out=date(2026, 12, 8),
        nights=1,
        adults=1,
        children=0,
        listed_rooms="R1",
        full_house=False,
        amount=1,
        status="confirmed",
    )
    db_session.add(second)
    await db_session.flush()
    db_session.add(
        BookingRoomNight(
            booking_id=second.id, room_code="R1", night=date(2026, 12, 7), business_id="shop"
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    assert first["id"]
