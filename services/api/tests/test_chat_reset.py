"""RESET CHAT (WIZ-50), on SQLite migrated with the real Alembic migrations.

Purpose:
    Unit tests for app.services.chat_reset and its hook in MessageStore: the matcher, what a
    reset deletes (every contact-owned table, media files) and keeps (webhook log, other
    customers, the same number at another business), the confirmation sent once and never
    stored, repeated deliveries, a queued auto-reply that must not go out, a fresh start
    afterwards, and SendService.send_unstored_text against the fake Graph API. Postgres runs
    the end-to-end version in tests/api/test_chat_reset.py.

How it is used:
    Run with `make test`; uses the `sessionmaker` fixture from tests/conftest.py.

Contents:
    test_*: one test per behaviour. Helpers: deliver(), seed_customer_data(), FakeConfirm.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import (
    Contact,
    Conversation,
    Media,
    MediaStatus,
    Message,
    MessageDirection,
    MessageStatus,
)
from app.models.auto_reply import ReplyJob
from app.models.availability import AvailabilityCheck
from app.models.customer_stage import CustomerStage, CustomerStageEvent
from app.models.customer_summary import CustomerSummary
from app.models.messaging import MessageStatusEvent
from app.models.webhook_log import WebhookEvent
from app.schemas.whatsapp_webhook import Message as WebhookMessage
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.auto_reply import AutoReplyConfig
from app.services.chat_reset import CONFIRMATION_TEXT, ChatResetter, is_reset_command
from app.services.media import LocalMediaStorage, SettingsAccessTokenProvider
from app.services.message_store import MessageStore
from app.services.whatsapp_send import (
    GraphSendClient,
    SendService,
    SettingsPhoneNumberProvider,
    WhatsAppNotConfigured,
)
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.support.auto_reply import Clock, FakeAdmin, FakeSender, add_job, enable
from tests.support.conversations import T0, Msg, add_conversation
from tests.support.graph import API_VERSION, GRAPH_BASE_URL, TOKEN, FakeGraph
from tests.support.sqlite import rows
from tests.support.whatsapp import change_value, load_payload

SHOP_NUMBER = "1000000000000010"
CAFE_NUMBER = "1000000000000020"
RESOLVER = SettingsBusinessResolver(
    numbers={SHOP_NUMBER: Business(id="shop"), CAFE_NUMBER: Business(id="cafe")}
)
CUSTOMER = "447700900123"
OTHER = "447700900999"
AUTO = AutoReplyConfig(enabled=True, debounce_seconds=5, max_attempts=3)


class FakeConfirm:
    """Records each unstored send; `fail` makes it raise."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.fail: Exception | None = None

    async def send_unstored_text(self, business_id: str, wa_id: str, text: str) -> str:
        if self.fail is not None:
            raise self.fail
        self.sent.append((business_id, wa_id, text))
        return f"wamid.confirm{len(self.sent)}"


@pytest.fixture
def confirm():
    return FakeConfirm()


@pytest.fixture
def media_dir(tmp_path):
    return tmp_path / "media"


@pytest.fixture
def resetter(sessionmaker, confirm, media_dir):
    return ChatResetter(sessionmaker, sender=confirm, storage=LocalMediaStorage(media_dir))


@pytest.fixture
def store(sessionmaker, resetter):
    return MessageStore(sessionmaker, auto_reply=AUTO, chat_reset=resetter)


def _message(body: str, type_: str = "text") -> WebhookMessage:
    raw = {"from": CUSTOMER, "id": "wamid.X", "timestamp": "1795191888", "type": type_}
    if type_ == "text":
        raw["text"] = {"body": body}
    else:
        raw[type_] = {"id": "m1", "caption": body}
    return WebhookMessage.model_validate(raw)


async def deliver(
    store,
    name="text_message",
    *,
    number=SHOP_NUMBER,
    timestamp: int | None = None,
    **overrides,
):
    """Route a fixture payload as the webhook does and process each message in order."""
    payload = load_payload(name, phone_number_id=number, **overrides)
    if timestamp is not None:
        for message in change_value(payload)["messages"]:
            message["timestamp"] = str(timestamp)
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)
    for item in routed.messages:
        await store.process_message(item)


async def count(sessionmaker, model, *where) -> int:
    async with sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


