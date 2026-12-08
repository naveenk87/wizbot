"""API tests for room availability (WIZ-47), on Postgres.

Covers the config and cache through HTTP: the routes need the service key, a business with
no feeds is not_configured, POST /v1/availability/refresh fetches the feeds (served by a mocked
transport) and GET returns the cached ranges without the feed URL, a failed refresh keeps the
last good copy, and a contact's last check is readable only by its own business.

How it is used:
    Run with `make test-api`. The app's HTTP client is swapped for httpx.MockTransport.

Contents:
    test_*: one test per behaviour.
"""

from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.main import create_app
from tests.support.auth import auth_headers
from tests.support.conversations import add_conversation

pytestmark = pytest.mark.asyncio

FIXTURE = (Path(__file__).parents[1] / "fixtures" / "ical" / "merusync_property.ics").read_bytes()
SECRET_URL = "https://feeds.example.test/ical?sid=99999&otaid=1"
SOURCES = (
    '{"shop": [{"key": "property", "unit": "Test Villa", "scope": "property",'
    f' "ical_url": "{SECRET_URL}", "book_url": "https://book.example.test"}}]}}'
)
ZERO = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def feed_state():
    return {"status": 200}


@pytest.fixture
def app(settings, monkeypatch, feed_state):
    """The app with availability on and the feed served by a mocked transport."""

    def handler(request):
        assert str(request.url) == SECRET_URL
        return httpx.Response(feed_state["status"], content=FIXTURE)

    monkeypatch.setattr(
        "app.main.make_http_client",
        lambda s: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    on = settings.model_copy(
        update={
            "availability_enabled": True,
            "availability_sources": SecretStr(SOURCES),
            "availability_fetch_attempts": 1,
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


async def test_a_business_without_feeds_is_not_configured(auth_client):
    response = await auth_client.get("/v1/availability", headers=auth_headers(business_id="rival"))
    assert response.status_code == 200
    assert response.json()["status"] == "not_configured"
    assert response.json()["feeds"] == []


async def test_refresh_then_read_the_cache_without_the_url(auth_client, feed_state):
    before = (await auth_client.get("/v1/availability")).json()
    assert before["status"] == "unavailable"
    assert before["feeds"][0]["status"] == "never"

    refreshed = await auth_client.post("/v1/availability/refresh")
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["status"] == "ok"
    [feed] = body["feeds"]
    assert (feed["unit"], feed["scope"], feed["event_count"]) == ("Test Villa", "property", 4)
    assert feed["blocked"] == [["2026-12-11", "2026-12-12"], ["2026-12-20", "2026-12-23"]]
    assert "sid=99999" not in refreshed.text

    feed_state["status"] = 503
    failed = (await auth_client.post("/v1/availability/refresh")).json()
    assert failed["feeds"][0]["status"] == "error"
    assert failed["feeds"][0]["last_error"] == "HTTP 503"
    assert failed["feeds"][0]["blocked_night_count"] == 4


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
                "free_units": ["Test Villa"],
                "nights": 2,
                "data_age_seconds": 60,
            },
        )
    got = await auth_client.get(url)
    assert got.status_code == 200, got.text
    assert got.json()["status"] == "free"
    assert got.json()["check_in"] == "2026-12-12"
    assert got.json()["result"]["free_units"] == ["Test Villa"]
    rival = await auth_client.get(url, headers=auth_headers(business_id="rival"))
    assert rival.status_code == 404
