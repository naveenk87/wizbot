"""POST /v1/conversations/{id}/messages on Postgres (WIZ-12), end to end with status webhooks.

Purpose:
    The send route against the real database and the fake Graph API: a reply inside the
    24-hour window is sent once and stored with its wamid; the signed "delivered" and "read"
    webhooks then update that row; outside the window it is a 422 with nothing sent; another
    business's conversation is a 404; failed sends stay as failed rows (several may have no
    wamid, which the unique index allows).

How it is used:
    Run with `make test-api`. The `graph` fixture patches app.main.make_http_client.

Contents:
    test_*: one test per behaviour.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    Contact,
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.graph import API_VERSION, GRAPH_BASE_URL, TOKEN, FakeGraph
from tests.support.whatsapp import TEST_APP_SECRET, change_value, load_payload, signed_webhook

SHOP_NUMBER = "1000000000000010"
CUSTOMER = "447700900123"
TEXT = "Breakfast is served from 7 to 10."


@pytest.fixture
def graph(monkeypatch):
    graph = FakeGraph()
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    return graph


@pytest.fixture
def settings(test_database_url, graph):
    return make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
        whatsapp_access_token=TOKEN,
        whatsapp_graph_base_url=GRAPH_BASE_URL,
        whatsapp_api_version=API_VERSION,
        whatsapp_send_backoff_seconds=0,
    )


async def arrange(db_session, *, business_id="shop", inbound_ago=timedelta(hours=1)):
    at = datetime.now(UTC) - inbound_ago
    contact = Contact(
        id=uuid.uuid4(), business_id=business_id, wa_id=CUSTOMER, first_seen_at=at, last_seen_at=at
    )
    conversation = Conversation(
        id=uuid.uuid4(), business_id=business_id, contact_id=contact.id, last_message_at=at
    )
    db_session.add(contact)
    await db_session.flush()
    db_session.add(conversation)
    await db_session.flush()
    db_session.add(
        Message(
            business_id=business_id,
            conversation_id=conversation.id,
            direction=MessageDirection.INBOUND,
            wa_message_id=f"wamid.IN{uuid.uuid4().hex}",
            type=StoredMessageType.TEXT,
            text_body="When is breakfast?",
            raw_payload={},
            sent_at=at,
            status=MessageStatus.RECEIVED,
        )
    )
    await db_session.commit()
    return conversation


def status_payload(wamid, status, at):
    payload = load_payload("status_update", phone_number_id=SHOP_NUMBER, message_id=wamid)
    [item] = change_value(payload)["statuses"]
    item.update(status=status, timestamp=str(at), recipient_id=CUSTOMER)
    return payload


async def test_reply_is_sent_stored_and_updated_by_status_webhooks(api_client, db_session, graph):
    conversation_id = (await arrange(db_session)).id

    response = await api_client.post(
        f"/v1/conversations/{conversation_id}/messages",
        json={"text": TEXT},
        headers=auth_headers(),
    )

    assert response.status_code == 201, response.text
    assert graph.send_calls() == 1
    message = await db_session.scalar(
        select(Message).where(Message.direction == MessageDirection.OUTBOUND)
    )
    assert (message.wa_message_id, message.status, message.text_body) == (
        "wamid.SENT1",
        MessageStatus.SENT,
        TEXT,
    )
    message_id = message.id

    now = int(datetime.now(UTC).timestamp())
    for status, offset in [("delivered", 1), ("read", 2)]:
        hook = await api_client.post(
            "/webhooks/whatsapp",
            **signed_webhook(status_payload("wamid.SENT1", status, now + offset)),
        )
        assert hook.status_code == 200

    db_session.expire_all()
    message = await db_session.get(Message, message_id)
    assert message.status == MessageStatus.READ
    listed = await api_client.get(
        f"/v1/conversations/{conversation_id}/messages",
        params={"order": "desc", "limit": 1},
        headers=auth_headers(),
    )
    [latest] = listed.json()["items"]
    assert (latest["direction"], latest["text"], latest["status"]) == ("outbound", TEXT, "read")
    page = (await api_client.get("/v1/conversations", headers=auth_headers())).json()
    assert page["items"][0]["last_message"]["text"] == TEXT


async def test_outside_the_window_is_422_and_nothing_is_sent(api_client, db_session, graph):
    conversation = await arrange(db_session, inbound_ago=timedelta(hours=25))

    response = await api_client.post(
        f"/v1/conversations/{conversation.id}/messages",
        json={"text": TEXT},
        headers=auth_headers(),
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "outside_service_window"
    assert graph.requests == []
    outbound = await db_session.scalar(
        select(Message).where(Message.direction == MessageDirection.OUTBOUND)
    )
    assert outbound is None


async def test_another_businesss_conversation_is_404(api_client, db_session, graph):
    conversation = await arrange(db_session, business_id="rival")

    response = await api_client.post(
        f"/v1/conversations/{conversation.id}/messages",
        json={"text": TEXT},
        headers=auth_headers(),
    )

    assert response.status_code == 404
    assert graph.requests == []


async def test_failed_sends_are_kept_without_a_wamid(api_client, db_session, graph):
    conversation = await arrange(db_session)
    error = {"message": "(#131030) Recipient phone number not in allowed list", "code": 131030}
    graph.fail_send((400, error), (400, error))

    for _ in range(2):
        response = await api_client.post(
            f"/v1/conversations/{conversation.id}/messages",
            json={"text": TEXT},
            headers=auth_headers(),
        )
        assert response.status_code == 502
        assert response.json()["message"]["error"]["code"] == 131030

    failed = (
        await db_session.scalars(
            select(Message).where(Message.direction == MessageDirection.OUTBOUND)
        )
    ).all()
    assert [(m.status, m.wa_message_id) for m in failed] == [(MessageStatus.FAILED, None)] * 2
