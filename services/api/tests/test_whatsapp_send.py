"""Sending WhatsApp replies (WIZ-12) with WIZ-28's save-first store, on SQLite with migrations.

Purpose:
    Covers SendService and GraphSendClient against the fake Graph API: a send inside the
    24-hour window, the row saved before the call, the window check, retries of transient
    errors, permanent failures stored as failed, the token never logged, status webhooks
    matching the sent row (including one that beats the API's answer), and the
    POST /v1/conversations/{id}/messages route and the auto-reply sender wiring.

How it is used:
    Run with `make test`. The Postgres versions are in tests/api/test_send_messages.py.

Contents:
    test_*: one test per behaviour.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.main import create_app
from app.models import (
    Contact,
    Conversation,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)
from app.models.auto_reply import ReplyKind
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.auto_reply import OutgoingReply
from app.services.media import SettingsAccessTokenProvider
from app.services.message_store import MessageStore
from app.services.whatsapp_send import (
    ConversationNotFound,
    GraphSendClient,
    InvalidText,
    OutsideServiceWindow,
    SendFailed,
    SendService,
    SettingsPhoneNumberProvider,
    WhatsAppNotConfigured,
)
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.graph import API_VERSION, GRAPH_BASE_URL, TOKEN, FakeGraph
from tests.support.sqlite import as_utc, rows
from tests.support.whatsapp import change_value, load_payload

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
SHOP_NUMBER = "1000000000000010"
CUSTOMER = "447700900123"
TEXT = "Check-in is from 3pm."


class Sleeps:
    """A fake asyncio.sleep that records the delays."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


async def arrange(
    sessionmaker,
    *,
    business_id: str = "shop",
    inbound_at: datetime | None = NOW - timedelta(hours=1),
) -> Conversation:
    """A contact and conversation, with one inbound message at inbound_at (None: no message)."""
    at = inbound_at or NOW - timedelta(days=3)
    async with sessionmaker() as session, session.begin():
        contact = Contact(
            id=uuid.uuid4(),
            business_id=business_id,
            wa_id=CUSTOMER,
            first_seen_at=at,
            last_seen_at=at,
        )
        conversation = Conversation(
            id=uuid.uuid4(), business_id=business_id, contact_id=contact.id, last_message_at=at
        )
        session.add(contact)
        await session.flush()
        session.add(conversation)
        await session.flush()
        if inbound_at is not None:
            session.add(
                Message(
                    business_id=business_id,
                    conversation_id=conversation.id,
                    direction=MessageDirection.INBOUND,
                    wa_message_id=f"wamid.IN{uuid.uuid4().hex}",
                    type=StoredMessageType.TEXT,
                    text_body="What time is check-in?",
                    raw_payload={},
                    sent_at=inbound_at,
                    status=MessageStatus.RECEIVED,
                )
            )
    return conversation


def make_service(sessionmaker, graph: FakeGraph, sleeps: Sleeps | None = None, **overrides):
    values = dict(
        tokens=SettingsAccessTokenProvider(TOKEN),
        numbers=SettingsPhoneNumberProvider({"shop": SHOP_NUMBER}),
        attempts=3,
        backoff_seconds=1.0,
        window_hours=24.0,
        clock=lambda: NOW,
        sleep=sleeps or Sleeps(),
    )
    values.update(overrides)
    client = GraphSendClient(
        graph.http_client(), base_url=GRAPH_BASE_URL, api_version=API_VERSION, timeout=5
    )
    return SendService(sessionmaker, client, **values)


async def outbound_rows(sessionmaker) -> list[Message]:
    return [
        m
        for m in await rows(sessionmaker, Message, Message.created_at)
        if m.direction == MessageDirection.OUTBOUND
    ]


