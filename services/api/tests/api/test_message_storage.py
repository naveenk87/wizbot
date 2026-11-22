"""WIZ-9 on Postgres: signed webhook deliveries are stored, once, under the right business.

Purpose:
    End-to-end checks of POST /webhooks/whatsapp and app.services.message_store on the real
    database, including the constraints SQLite can't fully show.

How it is used:
    Run with `make test-api`. `settings` maps SHOP_NUMBER to business "shop"; payloads come
    from tests.support.whatsapp.

Contents:
    Text, image, location, interactive and unknown-type messages are stored with the right
    type, raw payload and links. Repeated and concurrent deliveries store one message. Two
    businesses never share contacts or conversations, and Postgres refuses a conversation that
    points at another business's contact. count(db_session, model): helper row count.
"""

import asyncio

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import Contact, Conversation, Message, StoredMessageType
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.message_store import MessageStore
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.conftest import make_settings
from tests.support.whatsapp import TEST_APP_SECRET, change_value, load_payload, signed_webhook

URL = "/webhooks/whatsapp"
SHOP_NUMBER = "1000000000000010"
CAFE_NUMBER = "1000000000000020"
CUSTOMER = "447700900123"


@pytest.fixture
def settings(test_database_url):
    """Test settings with SHOP_NUMBER configured as business "shop"."""
    return make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
    )


async def count(db_session, model) -> int:
    """Number of rows in `model`'s table."""
    return await db_session.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize(
    ("fixture", "stored_type"),
    [
        ("text_message", StoredMessageType.TEXT),
        ("image_message", StoredMessageType.IMAGE),
        ("location_message", StoredMessageType.LOCATION),
        ("interactive_reply", StoredMessageType.INTERACTIVE),
        ("unknown_type_message", StoredMessageType.UNSUPPORTED),
    ],
)
async def test_delivered_message_is_stored(api_client, db_session, fixture, stored_type):
    payload = load_payload(fixture, phone_number_id=SHOP_NUMBER, wa_id=CUSTOMER)

    response = await api_client.post(URL, **signed_webhook(payload))

    assert response.status_code == 200
    message = await db_session.scalar(select(Message))
    contact = await db_session.scalar(select(Contact))
    conversation = await db_session.scalar(select(Conversation))
    assert message.business_id == contact.business_id == conversation.business_id == "shop"
    assert message.type == stored_type
    assert message.raw_payload == change_value(payload)["messages"][0]
    assert conversation.contact_id == contact.id
    assert message.conversation_id == conversation.id


async def test_duplicate_delivery_stores_one_message(api_client, db_session):
    payload = load_payload("text_message", phone_number_id=SHOP_NUMBER)

    for _ in range(2):
        assert (await api_client.post(URL, **signed_webhook(payload))).status_code == 200

    assert await count(db_session, Message) == 1
    assert await count(db_session, Contact) == 1
    assert await count(db_session, Conversation) == 1


async def test_concurrent_duplicate_deliveries_store_one_message(app, api_client, db_session):
    """Meta can retry while the first delivery is still being processed."""
    payload = load_payload("text_message", phone_number_id=SHOP_NUMBER)
    routed = await route_payload(
        WebhookPayload.model_validate(payload), app.state.business_resolver
    )
    store = MessageStore(app.state.sessionmaker)

    results = await asyncio.gather(*(store.store(routed.messages[0]) for _ in range(5)))

    assert sorted(results) == [False, False, False, False, True]
    assert await count(db_session, Message) == 1
    assert await count(db_session, Contact) == 1


async def test_two_businesses_never_share_contacts_or_conversations(app, api_client, db_session):
    app.state.business_resolver = SettingsBusinessResolver(
        numbers={SHOP_NUMBER: Business(id="shop"), CAFE_NUMBER: Business(id="cafe")}
    )
    for number, message_id in ((SHOP_NUMBER, "wamid.SHOP"), (CAFE_NUMBER, "wamid.CAFE")):
        payload = load_payload(
            "text_message", phone_number_id=number, wa_id=CUSTOMER, message_id=message_id
        )
        assert (await api_client.post(URL, **signed_webhook(payload))).status_code == 200

    rows = (
        await db_session.execute(
            select(Message.business_id, Conversation.business_id, Contact.business_id)
            .join(Conversation, Message.conversation_id == Conversation.id)
            .join(Contact, Conversation.contact_id == Contact.id)
        )
    ).all()
    assert sorted(rows) == [("cafe", "cafe", "cafe"), ("shop", "shop", "shop")]


async def test_postgres_refuses_a_conversation_for_another_business_contact(api_client, db_session):
    payload = load_payload("text_message", phone_number_id=SHOP_NUMBER)
    await api_client.post(URL, **signed_webhook(payload))
    shop_contact_id = await db_session.scalar(select(Contact.id))

    with pytest.raises(IntegrityError, match="fk_conversations_business_contact_contacts"):
        await db_session.execute(
            text(
                "INSERT INTO conversations (id, business_id, contact_id, last_message_at) "
                "VALUES (gen_random_uuid(), 'cafe', :contact_id, now())"
            ),
            {"contact_id": shop_contact_id},
        )
