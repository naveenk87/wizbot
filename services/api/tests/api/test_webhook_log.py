"""API tests for the webhook call log (WIZ-24) against Postgres.

Purpose:
    Over real HTTP calls, with messages stored by MessageStore: a signed text message, an
    unsigned delivered status and a GET verification each leave one webhook_events row with
    the right signature result and response code, and the JSONB body matches what was sent.

How it is used:
    Run with `make test-api`; the unit tests in tests/test_webhook_log.py cover every case on
    SQLite.

Contents:
    Signed message, unsigned status, verification call, and purge of expired rows.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from app.models import Message, ProcessingResult, SignatureResult, WebhookEvent, WebhookEventType
from app.services.webhook_log import WebhookCall, WebhookLog
from tests.conftest import make_settings
from tests.support.whatsapp import TEST_APP_SECRET, encode, load_payload, signed_webhook

URL = "/webhooks/whatsapp"
NUMBER = "1000000000000010"
VERIFY_TOKEN = "api-test-verify-token"


@pytest.fixture
def settings(test_database_url):
    """The log on, with NUMBER configured as business "shop"."""
    return make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_webhook_verify_token=VERIFY_TOKEN,
        whatsapp_phone_number_id=NUMBER,
        whatsapp_business_id="shop",
        webhook_log_enabled=True,
    )


async def only_row(db_session) -> WebhookEvent:
    """The single webhook_events row."""
    rows = list(await db_session.scalars(select(WebhookEvent)))
    assert len(rows) == 1
    return rows[0]


async def test_signed_text_message_is_logged_and_stored(api_client, db_session):
    payload = load_payload("text_message", phone_number_id=NUMBER, text="Hello")
    kwargs = signed_webhook(payload)
    response = await api_client.post(URL, **kwargs)

    assert response.status_code == 200
    row = await only_row(db_session)
    assert row.signature_result is SignatureResult.VALID
    assert row.response_code == 200
    assert row.event_type is WebhookEventType.MESSAGE
    assert row.processing_result is ProcessingResult.PROCESSED
    assert row.business_id == "shop"
    assert row.body == payload
    assert row.raw_body == kwargs["content"].decode()
    assert await db_session.scalar(select(func.count()).select_from(Message)) == 1
    # Stored as JSONB, so it can be queried.
    kind = await db_session.scalar(text("SELECT jsonb_typeof(body) FROM webhook_events"))
    assert kind == "object"


async def test_unsigned_status_is_logged_as_rejected(api_client, db_session):
    body = encode(load_payload("status_update", phone_number_id=NUMBER))
    response = await api_client.post(
        URL, content=body, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 401
    row = await only_row(db_session)
    assert row.signature_result is SignatureResult.MISSING
    assert row.response_code == 401
    assert row.event_type is WebhookEventType.STATUS
    assert row.processing_result is ProcessingResult.REJECTED
    assert row.raw_body == body.decode()


async def test_verification_call_is_logged(api_client, db_session):
    params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "7"}
    response = await api_client.get(URL, params=params)

    assert response.text == "7"
    row = await only_row(db_session)
    assert row.event_type is WebhookEventType.VERIFICATION
    assert row.query_params["hub.verify_token"] == "[redacted]"


async def test_purge_deletes_expired_rows(app, api_client, db_session):
    log: WebhookLog = app.state.webhook_log
    now = datetime.now(UTC)
    # Both rows are inside the 30 days, so the app's own purge loop (which may run at any
    # moment during the test) never deletes one first; purging "15 days later" drops the
    # 20-day-old row only.
    for days in (20, 1):
        await log.insert(
            WebhookCall(
                method="GET",
                response_code=200,
                signature=SignatureResult.NOT_APPLICABLE,
                result=ProcessingResult.PROCESSED,
                received_at=now - timedelta(days=days),
            )
        )
    assert await log.purge(now + timedelta(days=15)) == 1
    await only_row(db_session)