async def test_send_inside_window_calls_graph_once_and_stores_the_wamid(sessionmaker):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker)

    sent = await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)

    assert graph.send_calls() == 1
    [request] = graph.requests
    assert request.method == "POST"
    assert str(request.url) == f"{GRAPH_BASE_URL}/{API_VERSION}/{SHOP_NUMBER}/messages"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert graph.sends == [
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": CUSTOMER,
            "type": "text",
            "text": {"preview_url": False, "body": TEXT},
        }
    ]
    [message] = await outbound_rows(sessionmaker)
    assert (message.id, message.wa_message_id) == (sent.message_id, "wamid.SENT1")
    assert (message.status, message.text_body, message.type) == (
        MessageStatus.SENT,
        TEXT,
        StoredMessageType.TEXT,
    )
    assert message.status_updated_at is None  # the first "sent" webhook sets it
    [stored_conversation] = await rows(sessionmaker, Conversation)
    assert as_utc(stored_conversation.last_message_at) == NOW


async def test_message_is_saved_pending_before_the_graph_call(sessionmaker):
    seen: list[tuple[MessageStatus, str | None, str | None]] = []

    class Graph:
        async def send(self, phone_number_id, token, payload):
            [row] = await outbound_rows(sessionmaker)
            seen.append((row.status, row.wa_message_id, row.text_body))
            return "wamid.LATE"

    conversation = await arrange(sessionmaker)
    service = SendService(
        sessionmaker,
        Graph(),  # type: ignore[arg-type]
        tokens=SettingsAccessTokenProvider(TOKEN),
        numbers=SettingsPhoneNumberProvider({"shop": SHOP_NUMBER}),
        clock=lambda: NOW,
    )

    await service.send_text("shop", conversation.id, TEXT)

    assert seen == [(MessageStatus.PENDING, None, TEXT)]
    [row] = await outbound_rows(sessionmaker)
    assert (row.status, row.wa_message_id) == (MessageStatus.SENT, "wamid.LATE")


@pytest.mark.parametrize("inbound_at", [NOW - timedelta(hours=24, seconds=1), None])
async def test_outside_the_window_nothing_is_stored_or_sent(sessionmaker, inbound_at):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker, inbound_at=inbound_at)

    with pytest.raises(OutsideServiceWindow) as caught:
        await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)

    assert "24 hours" in str(caught.value)
    assert graph.requests == []
    assert await outbound_rows(sessionmaker) == []


async def test_just_inside_the_window_is_allowed(sessionmaker):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker, inbound_at=NOW - timedelta(hours=23, minutes=59))

    await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)

    assert graph.send_calls() == 1


async def test_another_businesss_conversation_is_not_found(sessionmaker):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker, business_id="rival")

    with pytest.raises(ConversationNotFound):
        await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)
    assert graph.requests == []


@pytest.mark.parametrize("text", ["", "   ", "x" * 4097])
async def test_invalid_text_is_refused(sessionmaker, text):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker)

    with pytest.raises(InvalidText):
        await make_service(sessionmaker, graph).send_text("shop", conversation.id, text)
    assert graph.requests == []


async def test_no_token_or_number_is_not_configured(sessionmaker):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker)

    for overrides in (
        {"tokens": SettingsAccessTokenProvider("")},
        {"numbers": SettingsPhoneNumberProvider({})},
    ):
        with pytest.raises(WhatsAppNotConfigured):
            await make_service(sessionmaker, graph, **overrides).send_text(
                "shop", conversation.id, TEXT
            )
    assert graph.requests == []
    assert await outbound_rows(sessionmaker) == []


async def test_transient_errors_are_retried_with_backoff(sessionmaker):
    graph = FakeGraph()
    graph.fail_send(429, (500, {"message": "Unknown error", "code": 1}))
    sleeps = Sleeps()
    conversation = await arrange(sessionmaker)

    sent = await make_service(sessionmaker, graph, sleeps).send_text("shop", conversation.id, TEXT)

    assert graph.send_calls() == 3
    assert sleeps.delays == [1.0, 2.0]
    assert sent.wa_message_id == "wamid.SENT1"
    [message] = await outbound_rows(sessionmaker)
    assert message.status == MessageStatus.SENT


