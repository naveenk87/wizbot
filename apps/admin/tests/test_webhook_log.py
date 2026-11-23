"""Tests for the Webhook log pages and API (WIZ-24).

Purpose:
    Covers who can see the log, filtering, search and pagination, the detail view showing the
    exact body received, and what happens when the table can't be read.

How it is used:
    Run with `pytest` from apps/admin. The webhook_events table normally belongs to the API's
    database; here it is created on the admin's in-memory SQLite database and filled with
    add_event().

Contents:
    Auth: signed-out requests are redirected or get 401; an admin not on
    WEBHOOK_LOG_ADMIN_EMAILS gets 403; outside development nobody sees it by default.
    API: newest first, pagination, each filter, partial search by wamid or number, invalid
    filters give 422, one event in full, 404 for unknown ids, 503 without the table.
    Pages: the list shows rows and links to the detail, which shows formatted and exact JSON.
    A separate WEBHOOK_LOG_DATABASE_URL is read instead of the admin's own database.
"""

import html
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from tests.conftest import make_settings
from wizbot_admin.config import Settings
from wizbot_admin.main import create_app
from wizbot_admin.webhook_log import metadata, webhook_events

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
SHOP = "15550783881"


def add_event(engine, **values):
    """Insert one webhook_events row (a signed, processed text message unless overridden)."""
    body = values.pop("body", {"object": "whatsapp_business_account", "entry": []})
    row = dict(
        id=uuid.uuid4(),
        received_at=NOW,
        method="POST",
        signature_result="valid",
        response_code=200,
        event_type="message",
        processing_result="processed",
        processing_error=None,
        business_id="default",
        phone_number_id="106540352242922",
        display_phone_number=SHOP,
        contact_number="447700900123",
        wamid="wamid.AAA",
        query_params=None,
        raw_body=json.dumps(body, separators=(",", ":")) if body is not None else None,
        body=body,
        body_bytes=0,
        body_truncated=False,
    )
    row.update(values)
    with engine.begin() as conn:
        conn.execute(webhook_events.insert().values(**row))
    return row


@pytest.fixture
def engine(app):
    """The admin app's engine, with the webhook_events table created on it."""
    metadata.create_all(app.state.engine)
    return app.state.engine


@pytest.fixture
def admin(client, signup):
    """`client`, signed in."""
    assert signup().status_code == 201
    return client


# --- Auth ---


def test_signed_out_page_redirects_and_api_is_401(client, engine):
    page = client.get("/webhook-log")
    assert page.status_code == 303
    assert page.headers["location"].startswith("/login?next=/webhook-log")
    assert client.get("/api/webhook-events").status_code == 401
    assert client.get(f"/api/webhook-events/{uuid.uuid4()}").status_code == 401
    assert client.get(f"/webhook-log/{uuid.uuid4()}").status_code == 303


def test_admin_not_on_the_allowlist_is_refused():
    app = create_app(make_settings(webhook_log_admin_emails=frozenset({"boss@example.com"})))
    metadata.create_all(app.state.engine)
    with TestClient(app, follow_redirects=False) as client:
        client.post(
            "/api/auth/signup",
            json={"business_name": "Acme", "email": "owner@example.com", "password": "correct horse battery"},
        )
        assert client.get("/api/webhook-events").status_code == 403
        assert client.get(f"/api/webhook-events/{uuid.uuid4()}").status_code == 403
        page = client.get("/webhook-log")
        assert page.status_code == 403
        assert "WEBHOOK_LOG_ADMIN_EMAILS" in page.text
        assert "/webhook-log" not in client.get("/").text


def test_admin_on_the_allowlist_is_let_in():
    app = create_app(make_settings(webhook_log_admin_emails=frozenset({"owner@example.com"})))
    metadata.create_all(app.state.engine)
    with TestClient(app, follow_redirects=False) as client:
        client.post(
            "/api/auth/signup",
            json={"business_name": "Acme", "email": "Owner@Example.com", "password": "correct horse battery"},
        )
        assert client.get("/api/webhook-events").status_code == 200