async def seed_customer_data(sessionmaker, store, media_dir, *, wa_id=CUSTOMER, number=SHOP_NUMBER):
    """A chat with text + image (stored file), a status event, a summary, a booked stage with
    history and an availability check. Returns the contact and the media file path."""
    await deliver(
        store,
        "text_message",
        number=number,
        wa_id=wa_id,
        message_id=f"wamid.t{wa_id}{number}",
        timestamp=1795190000,
    )
    await deliver(
        store,
        "image_message",
        number=number,
        wa_id=wa_id,
        message_id=f"wamid.i{wa_id}{number}",
        timestamp=1795190001,
    )
    business_id = RESOLVER.numbers[number].id
    async with sessionmaker() as session, session.begin():
        contact = (
            await session.execute(
                select(Contact).where(Contact.business_id == business_id, Contact.wa_id == wa_id)
            )
        ).scalar_one()
        media = (
            await session.execute(
                select(Media)
                .where(Media.business_id == business_id)
                .join(Message, Message.id == Media.message_id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Conversation.contact_id == contact.id)
            )
        ).scalar_one()
        key = f"{business_id}/2026/12/{media.id}.jpg"
        file = media_dir / key
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"photo")
        media.status = MediaStatus.STORED
        media.storage_backend = "local"
        media.storage_path = key
        message = await session.get(Message, media.message_id)
        session.add(
            MessageStatusEvent(
                id=uuid.uuid4(),
                business_id=business_id,
                message_id=message.id,
                status="delivered",
                occurred_at=datetime.now(UTC),
                applied=False,
                raw_payload={},
            )
        )
        now = datetime.now(UTC)
        session.add(
            CustomerSummary(
                contact_id=contact.id,
                business_id=business_id,
                data={"name": "Asha"},
                admin_edited_fields=[],
            )
        )
        session.add(
            CustomerStage(
                contact_id=contact.id,
                business_id=business_id,
                stage="booked",
                check_in=date(2026, 12, 20),
                check_out=date(2026, 12, 22),
                changed_at=now,
                source="admin",
            )
        )
        session.add(
            CustomerStageEvent(
                business_id=business_id,
                contact_id=contact.id,
                from_stage="enquirer",
                to_stage="booked",
                source="admin",
                at=now,
            )
        )
        session.add(
            AvailabilityCheck(
                contact_id=contact.id,
                business_id=business_id,
                checked_at=now,
                status="free",
                result={},
            )
        )
    return contact, file


# ----- The matcher -----


@pytest.mark.parametrize(
    "body", ["RESET CHAT", "  RESET CHAT  ", "RESET CHAT.", "\nRESET CHAT\n", ".RESET CHAT."]
)
def test_matcher_accepts_the_exact_command(body):
    assert is_reset_command(_message(body))


@pytest.mark.parametrize(
    "body",
    ["reset chat", "Reset Chat", "RESET  CHAT", "RESET CHAT please", "RESETCHAT", "RESET", ""],
)
def test_matcher_rejects_anything_else(body):
    assert not is_reset_command(_message(body))


def test_matcher_rejects_non_text_messages():
    assert not is_reset_command(_message("RESET CHAT", "image"))


# ----- The reset -----


async def test_reset_deletes_everything_for_the_contact(store, sessionmaker, media_dir, confirm):
    contact, file = await seed_customer_data(sessionmaker, store, media_dir)
    assert await count(sessionmaker, ReplyJob) == 2
    assert file.exists()

    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")

    for model in (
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
    ):
        assert await count(sessionmaker, model) == 0, model.__tablename__
    assert not file.exists()
    assert confirm.sent == [("shop", CUSTOMER, CONFIRMATION_TEXT)]


async def test_reset_leaves_other_customers_and_other_businesses_alone(
    store, sessionmaker, media_dir
):
    await seed_customer_data(sessionmaker, store, media_dir)
    other, other_file = await seed_customer_data(sessionmaker, store, media_dir, wa_id=OTHER)
    cafe, cafe_file = await seed_customer_data(sessionmaker, store, media_dir, number=CAFE_NUMBER)

    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")

    contacts = await rows(sessionmaker, Contact)
    assert {(c.business_id, c.wa_id) for c in contacts} == {("shop", OTHER), ("cafe", CUSTOMER)}
    for contact in (other, cafe):
        for model in (CustomerSummary, CustomerStage, CustomerStageEvent, AvailabilityCheck):
            assert await count(sessionmaker, model, model.contact_id == contact.id) == 1
    assert await count(sessionmaker, Message) == 4
    assert other_file.exists() and cafe_file.exists()