async def test_meta_rate_limit_code_on_a_400_is_retried(sessionmaker):
    graph = FakeGraph()
    graph.fail_send((400, {"message": "Rate limit hit", "code": 130429}))
    conversation = await arrange(sessionmaker)

    await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)

    assert graph.send_calls() == 2


async def test_connection_failure_is_retried_but_a_read_timeout_is_not(sessionmaker):
    graph = FakeGraph()
    graph.fail_send(httpx.ConnectError("refused"))
    conversation = await arrange(sessionmaker)
    service = make_service(sessionmaker, graph)

    await service.send_text("shop", conversation.id, TEXT)
    assert graph.send_calls() == 2

    graph.fail_send(httpx.ReadTimeout("slow"))
    with pytest.raises(SendFailed) as caught:
        await service.send_text("shop", conversation.id, TEXT)
    assert graph.send_calls() == 3
    assert "may have been sent" in caught.value.title


async def test_permanent_error_is_returned_and_stored_as_failed(sessionmaker):
    graph = FakeGraph()
    graph.fail_send(
        (
            400,
            {
                "message": "(#131030) Recipient phone number not in allowed list",
                "type": "OAuthException",
                "code": 131030,
                "error_data": {"details": "Recipient phone number not in allowed list"},
            },
        )
    )
    sleeps = Sleeps()
    conversation = await arrange(sessionmaker)

    with pytest.raises(SendFailed) as caught:
        await make_service(sessionmaker, graph, sleeps).send_text("shop", conversation.id, TEXT)

    assert graph.send_calls() == 1
    assert sleeps.delays == []
    [message] = await outbound_rows(sessionmaker)
    assert caught.value.message_id == message.id
    assert caught.value.code == 131030
    assert (message.status, message.wa_message_id, message.text_body) == (
        MessageStatus.FAILED,
        None,
        TEXT,
    )
    assert message.error_code == 131030
    assert message.error_title == "(#131030) Recipient phone number not in allowed list"


async def test_transient_errors_that_never_clear_end_failed(sessionmaker):
    graph = FakeGraph()
    graph.fail_send(503, 503, 503)
    conversation = await arrange(sessionmaker)

    with pytest.raises(SendFailed):
        await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)

    assert graph.send_calls() == 3
    [message] = await outbound_rows(sessionmaker)
    assert message.status == MessageStatus.FAILED
    assert message.error_title == "WhatsApp returned HTTP 503"


async def test_access_token_is_never_logged(sessionmaker, caplog):
    caplog.set_level(logging.DEBUG)
    graph = FakeGraph()
    conversation = await arrange(sessionmaker)
    service = make_service(sessionmaker, graph)

    await service.send_text("shop", conversation.id, TEXT)
    graph.fail_send(500, 500, 500)
    with pytest.raises(SendFailed) as caught:
        await service.send_text("shop", conversation.id, TEXT)

    assert caplog.records
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
        assert TOKEN not in repr(record.__dict__)
        if record.name.startswith("app."):
            # Our own logs carry ids, never the text (library debug logs may echo SQL params).
            assert TEXT not in repr(record.__dict__)
    assert TOKEN not in str(caught.value)
    for message in await outbound_rows(sessionmaker):
        assert TOKEN not in repr(message.raw_payload)


# ----- Status webhooks find the sent row -----

RESOLVER = SettingsBusinessResolver(numbers={SHOP_NUMBER: Business(id="shop")})


async def apply(store: MessageStore, status: str, wamid: str, at: int) -> list[bool]:
    payload = load_payload("status_update", phone_number_id=SHOP_NUMBER, message_id=wamid)
    [item] = change_value(payload)["statuses"]
    item.update(status=status, timestamp=str(at))
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)
    return [await store.apply_status(item) for item in routed.statuses]


