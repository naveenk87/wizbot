"""Unit tests for the booking register (WIZ-48) on SQLite: the pure rules, the request model,
and the booking routes end to end on a migrated SQLite file.

The Postgres API tests in tests/api/test_bookings.py cover auth, tenant isolation, the
database's clash constraint and the ticket's acceptance cases on the real database.

How it is used:
    Run with `make test` (part of the default pytest run).

Contents:
    test_*: one test per behaviour.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from app.main import create_app
from app.models import BookingSource
from app.schemas.bookings import BookingIn
from app.services.bookings import (
    count_nights,
    expand_rooms,
    normalise_room,
    normalise_source,
    render_notes,
    stay_nights,
)
from tests.conftest import make_settings
from tests.support.auth import auth_headers

BODY = {
    "guest_name": "Asha Rao",
    "source": "Booking.com",
    "channel_booking_number": "5012345678",
    "check_in": "2026-12-07",
    "check_out": "2026-12-09",
    "rooms": ["FULL_HOUSE"],
    "amount": 12852,
    "adults": 6,
}

# ----- The pure rules -----


def test_nights_is_check_out_minus_check_in():
    assert count_nights(date(2026, 12, 7), date(2026, 12, 9)) == 2
    assert stay_nights(date(2026, 12, 31), date(2027, 1, 2)) == [
        date(2026, 12, 31),
        date(2027, 1, 1),
    ]


@pytest.mark.parametrize(
    ("listed", "blocked"),
    [
        (["FULL_HOUSE"], ["R1", "R2", "R3", "R4", "R5", "R6"]),
        (["FULL_HOUSE", "R7"], ["R1", "R2", "R3", "R4", "R5", "R6", "R7"]),
        (["R6", "R7"], ["R6", "R7"]),
        (["R7"], ["R7"]),
        (["R3", "FULL_HOUSE"], ["R1", "R2", "R3", "R4", "R5", "R6"]),
    ],
)
def test_full_house_is_r1_to_r6_and_r7_only_when_listed(listed, blocked):
    assert expand_rooms(listed) == blocked


@pytest.mark.parametrize(
    ("spelling", "source"),
    [
        ("BookingCom", BookingSource.BOOKING_COM),
        ("Booking.com", BookingSource.BOOKING_COM),
        ("booking_com", BookingSource.BOOKING_COM),
        ("AirBnb", BookingSource.AIRBNB),
        ("AirBnB", BookingSource.AIRBNB),
        ("Go Ibibo", BookingSource.GOIBIBO),
        ("Goibibo", BookingSource.GOIBIBO),
        ("MMT", BookingSource.MMT),
        ("MakeMyTrip", BookingSource.MMT),
        ("Walk-in", BookingSource.WALK_IN),
        ("Walk In", BookingSource.WALK_IN),
        ("walk_in", BookingSource.WALK_IN),
        ("Agoda", BookingSource.AGODA),
        ("expedia", BookingSource.EXPEDIA),
    ],
)
def test_source_aliases_normalise(spelling, source):
    assert normalise_source(spelling) is source


def test_unknown_source_is_refused():
    with pytest.raises(ValueError, match="Unknown booking source"):
        normalise_source("Trip.com")


@pytest.mark.parametrize(
    ("spelling", "code"),
    [
        ("R1", "R1"),
        ("r7", "R7"),
        ("Room 3", "R3"),
        ("Full House", "FULL_HOUSE"),
        ("full_house", "FULL_HOUSE"),
    ],
)
def test_room_spellings_normalise(spelling, code):
    assert normalise_room(spelling) == code


@pytest.mark.parametrize("spelling", ["R0", "R8", "Room", "suite", ""])
def test_unknown_room_is_refused(spelling):
    with pytest.raises(ValueError, match="Unknown room"):
        normalise_room(spelling)


def test_notes_lead_with_the_channel_booking_number():
    assert render_notes(BookingSource.BOOKING_COM, "123", "Late arrival") == (
        "Booking.com booking number: 123\nLate arrival"
    )
    assert render_notes(BookingSource.WALK_IN, None, None) is None


# ----- The request model -----


def test_body_normalises_source_rooms_and_status():
    body = BookingIn.model_validate(
        {**BODY, "source": "BookingCom", "rooms": ["r7", "Full House", "R7"], "status": "Confirmed"}
    )
    assert body.source == "booking_com"
    assert body.rooms == ["FULL_HOUSE", "R7"]
    assert body.status == "confirmed"
    assert body.amount == Decimal("12852")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"check_out": "2026-12-07"}, "check_out must be after check_in"),
        ({"check_out": "2027-12-07"}, "at most 180 nights"),
        ({"channel_booking_number": None}, "required except for walk-ins"),
        ({"channel_booking_number": "  "}, "required except for walk-ins"),
        ({"adults": 0}, "greater than or equal to 1"),
        ({"children": -1}, "greater than or equal to 0"),
        ({"amount": "10.005"}, "decimal places"),
        ({"rooms": []}, "at least 1"),
        ({"rooms": ["R9"]}, "Unknown room"),
        ({"source": "Trip.com"}, "Unknown booking source"),
        ({"nights": 3}, "Extra inputs"),
    ],
)
def test_body_rejects_bad_input(change, message):
    with pytest.raises(ValidationError, match=message):
        BookingIn.model_validate({**BODY, **change})


def test_walk_in_needs_no_channel_number():
    body = BookingIn.model_validate(
        {**BODY, "source": "Walk In", "channel_booking_number": None, "rooms": ["R2"]}
    )
    assert body.channel_booking_number is None


# ----- The routes on SQLite -----


async def test_booking_routes_work_on_sqlite(database_url, sessionmaker):
    app = create_app(make_settings(database_url=database_url))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=auth_headers()
        ) as client:
            created = await client.post("/v1/bookings", json=BODY)
            assert created.status_code == 201, created.text
            booking = created.json()
            assert booking["nights"] == 2
            assert booking["rooms"] == ["R1", "R2", "R3", "R4", "R5", "R6"]
            assert booking["amount"] == "12852.00"
            assert booking["source"] == "booking_com"
            assert booking["notes_rendered"] == "Booking.com booking number: 5012345678"

            again = await client.post("/v1/bookings", json={**BODY, "adults": 5})
            assert (again.status_code, again.json()["id"]) == (200, booking["id"])
            assert again.json()["adults"] == 5

            clash = await client.post(
                "/v1/bookings",
                json={**BODY, "channel_booking_number": "999", "rooms": ["R3"]},
            )
            assert clash.status_code == 409
            assert clash.json()["detail"]["clashing_booking_ids"] == [booking["id"]]

            r7 = await client.post(
                "/v1/bookings", json={**BODY, "channel_booking_number": "998", "rooms": ["R7"]}
            )
            assert r7.status_code == 201

            grid = await client.get(
                "/v1/bookings/availability", params={"from": "2026-12-07", "to": "2026-12-10"}
            )
            nights = grid.json()["nights"]
            assert [n["night"] for n in nights] == ["2026-12-07", "2026-12-08", "2026-12-09"]
            assert nights[0]["rooms"]["R1"] == booking["id"]
            assert nights[0]["rooms"]["R7"] == r7.json()["id"]
            assert set(nights[2]["rooms"].values()) == {None}

            cancelled = await client.post(f"/v1/bookings/{booking['id']}/cancel")
            assert (cancelled.json()["status"], cancelled.json()["rooms"]) == ("cancelled", [])
            freed = await client.post(
                "/v1/bookings",
                json={**BODY, "channel_booking_number": "999", "rooms": ["R3"]},
            )
            assert freed.status_code == 201

            fetched = await client.get(f"/v1/bookings/{booking['id']}")
            assert fetched.json()["status"] == "cancelled"