def test_outside_development_nobody_sees_the_log_by_default():
    assert Settings(app_env="production").can_view_webhook_log("owner@example.com") is False
    assert Settings(app_env="development").can_view_webhook_log("owner@example.com") is True
    allow = Settings(app_env="production", webhook_log_admin_emails=frozenset({"a@b.co"}))
    assert allow.can_view_webhook_log(" A@B.co ") is True


# --- API ---


def test_events_come_newest_first(admin, engine):
    old = add_event(engine, received_at=NOW - timedelta(hours=1), wamid="wamid.OLD")
    new = add_event(engine, received_at=NOW, wamid="wamid.NEW")

    body = admin.get("/api/webhook-events").json()
    assert [e["id"] for e in body["items"]] == [str(new["id"]), str(old["id"])]
    assert body["total"] == 2
    assert body["pages"] == 1
    item = body["items"][0]
    assert item["received_at"] == "2026-11-23T12:00:00+00:00"
    assert item["signature_result"] == "valid"
    assert item["response_code"] == 200
    assert "raw_body" not in item and "body" not in item


def test_pagination(admin, engine):
    for i in range(5):
        add_event(engine, received_at=NOW - timedelta(minutes=i), wamid=f"wamid.{i}")

    first = admin.get("/api/webhook-events", params={"page_size": 2}).json()
    third = admin.get("/api/webhook-events", params={"page_size": 2, "page": 3}).json()
    assert [e["wamid"] for e in first["items"]] == ["wamid.0", "wamid.1"]
    assert [e["wamid"] for e in third["items"]] == ["wamid.4"]
    assert first["total"] == 5
    assert first["pages"] == 3
    beyond = admin.get("/api/webhook-events", params={"page_size": 2, "page": 9}).json()
    assert beyond["items"] == []


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"type": "status"}, {"wamid.STATUS"}),
        ({"type": "verification"}, {"get"}),
        ({"signature": "missing"}, {"unsigned"}),
        ({"status_code": "401"}, {"unsigned"}),
        ({"from": "2026-11-22", "to": "2026-11-22"}, {"yesterday"}),
        ({"from": "2026-11-23"}, {"message", "wamid.STATUS", "unsigned", "get"}),
        ({"to": "2026-11-21"}, {"old"}),
        ({"q": "wamid.STATUS"}, {"wamid.STATUS"}),
        ({"q": "status"}, {"wamid.STATUS"}),
        ({"q": "+44 7700 900999"}, {"unsigned"}),
        ({"q": "1555"}, {"message", "wamid.STATUS", "unsigned", "yesterday", "old"}),
        ({"type": "message", "signature": "valid", "status_code": "200"}, {"message", "yesterday", "old"}),
    ],
)
def test_filters(admin, engine, params, expected):
    add_event(engine, wamid="message")
    add_event(engine, event_type="status", wamid="wamid.STATUS", contact_number="447700900123")
    add_event(
        engine,
        wamid="unsigned",
        signature_result="missing",
        response_code=401,
        processing_result="rejected",
        contact_number="447700900999",
    )
    add_event(
        engine,
        wamid="get",
        method="GET",
        event_type="verification",
        signature_result="not_applicable",
        display_phone_number=None,
        phone_number_id=None,
        contact_number=None,
        body=None,
    )
    add_event(engine, wamid="yesterday", received_at=NOW - timedelta(days=1))
    add_event(engine, wamid="old", received_at=NOW - timedelta(days=2))

    body = admin.get("/api/webhook-events", params=params).json()
    assert {e["wamid"] for e in body["items"]} == expected
    assert body["total"] == len(expected)


@pytest.mark.parametrize(
    "params",
    [
        {"type": "nope"},
        {"signature": "great"},
        {"status_code": "abc"},
        {"status_code": "99"},
        {"from": "yesterday"},
        {"page": "0"},
        {"page_size": "1000"},
    ],
)
def test_invalid_filters_are_422(admin, engine, params):
    response = admin.get("/api/webhook-events", params=params)
    assert response.status_code == 422
    assert response.json()["detail"]


def test_one_event_in_full_has_the_exact_body(admin, engine):
    raw = '{ "object":"whatsapp_business_account",  "entry":[] }'
    row = add_event(
        engine,
        raw_body=raw,
        body=json.loads(raw),
        body_bytes=len(raw),
        processing_error="unknown phone_number_id",
    )

    event = admin.get(f"/api/webhook-events/{row['id']}").json()
    assert event["raw_body"] == raw
    assert event["body"] == json.loads(raw)
    assert event["processing_error"] == "unknown phone_number_id"
    assert event["body_bytes"] == len(raw)