async def test_delivered_and_read_webhooks_update_the_sent_message(sessionmaker):
    graph = FakeGraph()
    conversation = await arrange(sessionmaker)
    sent = await make_service(sessionmaker, graph).send_text("shop", conversation.id, TEXT)
    store = MessageStore(sessionmaker)

    t0 = int(NOW.timestamp())
    for status, offset in [("sent", 1), ("delivered", 2), ("read", 3)]:
        assert await apply(store, status, sent.wa_message_id, t0 + offset) == [True]

    [message] = await outbound_rows(sessionmaker)
    assert message.id == sent.message_id
    assert message.status == MessageStatus.READ
    assert as_utc(message.status_updated_at) == NOW + timedelta(seconds=3)


async def test_status_that_beats_the_api_answer_waits_for_it(sessionmaker):
    conversation = await arrange(sessionmaker)
    wamid = "wamid.RACE"
    store: MessageStore

    class Graph:
        """Meta answers only after its "sent" webhook has already been processed."""

        async def send(self, phone_number_id, token, payload):
            assert await apply(store, "sent", wamid, int(NOW.timestamp())) == [True]
            return wamid

    service = SendService(
        sessionmaker,
        Graph(),  # type: ignore[arg-type]
        tokens=SettingsAccessTokenProvider(TOKEN),
        numbers=SettingsPhoneNumberProvider({"shop": SHOP_NUMBER}),
        clock=lambda: NOW,
    )
    polls: list[float] = []

    async def sleep(delay: float) -> None:
        # The webhook's wait: on its first poll, the send finishes writing the wamid.
        polls.append(delay)
        if len(polls) == 1:
            async with sessionmaker() as session, session.begin():
                [row] = [
                    m
                    for m in (await session.execute(Message.__table__.select())).all()
                    if m.direction == MessageDirection.OUTBOUND
                ]
                await session.execute(
                    Message.__table__.update()
                    .where(Message.id == row.id)
                    .values(wa_message_id=wamid, status=MessageStatus.SENT)
                )

    store = MessageStore(sessionmaker, status_match_wait_seconds=3.0, sleep=sleep)

    await service.send_text("shop", conversation.id, TEXT)

    assert len(polls) == 1
    [message] = await outbound_rows(sessionmaker)
    assert message.status == MessageStatus.SENT
    assert as_utc(message.status_updated_at) == NOW  # the early webhook was applied


async def test_unknown_status_does_not_wait_when_nothing_is_in_flight(sessionmaker):
    sleeps = Sleeps()
    store = MessageStore(sessionmaker, status_match_wait_seconds=3.0, sleep=sleeps)

    assert await apply(store, "sent", "wamid.FROM_META_PAGE", int(NOW.timestamp())) == [False]
    assert sleeps.delays == []


async def test_unknown_status_gives_up_after_the_wait(sessionmaker):
    conversation = await arrange(sessionmaker)
    async with sessionmaker() as session, session.begin():
        session.add(
            Message(
                business_id="shop",
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                wa_message_id=None,
                type=StoredMessageType.TEXT,
                text_body=TEXT,
                raw_payload={},
                sent_at=NOW,
                status=MessageStatus.PENDING,
            )
        )
    sleeps = Sleeps()
    store = MessageStore(sessionmaker, status_match_wait_seconds=1.0, sleep=sleeps)

    assert await apply(store, "sent", "wamid.OTHER", int(NOW.timestamp())) == [False]
    assert sleeps.delays == [0.25] * 4


# ----- The route and the auto-reply wiring -----


def send_settings(database_url, **overrides):
    values = dict(
        database_url=database_url,
        whatsapp_phone_number_id=SHOP_NUMBER,
        whatsapp_business_id="shop",
        whatsapp_access_token=TOKEN,
        whatsapp_graph_base_url=GRAPH_BASE_URL,
        whatsapp_api_version=API_VERSION,
        whatsapp_send_backoff_seconds=0,
    )
    values.update(overrides)
    return make_settings(**values)


async def call(app, method, url, **kwargs) -> httpx.Response:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=auth_headers()
        ) as client:
            return await client.request(method, url, **kwargs)


