"""Applying WhatsApp statuses to the messages we sent (WIZ-10), on SQLite with real migrations.

Purpose:
    Unit tests for MessageStore.apply_status. Postgres runs the same rules over HTTP in
    tests/api/test_status_and_media.py.

How it is used:
    Run with `make test`. The `outbound` fixture stores a sent message; apply() routes a status
    payload as the webhook does and applies each status.

Contents:
    Statuses in order move the message forward; out-of-order ones are recorded but never move
    it back. A failed status keeps its error code and title, applies after delivered but not
    after read. Repeats, unknown message IDs, other businesses' and inbound messages, and
    unknown status values are ignored. The app applies statuses by default.
"""

import logging
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import Message, MessageDirection, MessageStatus, MessageStatusEvent
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.message_store import MessageStore
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.conftest import make_settings
from tests.support.messages import add_message
from tests.support.sqlite import as_utc, rows
from tests.support.whatsapp import change_value, load_payload, signed_webhook

SHOP_NUMBER = "1000000000000010"
CAFE_NUMBER = "1000000000000020"
RESOLVER = SettingsBusinessResolver(
    numbers={SHOP_NUMBER: Business(id="shop"), CAFE_NUMBER: Business(id="cafe")}
)
WAMID = "wamid.OUTBOUND1"
T0 = 1795191000


@pytest.fixture
def store(sessionmaker):
    return MessageStore(sessionmaker)


@pytest.fixture
async def outbound(sessionmaker):
    async with sessionmaker() as session, session.begin():
        return await add_message(session, wa_message_id=WAMID)


def status_payload(status, *, at=T0, wamid=WAMID, number=SHOP_NUMBER, errors=None):
    payload = load_payload("status_update", phone_number_id=number, message_id=wamid)
    [item] = change_value(payload)["statuses"]
    item["status"] = status
    item["timestamp"] = str(at)
    if errors is not None:
        item["errors"] = errors
    return payload


async def apply(store, status, **kwargs):
    routed = await route_payload(
        WebhookPayload.model_validate(status_payload(status, **kwargs)), RESOLVER
    )
    return [await store.apply_status(item) for item in routed.statuses]


async def current(sessionmaker) -> Message:
    [message] = await rows(sessionmaker, Message)
    return message


async def events(sessionmaker):
    return await rows(sessionmaker, MessageStatusEvent, MessageStatusEvent.created_at)


async def test_statuses_in_order_move_the_message_forward(store, sessionmaker, outbound):
    for offset, status in enumerate(["sent", "delivered", "read"]):
        assert await apply(store, status, at=T0 + offset) == [True]
        message = await current(sessionmaker)
        assert message.status == status
        assert as_utc(message.status_updated_at) == datetime.fromtimestamp(T0 + offset, UTC)

    history = await events(sessionmaker)
    assert [(e.status, e.applied) for e in history] == [
        ("sent", True),  # stored as "sent" already; the event adds its timestamp
        ("delivered", True),
        ("read", True),
    ]
    assert {e.message_id for e in history} == {outbound.id}
    assert {e.business_id for e in history} == {"shop"}


async def test_out_of_order_statuses_never_move_the_message_backwards(
    store, sessionmaker, outbound
):
    await apply(store, "read", at=T0 + 20)
    await apply(store, "delivered", at=T0 + 10)
    await apply(store, "sent", at=T0)

    message = await current(sessionmaker)
    assert message.status == MessageStatus.READ
    assert as_utc(message.status_updated_at) == datetime.fromtimestamp(T0 + 20, UTC)
    # Every status is still in the history, marked as not applied.
    history = {e.status: e for e in await events(sessionmaker)}
    assert {s: e.applied for s, e in history.items()} == {
        "read": True,
        "delivered": False,
        "sent": False,
    }
    assert as_utc(history["delivered"].occurred_at) == datetime.fromtimestamp(T0 + 10, UTC)


