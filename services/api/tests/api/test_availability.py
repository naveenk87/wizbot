"""API tests for room availability and rates (WIZ-47, WIZ-49), on Postgres.

Covers the config and cache through HTTP: the routes need the service key, a business with
no property is not_configured, POST /v1/availability/refresh POSTs to MeruSync's Book Now
endpoint (served by a mocked transport from the recorded fixture) and GET returns each
room's taken nights and nightly rates, a failed refresh keeps the last good copy, and a
contact's last check (with its prices) is readable only by its own business.

How it is used:
    Run with `make test-api`. The app's HTTP client is swapped for httpx.MockTransport and
    "today" is pinned to the fixture's first night.

Contents:
    test_*: one test per behaviour.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.main import create_app
from app.services.availability import BOOK_NOW_URL
from tests.support.auth import auth_headers
from tests.support.conversations import add_conversation

pytestmark = pytest.mark.asyncio

FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "merusync" / "get_available_rooms.json"
).read_bytes()
PROPERTIES = json.dumps(
    {
        "shop": {
            "supplier_id": "12358",
            "book_url": "https://book.example.test",
            "units": [
                {"key": "room-1", "unit": "Room 1", "room_id": 23898, "room_code": "R1"},
                {"key": "room-3", "unit": "Room 3", "room_name": "Room 3", "room_code": "R3"},
                {
                    "key": "full-house",
                    "unit": "Full House",
                    "room_id": 23904,
                    "scope": "full_house",
                    "covers": ["room-1", "room-3"],
                },
            ],
        }
    }
)
ZERO = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def feed_state():
    return {"status": 200}


@pytest.fixture
def app(settings, monkeypatch, feed_state):
    """The app with availability on and MeruSync served by a mocked transport."""

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == BOOK_NOW_URL
        body = json.loads(request.content)
        assert (body["SupplierId"], body["ArrivalDate"], body["DepartureDate"]) == (
            "12358",
            "2026-12-14",
            "2026-12-21",
        )
        return httpx.Response(feed_state["status"], content=FIXTURE)

    monkeypatch.setattr(
        "app.main.make_http_client",
        lambda s: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(
        "app.services.availability._now", lambda: datetime(2026, 12, 14, 6, tzinfo=UTC)
    )
    on = settings.model_copy(
        update={
            "availability_enabled": True,
            "availability_properties": PROPERTIES,
            "availability_fetch_attempts": 1,
            "availability_horizon_days": 7,
        }
    )
    return create_app(on)


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/v1/availability"),
        ("POST", "/v1/availability/refresh"),
        ("GET", f"/v1/contacts/{ZERO}/availability-check"),
    ],
)
async def test_availability_routes_need_the_service_key(api_client, method, path):
    response = await api_client.request(method, path, headers={"X-Business-Id": "shop"})
    assert response.status_code == 401


async def test_a_business_without_a_property_is_not_configured(auth_client):
    response = await auth_client.get("/v1/availability", headers=auth_headers(business_id="rival"))
    assert response.status_code == 200
    assert response.json()["status"] == "not_configured"
    assert response.json()["feeds"] == []


async def test_refresh_then_read_nights_and_rates(auth_client, feed_state):
    before = (await auth_client.get("/v1/availability")).json()
    assert before["status"] == "unavailable"
    assert before["feeds"][0]["status"] == "never"

    refreshed = await auth_client.post("/v1/availability/refresh")
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert (body["status"], body["source"]) == ("ok", "merusync")
    feeds = {f["key"]: f for f in body["feeds"]}
    room3 = feeds["room-3"]
    assert (room3["unit"], room3["scope"], room3["room_code"]) == ("Room 3", "unit", "R3")
    assert room3["blocked"] == [["2026-12-16", "2026-12-19"], ["2026-12-20", "2026-12-21"]]
    assert feeds["room-1"]["rates"]["2026-12-14"] == 2596
    assert feeds["room-1"]["extra_adult_price"] == 500
    assert feeds["full-house"]["scope"] == "full_house"

    feed_state["status"] = 503
    failed = (await auth_client.post("/v1/availability/refresh")).json()
    room3 = next(f for f in failed["feeds"] if f["key"] == "room-3")
    assert room3["status"] == "error"
    assert room3["last_error"] == "HTTP 503"
    assert room3["blocked_night_count"] == 4
    assert room3["rates"]["2026-12-14"] == 2860


async def test_last_check_is_per_business(app, auth_client, db_session):
    conversation, _, _ = await add_conversation(db_session, business_id="shop")
    await db_session.commit()
    url = f"/v1/contacts/{conversation.contact_id}/availability-check"
    assert (await auth_client.get(url)).status_code == 404

    async with app.state.sessionmaker() as session:
        await app.state.availability.record_check(
            session,
            business_id="shop",
            contact_id=conversation.contact_id,
            conversation_id=conversation.id,
            check={
                "status": "free",
                "check_in": "2026-12-12",
                "check_out": "2026-12-14",
                "free_units": ["Room 1"],
                "prices": {"Room 1": 5192},
                "currency": "INR",
                "nights": 2,
                "data_age_seconds": 60,
            },
        )
    got = await auth_client.get(url)
    assert got.status_code == 200, got.text
    assert got.json()["status"] == "free"
    assert got.json()["check_in"] == "2026-12-12"
    assert got.json()["result"]["free_units"] == ["Room 1"]
    assert got.json()["result"]["prices"] == {"Room 1": 5192}
    rival = await auth_client.get(url, headers=auth_headers(business_id="rival"))
    assert rival.status_code == 404
