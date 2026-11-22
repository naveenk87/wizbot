"""Storing inbound WhatsApp messages (WIZ-9), on SQLite migrated with the real Alembic migrations.

Purpose:
    Unit tests for app.services.message_store. Postgres runs the same checks over HTTP in
    tests/api/test_message_storage.py.

How it is used:
    Run with `make test`. `database_url` migrates a fresh SQLite file per test, `sessionmaker`
    turns on SQLite's foreign key checks, and deliver() routes a payload fixture as the webhook
    does and stores each message.

Contents:
    A new number creates a contact, conversation and message; later messages reuse them and
    move last_message_at forward. Each type is stored with its type and full raw payload,
    including fields the model ignores. A repeated delivery stores one message. The same
    number messaging two businesses stays separate, and the database refuses links across
    businesses. A message without a contact block still stores, and the app stores messages
    by default. Helpers: deliver(), rows() and as_utc().
"""

from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import create_app
from app.models import Contact, Conversation, Message, StoredMessageType
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.message_store import MessageStore
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.conftest import make_settings
from tests.support.whatsapp import change_value, load_payload, signed_webhook

SHOP_NUMBER = "1000000000000010"
CAFE_NUMBER = "1000000000000020"
RESOLVER = SettingsBusinessResolver(
    numbers={SHOP_NUMBER: Business(id="shop"), CAFE_NUMBER: Business(id="cafe")}
)
CUSTOMER = "447700900123"