async def test_failed_status_stores_error_code_and_title(store, sessionmaker, outbound):
    errors = [
        {
            "code": 131047,
            "title": "Re-engagement message",
            "message": "Re-engagement message",
            "error_data": {"details": "Message failed to send because more than 24 hours..."},
        }
    ]
    assert await apply(store, "failed", errors=errors) == [True]

    message = await current(sessionmaker)
    assert message.status == MessageStatus.FAILED
    assert (message.error_code, message.error_title) == (131047, "Re-engagement message")
    [event] = await events(sessionmaker)
    assert (event.status, event.applied) == ("failed", True)
    assert (event.error_code, event.error_title) == (131047, "Re-engagement message")
    assert event.error_message == "Re-engagement message"
    assert event.raw_payload["errors"][0]["code"] == 131047
    assert event.raw_payload["id"] == WAMID


async def test_failed_after_delivered_applies_but_not_after_read(store, sessionmaker, outbound):
    await apply(store, "delivered")
    await apply(store, "failed", errors=[{"code": 131026, "title": "Message undeliverable"}])
    assert (await current(sessionmaker)).status == MessageStatus.FAILED

    # A late "read" doesn't undo the failure, and nothing replaces it.
    await apply(store, "read")
    assert (await current(sessionmaker)).status == MessageStatus.FAILED


async def test_failed_after_read_is_recorded_but_not_applied(store, sessionmaker, outbound):
    await apply(store, "read")
    await apply(store, "failed", errors=[{"code": 131026, "title": "Message undeliverable"}])

    message = await current(sessionmaker)
    assert message.status == MessageStatus.READ
    assert message.error_code is None
    failed = next(e for e in await events(sessionmaker) if e.status == "failed")
    assert failed.applied is False
    assert failed.error_code == 131026


async def test_repeated_status_is_ignored(store, sessionmaker, outbound):
    assert await apply(store, "delivered", at=T0) == [True]
    assert await apply(store, "delivered", at=T0) == [False]
    # Even with a different timestamp, it's the same status for the same message.
    assert await apply(store, "delivered", at=T0 + 5) == [False]

    [event] = await events(sessionmaker)
    assert event.status == "delivered"
    assert as_utc((await current(sessionmaker)).status_updated_at) == datetime.fromtimestamp(
        T0, UTC
    )


async def test_status_for_unknown_message_is_logged_and_ignored(
    store, sessionmaker, outbound, caplog
):
    with caplog.at_level(logging.WARNING, logger="app.services.message_store"):
        assert await apply(store, "delivered", wamid="wamid.NOT_OURS") == [False]

    assert await events(sessionmaker) == []
    assert (await current(sessionmaker)).status == MessageStatus.SENT
    [record] = [r for r in caplog.records if "unknown whatsapp message" in r.message]
    assert record.wa_message_id == "wamid.NOT_OURS"


async def test_status_from_another_business_is_ignored(store, sessionmaker, outbound):
    # The shop's message ID, but the delivery is for the cafe's number.
    assert await apply(store, "read", number=CAFE_NUMBER) == [False]

    assert (await current(sessionmaker)).status == MessageStatus.SENT
    assert await events(sessionmaker) == []


async def test_status_for_an_inbound_message_is_ignored(store, sessionmaker):
    async with sessionmaker() as session, session.begin():
        await add_message(
            session,
            wa_message_id=WAMID,
            direction=MessageDirection.INBOUND,
            status=MessageStatus.RECEIVED,
        )

    assert await apply(store, "read") == [False]
    assert (await current(sessionmaker)).status == MessageStatus.RECEIVED


async def test_unknown_status_value_is_ignored(store, sessionmaker, outbound, caplog):
    with caplog.at_level(logging.WARNING, logger="app.services.message_store"):
        assert await apply(store, "deleted") == [False]

    assert await events(sessionmaker) == []
    assert any("unknown whatsapp status" in r.message for r in caplog.records)


async def test_webhook_applies_statuses_by_default(database_url, sessionmaker, outbound):
    settings = make_settings(
        database_url=database_url,
        whatsapp_app_secret="test-app-secret",
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
    )
    with TestClient(create_app(settings)) as client:
        for status in ("read", "delivered"):
            response = client.post("/webhooks/whatsapp", **signed_webhook(status_payload(status)))
            assert response.status_code == 200

    assert (await current(sessionmaker)).status == MessageStatus.READ
    assert len(await events(sessionmaker)) == 2