async def test_the_command_is_never_stored_or_queued(store, sessionmaker, confirm):
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")

    assert await count(sessionmaker, Message) == 0
    assert await count(sessionmaker, Contact) == 0
    assert await count(sessionmaker, ReplyJob) == 0
    # Sent even with no data to delete, and the confirmation itself is not stored.
    assert confirm.sent == [("shop", CUSTOMER, CONFIRMATION_TEXT)]


async def test_lowercase_is_an_ordinary_message(store, sessionmaker, confirm):
    await deliver(store, text="reset chat", wa_id=CUSTOMER)
    [message] = await rows(sessionmaker, Message)
    assert message.text_body == "reset chat"
    assert await count(sessionmaker, ReplyJob) == 1
    assert confirm.sent == []


async def test_without_a_resetter_the_command_is_stored(sessionmaker):
    store = MessageStore(sessionmaker)
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER)
    assert await count(sessionmaker, Message) == 1


async def test_next_message_is_a_brand_new_customer(store, sessionmaker, media_dir):
    old, _ = await seed_customer_data(sessionmaker, store, media_dir)
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")
    await deliver(store, text="Hi", wa_id=CUSTOMER, message_id="wamid.NEW", timestamp=1795191999)

    [contact] = await rows(sessionmaker, Contact)
    assert contact.id != old.id
    [message] = await rows(sessionmaker, Message)
    assert (message.text_body, message.direction) == ("Hi", "inbound")
    assert await count(sessionmaker, CustomerSummary) == 0
    assert await count(sessionmaker, CustomerStage) == 0  # so the default stage, enquirer


async def test_command_and_new_message_in_one_delivery_keep_the_new_message(
    store, sessionmaker, media_dir
):
    await seed_customer_data(sessionmaker, store, media_dir)
    payload = load_payload("text_message", phone_number_id=SHOP_NUMBER, wa_id=CUSTOMER)
    [first] = change_value(payload)["messages"]
    first.update(id="wamid.RESET", text={"body": "RESET CHAT"})
    second = {**first, "id": "wamid.AFTER", "text": {"body": "Hello again"}}
    change_value(payload)["messages"].append(second)
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)
    for item in routed.messages:
        await store.process_message(item)

    [message] = await rows(sessionmaker, Message)
    assert message.text_body == "Hello again"


async def test_a_repeated_delivery_does_not_confirm_twice(store, sessionmaker, confirm):
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")
    assert len(confirm.sent) == 1


async def test_a_late_repeat_does_not_wipe_the_new_chat(sessionmaker, confirm, media_dir):
    # A fresh resetter (another process, or after a restart) has no memory of the first one.
    store = MessageStore(
        sessionmaker,
        chat_reset=ChatResetter(sessionmaker, sender=confirm, storage=LocalMediaStorage(media_dir)),
    )
    await deliver(
        store, text="Hi again", wa_id=CUSTOMER, message_id="wamid.NEW", timestamp=1795192000
    )
    await deliver(
        store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET", timestamp=1795191000
    )

    assert await count(sessionmaker, Message) == 1
    assert confirm.sent == []


async def test_a_failed_confirmation_still_resets(store, sessionmaker, media_dir, confirm):
    await seed_customer_data(sessionmaker, store, media_dir)
    confirm.fail = WhatsAppNotConfigured("no number")
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")
    assert await count(sessionmaker, Contact) == 0


async def test_a_missing_media_file_does_not_stop_the_reset(store, sessionmaker, media_dir):
    _, file = await seed_customer_data(sessionmaker, store, media_dir)
    file.unlink()
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")
    assert await count(sessionmaker, Contact) == 0


async def test_logs_carry_no_message_text(store, sessionmaker, media_dir, caplog):
    await seed_customer_data(sessionmaker, store, media_dir)
    caplog.set_level("INFO")
    await deliver(store, text="RESET CHAT", wa_id=CUSTOMER, message_id="wamid.RESET")
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "chat reset" in logged
    assert CONFIRMATION_TEXT not in logged
    assert "Asha" not in logged