async def test_route_sends_and_returns_the_message(database_url, sessionmaker, monkeypatch):
    graph = FakeGraph()
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    conversation = await arrange(sessionmaker, inbound_at=datetime.now(UTC) - timedelta(hours=1))
    app = create_app(send_settings(database_url))

    response = await call(
        app, "POST", f"/v1/conversations/{conversation.id}/messages", json={"text": TEXT}
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["direction"], body["text"], body["status"]) == ("outbound", TEXT, "sent")
    assert graph.send_calls() == 1
    [message] = await outbound_rows(sessionmaker)
    assert str(message.id) == body["id"]


async def test_route_outside_window_is_422(database_url, sessionmaker, monkeypatch):
    graph = FakeGraph()
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    conversation = await arrange(sessionmaker, inbound_at=datetime.now(UTC) - timedelta(days=2))
    app = create_app(send_settings(database_url))

    response = await call(
        app, "POST", f"/v1/conversations/{conversation.id}/messages", json={"text": TEXT}
    )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["type"] == "outside_service_window"
    assert "24 hours" in error["msg"]
    assert graph.requests == []


async def test_route_failed_send_is_502_with_the_failed_message(
    database_url, sessionmaker, monkeypatch
):
    graph = FakeGraph()
    graph.fail_send((400, {"message": "(#131047) Re-engagement message", "code": 131047}))
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    conversation = await arrange(sessionmaker, inbound_at=datetime.now(UTC) - timedelta(hours=1))
    app = create_app(send_settings(database_url))

    response = await call(
        app, "POST", f"/v1/conversations/{conversation.id}/messages", json={"text": TEXT}
    )

    assert response.status_code == 502
    body = response.json()
    assert "131047" in body["detail"]
    assert body["message"]["status"] == "failed"
    assert body["message"]["error"] == {"code": 131047, "title": "(#131047) Re-engagement message"}


async def test_route_errors(database_url, sessionmaker, monkeypatch):
    graph = FakeGraph()
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    conversation = await arrange(sessionmaker, inbound_at=datetime.now(UTC) - timedelta(hours=1))
    url = f"/v1/conversations/{conversation.id}/messages"

    app = create_app(send_settings(database_url))
    assert (await call(app, "POST", url, json={"text": ""})).status_code == 422
    assert (await call(app, "POST", url, json={"text": "x" * 4097})).status_code == 422
    other = f"/v1/conversations/{uuid.uuid4()}/messages"
    assert (await call(app, "POST", other, json={"text": TEXT})).status_code == 404
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (await client.post(url, json={"text": TEXT})).status_code == 401

    unconfigured = create_app(send_settings(database_url, whatsapp_access_token=""))
    response = await call(unconfigured, "POST", url, json={"text": TEXT})
    assert response.status_code == 503
    assert "WHATSAPP_ACCESS_TOKEN" in response.json()["detail"]
    assert graph.requests == []


async def test_send_service_is_the_default_reply_sender(database_url, sessionmaker, monkeypatch):
    graph = FakeGraph()
    monkeypatch.setattr("app.main.make_http_client", lambda settings: graph.http_client())
    conversation = await arrange(sessionmaker, inbound_at=datetime.now(UTC) - timedelta(hours=1))
    app = create_app(send_settings(database_url))

    async with app.router.lifespan_context(app):
        assert app.state.reply_sender is app.state.send_service
        outbound_id = await app.state.reply_sender.send_reply(
            OutgoingReply(
                business_id="shop",
                conversation_id=conversation.id,
                contact_id=conversation.contact_id,
                reply_to_message_id=uuid.uuid4(),
                text=TEXT,
                kind=ReplyKind.ANSWER,
            )
        )

    [message] = await outbound_rows(sessionmaker)
    assert (message.id, message.status) == (outbound_id, MessageStatus.SENT)


def test_a_passed_in_reply_sender_is_kept():
    class Sender:
        async def send_reply(self, reply):
            raise NotImplementedError

    sender = Sender()
    app = create_app(make_settings(), reply_sender=sender)
    assert app.state.reply_sender is sender
