"""RESET CHAT (WIZ-50) on Postgres, end to end through the signed webhook.

Purpose:
    A customer's chat, media file, summary, stage and history are stored; a signed RESET CHAT
    webhook then deletes all of it, sends the confirmation once through the fake Graph API
    without storing it, keeps the webhook call log, and leaves other customers alone. The next
    message starts a fresh contact.

How it is used:
    Run with `make test-api`. The `graph` fixture patches app.main.make_http_client.

Contents:
    test_*: one test per behaviour. Helpers: post(), counts().
"""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from app.models import Contact, Conversation, Media, MediaStatus, Message, WebhookEvent
from app.models.auto_reply import ReplyJob
from app.models.availability import AvailabilityCheck
from app.models.customer_stage import CustomerStage, CustomerStageEvent
from app.models.customer_summary import CustomerSummary
from app.models.messaging import MessageStatusEvent
from app.services.chat_reset import CONFIRMATION_TEXT
from tests.conftest import make_settings
from tests.support.graph import API_VERSION, GRAPH_BASE_URL, TOKEN, FakeGraph
from tests.support.whatsapp import TEST_APP_SECRET, load_payload, signed_webhook

pytestmark = pytest.mark.api

URL = "/webhooks/whatsapp"
SHOP_NUMBER = "1000000000000010"
CUSTOMER = "447700900123"
OTHER = "447700900999"
TABLES = (
    Contact,
    Conversation,
    Message,
    MessageStatusEvent,
    Media,
    ReplyJob,
    CustomerSummary,
    CustomerStage,
    CustomerStageEvent,
    AvailabilityCheck,
)


@pytest.fixture
def graph(monkeypatch):
    graph = FakeGraph()
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    return graph


@pytest.fixture
def settings(test_database_url, graph, tmp_path):
    return make_settings(
        database_url=test_database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
        whatsapp_access_token=TOKEN,
        whatsapp_graph_base_url=GRAPH_BASE_URL,
        whatsapp_api_version=API_VERSION,
        whatsapp_send_backoff_seconds=0,
        webhook_log_enabled=True,
        auto_reply_enabled=True,
        media_local_dir=str(tmp_path / "media"),
    )


async def post(api_client, text, *, wa_id=CUSTOMER, message_id):
    payload = load_payload(
        "text_message", phone_number_id=SHOP_NUMBER, wa_id=wa_id, text=text, message_id=message_id
    )
    response = await api_client.post(URL, **signed_webhook(payload))
    assert response.status_code == 200


async def counts(db_session):
    db_session.expire_all()
    return {
        model.__tablename__: await db_session.scalar(select(func.count()).select_from(model))
        for model in TABLES
    }


async def add_customer_data(db_session, contact, media_file, key):
    message = await db_session.scalar(
        select(Message).join(Conversation).where(Conversation.contact_id == contact.id)
    )
    now = datetime.now(UTC)
    media_file.parent.mkdir(parents=True, exist_ok=True)
    media_file.write_bytes(b"photo")
    db_session.add(
        Media(
            business_id="shop",
            message_id=message.id,
            wa_media_id=f"m-{contact.wa_id}",
            status=MediaStatus.STORED,
            attempts=1,
            storage_backend="local",
            storage_path=key,
        )
    )
    db_session.add(
        MessageStatusEvent(
            business_id="shop",
            message_id=message.id,
            status="delivered",
            occurred_at=now,
            applied=False,
            raw_payload={},
        )
    )
    db_session.add(
        CustomerSummary(
            contact_id=contact.id, business_id="shop", data={"name": "Asha"}, admin_edited_fields=[]
        )
    )
    db_session.add(
        CustomerStage(
            contact_id=contact.id,
            business_id="shop",
            stage="booked",
            check_in=date(2026, 12, 20),
            check_out=date(2026, 12, 22),
            changed_at=now,
            source="admin",
        )
    )
    db_session.add(
        CustomerStageEvent(
            business_id="shop",
            contact_id=contact.id,
            from_stage="enquirer",
            to_stage="booked",
            source="admin",
            at=now,
        )
    )
    db_session.add(
        AvailabilityCheck(
            contact_id=contact.id, business_id="shop", checked_at=now, status="free", result={}
        )
    )
    await db_session.commit()


async def test_reset_chat_wipes_the_customer_and_confirms(
    api_client, db_session, graph, settings, tmp_path
):
    for wa_id in (CUSTOMER, OTHER):
        await post(api_client, "Is parking free?", wa_id=wa_id, message_id=f"wamid.in{wa_id}")
    contacts = {c.wa_id: c for c in await db_session.scalars(select(Contact))}
    old_id = contacts[CUSTOMER].id
    files = {}
    for wa_id, contact in contacts.items():
        key = f"shop/2026/12/{wa_id}.jpg"
        files[wa_id] = tmp_path / "media" / key
        await add_customer_data(db_session, contact, files[wa_id], key)
    before = await counts(db_session)
    assert all(n >= 2 for n in before.values()), before

    await post(api_client, "RESET CHAT", message_id="wamid.RESET")

    after = await counts(db_session)
    # Exactly the other customer's rows remain: half of each table.
    assert after == {table: n // 2 for table, n in before.items()}, after
    [left] = list(await db_session.scalars(select(Contact)))
    assert left.wa_id == OTHER
    assert not files[CUSTOMER].exists()
    assert files[OTHER].exists()
    # The command is not stored anywhere but the webhook log; the confirmation went out once.
    assert await db_session.scalar(select(Message).where(Message.text_body == "RESET CHAT")) is None
    assert (
        await db_session.scalar(select(Message).where(Message.text_body == CONFIRMATION_TEXT))
        is None
    )
    assert [s["text"]["body"] for s in graph.sends] == [CONFIRMATION_TEXT]
    assert graph.sends[0]["to"] == CUSTOMER
    assert await db_session.scalar(select(func.count()).select_from(WebhookEvent)) == 3

    await post(api_client, "Hi", message_id="wamid.AFTER")
    db_session.expire_all()
    fresh = await db_session.scalar(select(Contact).where(Contact.wa_id == CUSTOMER))
    assert fresh is not None and fresh.id != old_id
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(CustomerStage)
            .where(CustomerStage.contact_id == fresh.id)
        )
        == 0
    )