@pytest.mark.parametrize("event_id", [str(uuid.uuid4()), "not-a-uuid"])
def test_unknown_event_is_404(admin, engine, event_id):
    assert admin.get(f"/api/webhook-events/{event_id}").status_code == 404
    assert admin.get(f"/webhook-log/{event_id}").status_code == 404


def test_missing_table_is_503(admin):
    assert admin.get("/api/webhook-events").status_code == 503
    assert admin.get(f"/api/webhook-events/{uuid.uuid4()}").status_code == 503
    page = admin.get("/webhook-log")
    assert page.status_code == 503
    assert "unavailable" in page.text


# --- Pages ---


def test_dashboard_links_to_the_log(admin, engine):
    assert 'href="/webhook-log"' in admin.get("/").text


def test_list_page_shows_rows_and_links_to_details(admin, engine):
    row = add_event(engine, event_type="status", contact_number="447700900123")
    add_event(engine, method="GET", event_type="verification", signature_result="not_applicable", received_at=NOW - timedelta(minutes=1))

    page = admin.get("/webhook-log", params={"type": "status"})
    assert page.status_code == 200
    assert "Webhook log" in page.text
    assert f'href="/webhook-log/{row["id"]}?type=status"' in page.text
    assert f"{SHOP} → 447700900123" in page.text
    assert "2026-11-23 12:00:00" in page.text
    assert "1 call<" in page.text
    assert "verification" not in page.text.split("<tbody>")[1]


def test_list_page_paginates(admin, engine):
    for i in range(3):
        add_event(engine, received_at=NOW - timedelta(minutes=i))
    page = admin.get("/webhook-log", params={"page_size": 1, "page": 2})
    assert "Page 2 of 3" in page.text
    assert "page=1" in page.text and "page=3" in page.text


def test_list_page_shows_filter_errors(admin, engine):
    page = admin.get("/webhook-log", params={"type": "nope"})
    assert page.status_code == 200
    assert "type must be one of" in page.text


def test_detail_page_shows_formatted_and_exact_json(admin, engine):
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "1", "note": "<b>hi</b>"}]}
    raw = json.dumps(payload, separators=(",", ":"))
    row = add_event(engine, body=payload, raw_body=raw, body_bytes=len(raw))

    page = admin.get(f"/webhook-log/{row['id']}", params={"type": "message", "page": "2"})
    assert page.status_code == 200
    text = html.unescape(page.text)
    assert '"object": "whatsapp_business_account"' in text
    assert '\n  "entry": [' in text
    assert raw in text
    assert "&lt;b&gt;hi&lt;/b&gt;" in page.text and "<b>hi</b>" not in page.text
    assert "Exact body received" in page.text
    assert 'href="/webhook-log?type=message&amp;page=2"' in page.text


def test_detail_page_of_a_verification_call_shows_query_params(admin, engine):
    row = add_event(
        engine,
        method="GET",
        event_type="verification",
        signature_result="not_applicable",
        body=None,
        raw_body=None,
        query_params={"hub.mode": "subscribe", "hub.verify_token": "[redacted]"},
    )
    page = admin.get(f"/webhook-log/{row['id']}")
    assert "Query parameters" in page.text
    assert "[redacted]" in page.text


def test_log_is_read_from_its_own_database_when_configured(tmp_path):
    log_url = f"sqlite:///{tmp_path / 'api.db'}"
    log_engine = create_engine(log_url)
    metadata.create_all(log_engine)
    add_event(log_engine, wamid="wamid.API")

    settings = make_settings(webhook_log_database_url=log_url.replace("sqlite:", "sqlite+aiosqlite:"))
    with TestClient(create_app(settings), follow_redirects=False) as client:
        client.post(
            "/api/auth/signup",
            json={"business_name": "Acme", "email": "owner@example.com", "password": "correct horse battery"},
        )
        body = client.get("/api/webhook-events").json()
    assert [e["wamid"] for e in body["items"]] == ["wamid.API"]
    log_engine.dispose()