@pytest.fixture
def database_url(tmp_path):
    """A fresh SQLite file migrated to head."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'store.db'}"
    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return url


@pytest.fixture
async def sessionmaker(database_url):
    """A session factory on `database_url`, with foreign key checks on."""
    engine = create_async_engine(database_url)

    @event.listens_for(engine.sync_engine, "connect")
    def enforce_foreign_keys(dbapi_connection, _record):
        # SQLite only checks foreign keys when asked to; Postgres always does.
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def store(sessionmaker):
    """A MessageStore on the test database."""
    return MessageStore(sessionmaker)


async def deliver(store, name, *, number=SHOP_NUMBER, **overrides):
    """Route a fixture payload as the webhook does, store each message, return the results."""
    payload = load_payload(name, phone_number_id=number, **overrides)
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)
    return [await store.store(item) for item in routed.messages]


async def rows(sessionmaker, model):
    """Every row of `model`, read in a new session."""
    async with sessionmaker() as session:
        return list((await session.scalars(select(model))).all())


def as_utc(value: datetime) -> datetime:
    """`value` as an aware UTC datetime."""
    # SQLite hands timestamps back without a timezone; they were stored as UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def test_text_from_a_new_number_creates_contact_conversation_and_message(store, sessionmaker):
    assert await deliver(store, "text_message", text="Do you deliver?", wa_id=CUSTOMER) == [True]

    [contact] = await rows(sessionmaker, Contact)
    [conversation] = await rows(sessionmaker, Conversation)
    [message] = await rows(sessionmaker, Message)
    sent_at = datetime.fromtimestamp(1795191888, UTC)

    assert (contact.business_id, contact.wa_id, contact.profile_name) == (
        "shop",
        CUSTOMER,
        "Test User",
    )
    assert as_utc(contact.first_seen_at) == as_utc(contact.last_seen_at) == sent_at
    assert (conversation.business_id, conversation.contact_id) == ("shop", contact.id)
    assert as_utc(conversation.last_message_at) == sent_at
    assert message.business_id == "shop"
    assert message.conversation_id == conversation.id
    assert message.direction == "inbound"
    assert message.status == "received"
    assert message.type == StoredMessageType.TEXT
    assert message.text_body == "Do you deliver?"
    assert message.wa_message_id == "wamid.TESTMESSAGEID000000000000000000000000000000000001"
    assert as_utc(message.sent_at) == sent_at


async def test_second_message_reuses_contact_and_conversation(store, sessionmaker):
    await deliver(store, "text_message", wa_id=CUSTOMER)
    await deliver(store, "image_message", wa_id=CUSTOMER)  # sent earlier than the text
    await deliver(store, "text_message", wa_id=CUSTOMER, message_id="wamid.LATER", text="Hi")

    [contact] = await rows(sessionmaker, Contact)
    [conversation] = await rows(sessionmaker, Conversation)
    messages = await rows(sessionmaker, Message)

    assert len(messages) == 3
    assert {m.conversation_id for m in messages} == {conversation.id}
    # first/last seen and last_message_at follow WhatsApp's timestamps, not arrival order.
    assert as_utc(contact.first_seen_at) == datetime.fromtimestamp(1763640060, UTC)
    assert as_utc(contact.last_seen_at) == datetime.fromtimestamp(1795191888, UTC)
    assert as_utc(conversation.last_message_at) == datetime.fromtimestamp(1795191888, UTC)
    # Each delivery that carries a profile name updates it; the last one here said "Test User".
    assert contact.profile_name == "Test User"


async def test_last_message_at_moves_forward_with_a_newer_message(store, sessionmaker):
    await deliver(store, "image_message", wa_id=CUSTOMER)
    [before] = await rows(sessionmaker, Conversation)
    await deliver(store, "location_message", wa_id=CUSTOMER)
    [after] = await rows(sessionmaker, Conversation)

    assert after.id == before.id
    assert as_utc(after.last_message_at) == datetime.fromtimestamp(1763640120, UTC)
    assert after.last_message_at > before.last_message_at


@pytest.mark.parametrize(
    ("fixture", "stored_type", "text"),
    [
        ("text_message", StoredMessageType.TEXT, "Test"),
        ("image_message", StoredMessageType.IMAGE, "Is this item in stock?"),
        ("location_message", StoredMessageType.LOCATION, None),
        ("interactive_reply", StoredMessageType.INTERACTIVE, "Opening hours"),
        ("unknown_type_message", StoredMessageType.UNSUPPORTED, None),
    ],
)
async def test_each_type_is_stored_with_its_type_and_full_raw_payload(
    store, sessionmaker, fixture, stored_type, text
):
    await deliver(store, fixture)

    [message] = await rows(sessionmaker, Message)
    sent = change_value(load_payload(fixture))["messages"][0]
    assert message.type == stored_type
    assert message.text_body == text
    # Exactly as Meta sent it, including fields the request model ignores.
    assert message.raw_payload == sent


async def test_raw_payload_keeps_fields_the_model_ignores(store, sessionmaker):
    await deliver(store, "text_message")

    [message] = await rows(sessionmaker, Message)
    assert "internal_1p_only_data" in message.raw_payload
    assert message.raw_payload["from_logical_id"] == "1000000000000004"


async def test_location_coordinates_are_kept_in_the_raw_payload(store, sessionmaker):
    await deliver(store, "location_message")

    [message] = await rows(sessionmaker, Message)
    assert message.raw_payload["location"]["latitude"] == 51.5072


async def test_same_payload_delivered_twice_stores_one_message(store, sessionmaker):
    assert await deliver(store, "text_message") == [True]
    [contact_before] = await rows(sessionmaker, Contact)

    assert await deliver(store, "text_message") == [False]

    assert len(await rows(sessionmaker, Message)) == 1
    assert len(await rows(sessionmaker, Conversation)) == 1
    [contact_after] = await rows(sessionmaker, Contact)
    # The repeat was rolled back entirely, not just the message insert.
    assert contact_after.updated_at == contact_before.updated_at


async def test_same_number_messaging_two_businesses_stays_separate(store, sessionmaker):
    await deliver(store, "text_message", number=SHOP_NUMBER, wa_id=CUSTOMER, message_id="wamid.A")
    await deliver(store, "text_message", number=CAFE_NUMBER, wa_id=CUSTOMER, message_id="wamid.B")

    contacts = {c.business_id: c for c in await rows(sessionmaker, Contact)}
    conversations = {c.business_id: c for c in await rows(sessionmaker, Conversation)}
    messages = {m.business_id: m for m in await rows(sessionmaker, Message)}

    assert set(contacts) == set(conversations) == set(messages) == {"shop", "cafe"}
    assert contacts["shop"].id != contacts["cafe"].id
    for business in ("shop", "cafe"):
        assert conversations[business].contact_id == contacts[business].id
        assert messages[business].conversation_id == conversations[business].id


async def test_database_refuses_to_link_across_businesses(store, sessionmaker):
    await deliver(store, "text_message", number=SHOP_NUMBER)
    [shop_contact] = await rows(sessionmaker, Contact)
    [shop_conversation] = await rows(sessionmaker, Conversation)
    now = datetime.now(UTC)

    async with sessionmaker() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                insert(Conversation).values(
                    business_id="cafe", contact_id=shop_contact.id, last_message_at=now
                )
            )
        await session.rollback()

        with pytest.raises(IntegrityError):
            await session.execute(
                insert(Message).values(
                    business_id="cafe",
                    conversation_id=shop_conversation.id,
                    direction="inbound",
                    wa_message_id="wamid.CROSS",
                    type="text",
                    raw_payload={},
                    sent_at=now,
                    status="received",
                )
            )


async def test_message_without_a_contact_block_still_stores(store, sessionmaker):
    payload = load_payload("text_message", phone_number_id=SHOP_NUMBER)
    change_value(payload)["contacts"] = []
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)

    assert await store.store(routed.messages[0]) is True

    [contact] = await rows(sessionmaker, Contact)
    assert contact.wa_id == CUSTOMER
    assert contact.profile_name is None


async def test_webhook_stores_messages_by_default(database_url, sessionmaker):
    """The app's default processor is the MessageStore: a signed POST ends up in the database."""
    settings = make_settings(
        database_url=database_url,
        whatsapp_app_secret="test-app-secret",
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
    )
    payload = load_payload("interactive_reply", phone_number_id=SHOP_NUMBER)

    with TestClient(create_app(settings)) as client:
        response = client.post("/webhooks/whatsapp", **signed_webhook(payload))
        repeat = client.post("/webhooks/whatsapp", **signed_webhook(payload))

    assert response.status_code == repeat.status_code == 200
    async with sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(Message)) == 1
        message = await session.scalar(select(Message))
    assert message is not None
    assert (message.business_id, message.type) == ("shop", StoredMessageType.INTERACTIVE)