# ----- Auto-replies around a reset -----


async def test_a_queued_auto_reply_is_not_sent_after_a_reset(sessionmaker, resetter):
    async with sessionmaker() as session:
        conversation, [row], _ = await add_conversation(
            session, wa_id=CUSTOMER, messages=[Msg(0, "Is parking free?")]
        )
        await add_job(session, row, conversation.contact_id, row.sent_at + timedelta(seconds=5))
        await enable(session, "shop", True)
        await session.commit()

    await resetter.reset(
        "shop", CUSTOMER, wa_message_id="wamid.RESET", sent_at=T0 + timedelta(minutes=1)
    )

    clock = Clock(T0 + timedelta(minutes=2))
    admin = FakeAdmin()
    sender = FakeSender(sessionmaker, clock)
    from app.services.auto_reply import ReplyWorker

    worker = ReplyWorker(sessionmaker, AUTO, admin=admin, sender=sender, clock=clock)
    assert await worker.run_once() == 0
    assert sender.sent == []
    assert admin.bodies == []


async def test_first_reply_after_reset_gets_the_welcome_line(sessionmaker, resetter):
    async with sessionmaker() as session:
        await add_conversation(
            session,
            wa_id=CUSTOMER,
            messages=[
                Msg(0, "Hi"),
                Msg(1, "Welcome!", direction=MessageDirection.OUTBOUND, status=MessageStatus.SENT),
            ],
        )
        await enable(session, "shop", True)
        await session.commit()
    await resetter.reset(
        "shop", CUSTOMER, wa_message_id="wamid.RESET", sent_at=T0 + timedelta(minutes=2)
    )

    async with sessionmaker() as session:
        conversation, [row], _ = await add_conversation(
            session, wa_id=CUSTOMER, messages=[Msg(3, "Any rooms?")]
        )
        await add_job(session, row, conversation.contact_id, row.sent_at + timedelta(seconds=5))
        await session.commit()

    from app.services.admin_client import AdminAnswer
    from app.services.auto_reply import ReplyWorker

    clock = Clock(T0 + timedelta(minutes=4))
    admin = FakeAdmin(AdminAnswer(status="answered", reply_text="Yes.", question_id="q1"))
    worker = ReplyWorker(
        sessionmaker, AUTO, admin=admin, sender=FakeSender(sessionmaker, clock), clock=clock
    )
    await worker.run_once()
    [body] = admin.bodies
    assert body["first_reply"] is True
    assert body["history"] == []


# ----- The unstored send -----


async def test_send_unstored_text_sends_and_saves_nothing(sessionmaker):
    graph = FakeGraph()
    service = SendService(
        sessionmaker,
        GraphSendClient(
            graph.http_client(), base_url=GRAPH_BASE_URL, api_version=API_VERSION, timeout=5
        ),
        tokens=SettingsAccessTokenProvider(TOKEN),
        numbers=SettingsPhoneNumberProvider(numbers={"shop": "PHONE1"}),
    )
    wamid = await service.send_unstored_text("shop", CUSTOMER, CONFIRMATION_TEXT)

    assert wamid.startswith("wamid.")
    [sent] = graph.sends
    assert sent["to"] == CUSTOMER
    assert sent["text"]["body"] == CONFIRMATION_TEXT
    assert await count(sessionmaker, Message) == 0


async def test_send_unstored_text_needs_whatsapp_configured(sessionmaker):
    graph = FakeGraph()
    service = SendService(
        sessionmaker,
        GraphSendClient(
            graph.http_client(), base_url=GRAPH_BASE_URL, api_version=API_VERSION, timeout=5
        ),
        tokens=SettingsAccessTokenProvider(TOKEN),
        numbers=SettingsPhoneNumberProvider(numbers={}),
    )
    with pytest.raises(WhatsAppNotConfigured):
        await service.send_unstored_text("shop", CUSTOMER, CONFIRMATION_TEXT)
    assert graph.sends == []


async def test_webhook_log_is_kept(sessionmaker):
    # Nothing in the reset touches webhook_events; the model has no link to contacts.
    assert not any(fk.column.table.name == "contacts" for fk in WebhookEvent.__table__.foreign_keys)
