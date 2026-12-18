"""Unit tests for the team handoff and its pause (WIZ-77) on SQLite.

Purpose:
    The admin's "handoff" answer makes the worker send AUTO_REPLY_HANDOFF_TEXT and pause the
    chat with reason handoff:<reason>, with no cooldown, and later messages get nothing until
    Resume. A team member's reply from the WhatsApp Business app (an smb_message_echoes event,
    or a status for a wamid WizBot never sent) pauses the chat with reason team_replied and
    skips the reply jobs already queued; WizBot's own sends never do. Resume clears the
    reason, and the conversations API shows why and when a chat was paused. Logs never carry
    message text.

How it is used:
    Run with `make test`. `database_url` and `sessionmaker` (tests/conftest.py) give each test
    a migrated SQLite file. The fake admin and sender come from tests/support/auto_reply.py.

Contents:
    test_*: one test per behaviour. Helpers: paused(), deliver(), echo_payload(),
    status_payload().
"""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.main import create_app
from app.models import (
    Conversation,
    Message,
    MessageDirection,
    ReplyJob,
    ReplyJobStatus,
    ReplyKind,
    SkipReason,
)
from app.schemas.whatsapp_webhook import WebhookPayload
from app.services.admin_client import AdminAnswer, AdminClient
from app.services.auto_reply import AutoReplyConfig, AutoReplyStore
from app.services.handoff import OWN_SENDS, handoff_reason, remember_own_send
from app.services.message_store import MessageStore
from app.services.whatsapp_webhook import Business, SettingsBusinessResolver, route_payload
from tests.conftest import make_settings
from tests.support.auth import auth_headers
from tests.support.conversations import T0, Msg
from tests.support.whatsapp import change_value, load_payload
from tests.test_auto_reply import CONFIG, chat, jobs, worker_for

SHOP_NUMBER = "1000000000000010"
RESOLVER = SettingsBusinessResolver(numbers={SHOP_NUMBER: Business(id="shop")})
CUSTOMER = "447700900001"
HANDOFF = AdminAnswer(status="handoff", handoff_reason="asked_for_human", question_id=None)
ANSWERED = AdminAnswer(status="answered", reply_text="Yes, free parking.", question_id="q1")
TEAM_TEXT = "Hi, this is Priya from the front desk."


@pytest.fixture(autouse=True)
def _forget_own_sends():
    OWN_SENDS.clear()
    yield
    OWN_SENDS.clear()


async def paused(sessionmaker, conversation) -> Conversation:
    async with sessionmaker() as session:
        row = await session.get(Conversation, conversation.id)
        assert row is not None
        return row


def unix(minute: float) -> str:
    return str(int((T0 + timedelta(minutes=minute)).timestamp()))


def echo_payload(*, minute: float = 2, to: str = CUSTOMER, wamid: str = "wamid.TEAM1", **extra):
    payload = load_payload("message_echo", phone_number_id=SHOP_NUMBER)
    [echo] = change_value(payload)["message_echoes"]
    echo.update({"to": to, "id": wamid, "timestamp": unix(minute)})
    echo["text"]["body"] = TEAM_TEXT
    echo.update(extra)
    return payload


def status_payload(*, wamid: str, minute: float = 2, to: str = CUSTOMER, status="sent"):
    payload = load_payload("status_update", phone_number_id=SHOP_NUMBER, message_id=wamid)
    [item] = change_value(payload)["statuses"]
    item.update({"recipient_id": to, "timestamp": unix(minute), "status": status})
    return payload


async def deliver(store: MessageStore, payload) -> None:
    routed = await route_payload(WebhookPayload.model_validate(payload), RESOLVER)
    for item in routed.messages:
        await store.process_message(item)
    for status in routed.statuses:
        await store.process_status(status)
    for echo in routed.echoes:
        await store.process_echo(echo)


# ----- Handoff from the admin's check -----


async def test_a_handoff_sends_the_handoff_text_and_pauses_the_chat(sessionmaker):
    conversation, _, [job] = await chat(sessionmaker, [Msg(0, "Can I speak to a real person?")])
    worker, _, sender, clock = worker_for(sessionmaker, 3, CONFIG, HANDOFF)
    await worker.run_once()

    [reply] = sender.sent
    assert reply.text == "One of our team members will get back to you shortly."
    assert reply.kind == ReplyKind.HANDOFF
    [done] = await jobs(sessionmaker)
    assert done.status == ReplyJobStatus.SENT
    assert done.answer_status == "handoff"
    assert done.reply_kind == ReplyKind.HANDOFF
    row = await paused(sessionmaker, conversation)
    assert row.auto_reply_paused is True
    assert row.auto_reply_paused_reason == "handoff:asked_for_human"
    assert row.auto_reply_paused_at is not None


async def test_after_a_handoff_the_next_message_gets_no_reply(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "I want a human")])
    worker, admin, sender, clock = worker_for(sessionmaker, 3, CONFIG, HANDOFF, ANSWERED)
    await worker.run_once()
    from tests.support.auto_reply import add_inbound

    await add_inbound(sessionmaker, conversation, "Hello?", T0 + timedelta(minutes=4))
    clock.now = T0 + timedelta(minutes=5)
    await worker.run_once()

    assert len(sender.sent) == 1
    assert len(admin.bodies) == 1
    later = (await jobs(sessionmaker))[-1]
    assert later.status == ReplyJobStatus.SKIPPED
    assert later.skip_reason == SkipReason.PAUSED


@pytest.mark.parametrize("reason", ["rude", "agitated", "unhappy_with_reply"])
async def test_each_handoff_reason_is_kept(sessionmaker, reason):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "...")])
    answer = AdminAnswer(status="handoff", handoff_reason=reason)
    worker, _, sender, _ = worker_for(sessionmaker, 3, CONFIG, answer)
    await worker.run_once()
    assert sender.sent[0].kind == ReplyKind.HANDOFF
    assert (await paused(sessionmaker, conversation)).auto_reply_paused_reason == (
        f"handoff:{reason}"
    )


def test_unknown_handoff_reasons_are_stored_as_other():
    assert handoff_reason("ASKED_FOR_HUMAN") == "handoff:asked_for_human"
    assert handoff_reason("bored") == "handoff:other"
    assert handoff_reason(None) == "handoff:other"


async def test_a_first_reply_handoff_opens_with_the_welcome(sessionmaker):
    await chat(sessionmaker, [Msg(0, "Get me a manager")])
    answer = AdminAnswer(status="handoff", handoff_reason="asked_for_human", greeting="Welcome!")
    worker, _, sender, _ = worker_for(sessionmaker, 3, CONFIG, answer)
    await worker.run_once()
    assert sender.sent[0].text == (
        "Welcome!\n\nOne of our team members will get back to you shortly."
    )


async def test_the_handoff_text_is_configurable(sessionmaker):
    await chat(sessionmaker, [Msg(0, "human please")])
    config = AutoReplyConfig(enabled=True, handoff_text="A colleague will reply soon.")
    worker, _, sender, _ = worker_for(sessionmaker, 3, config, HANDOFF)
    await worker.run_once()
    assert sender.sent[0].text == "A colleague will reply soon."


async def test_a_handoff_ignores_the_fallback_cooldown(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Parking?")])
    fallback = AdminAnswer(status="no_answer")
    worker, _, sender, clock = worker_for(sessionmaker, 3, CONFIG, fallback, HANDOFF)
    await worker.run_once()
    from tests.support.auto_reply import add_inbound

    await add_inbound(
        sessionmaker, conversation, "Useless. Get me a person", T0 + timedelta(minutes=4)
    )
    clock.now = T0 + timedelta(minutes=5)
    await worker.run_once()
    assert [r.kind for r in sender.sent] == [ReplyKind.FALLBACK, ReplyKind.HANDOFF]


async def test_a_failed_handoff_send_still_leaves_the_chat_paused(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "human")])
    worker, _, sender, _ = worker_for(sessionmaker, 3, CONFIG, HANDOFF)
    sender.fail = RuntimeError("graph down")
    await worker.run_once()
    [job] = await jobs(sessionmaker)
    assert job.status == ReplyJobStatus.FAILED
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is True


async def test_a_handoff_never_logs_message_text(sessionmaker, caplog):
    await chat(sessionmaker, [Msg(0, "You are useless, I want a person")])
    worker, _, _, _ = worker_for(sessionmaker, 3, CONFIG, HANDOFF)
    with caplog.at_level(logging.DEBUG):
        await worker.run_once()
    text = " ".join(
        f"{r.getMessage()} {r.__dict__}" for r in caplog.records if r.name.startswith("app")
    )
    assert "useless" not in text
    assert "team members" not in text
    assert "handoff:asked_for_human" in text


# ----- Resume and the API -----


async def test_resume_clears_the_reason_and_replies_start_again(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "human")])
    worker, _, sender, clock = worker_for(sessionmaker, 3, CONFIG, HANDOFF, ANSWERED)
    await worker.run_once()
    async with sessionmaker() as session:
        await AutoReplyStore(session, "shop").set_paused(conversation.id, False)
    row = await paused(sessionmaker, conversation)
    assert (row.auto_reply_paused, row.auto_reply_paused_reason) == (False, None)
    assert row.auto_reply_paused_at is None

    from tests.support.auto_reply import add_inbound

    await add_inbound(sessionmaker, conversation, "Parking?", T0 + timedelta(minutes=4))
    clock.now = T0 + timedelta(minutes=5)
    await worker.run_once()
    assert [r.kind for r in sender.sent] == [ReplyKind.HANDOFF, ReplyKind.ANSWER]


async def test_the_admins_pause_has_reason_admin_and_skips_queued_jobs(sessionmaker):
    conversation, _, [job] = await chat(sessionmaker, [Msg(0, "Parking?")])
    async with sessionmaker() as session:
        await AutoReplyStore(session, "shop").set_paused(conversation.id, True)
    row = await paused(sessionmaker, conversation)
    assert row.auto_reply_paused_reason == "admin"
    [skipped] = await jobs(sessionmaker)
    assert skipped.status == ReplyJobStatus.SKIPPED
    assert skipped.skip_reason == SkipReason.PAUSED


async def test_the_conversations_api_shows_why_and_when(database_url, sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "human")])
    worker, _, _, _ = worker_for(sessionmaker, 3, CONFIG, HANDOFF)
    await worker.run_once()
    app = create_app(make_settings(database_url=database_url, auto_reply_enabled=True))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=auth_headers()
        ) as client:
            url = f"/v1/conversations/{conversation.id}"
            got = (await client.get(url)).json()
            assert got["auto_reply_paused"] is True
            assert got["auto_reply_paused_reason"] == "handoff:asked_for_human"
            assert got["auto_reply_paused_at"].startswith("2026-11-01T09:03")
            listed = (await client.get("/v1/conversations")).json()["items"][0]
            assert listed["auto_reply_paused_reason"] == "handoff:asked_for_human"
            await client.put(f"{url}/auto-reply", json={"paused": False})
            got = (await client.get(url)).json()
            assert got["auto_reply_paused"] is False
            assert got["auto_reply_paused_reason"] is None
            assert got["auto_reply_paused_at"] is None


async def test_the_admin_client_reads_the_handoff_reason():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"status": "handoff", "reply_text": "", "handoff_reason": "rude"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AdminClient(http, base_url="http://admin", key="k", timeout=5)
        answer = await client.reply({"question": "x"})
    assert (answer.status, answer.handoff_reason) == ("handoff", "rude")


# ----- Team replies from the WhatsApp Business app -----


async def test_an_echo_pauses_the_chat_and_is_stored_as_outbound(sessionmaker):
    conversation, _, [job] = await chat(sessionmaker, [Msg(0, "Is the pool open?")])
    store = MessageStore(sessionmaker, auto_reply=CONFIG)
    await deliver(store, echo_payload(minute=1))

    row = await paused(sessionmaker, conversation)
    assert row.auto_reply_paused is True
    assert row.auto_reply_paused_reason == "team_replied"
    [queued] = await jobs(sessionmaker)
    assert queued.status == ReplyJobStatus.SKIPPED
    assert queued.skip_reason == SkipReason.PAUSED
    async with sessionmaker() as session:
        stored = (
            await session.execute(select(Message).where(Message.wa_message_id == "wamid.TEAM1"))
        ).scalar_one()
    assert stored.direction == MessageDirection.OUTBOUND
    assert stored.text_body == TEAM_TEXT
    assert stored.conversation_id == conversation.id
    # No reply job for our own (team) message.
    assert len(await jobs(sessionmaker)) == 1


async def test_an_echo_stops_a_reply_that_is_being_written(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Is the pool open?")])
    worker, _, sender, _ = worker_for(sessionmaker, 3, CONFIG)
    store = MessageStore(sessionmaker, auto_reply=CONFIG)

    async def reply_after_team(body):
        await deliver(store, echo_payload(minute=2))
        return ANSWERED

    worker.admin.reply = reply_after_team  # type: ignore[method-assign]
    await worker.run_once()
    assert sender.sent == []
    [job] = await jobs(sessionmaker)
    assert job.skip_reason == SkipReason.PAUSED


async def test_a_repeated_echo_after_resume_does_not_pause_again(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    store = MessageStore(sessionmaker, auto_reply=CONFIG)
    await deliver(store, echo_payload())
    async with sessionmaker() as session:
        await AutoReplyStore(session, "shop").set_paused(conversation.id, False)
    await deliver(store, echo_payload())
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_an_echo_keeps_an_earlier_handoff_reason(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "human")])
    worker, _, _, _ = worker_for(sessionmaker, 3, CONFIG, HANDOFF)
    await worker.run_once()
    await deliver(MessageStore(sessionmaker), echo_payload(minute=4))
    row = await paused(sessionmaker, conversation)
    assert row.auto_reply_paused_reason == "handoff:asked_for_human"


async def test_an_echo_to_an_unknown_customer_changes_nothing(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    await deliver(MessageStore(sessionmaker), echo_payload(to="447700900999"))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False
    async with sessionmaker() as session:
        assert (
            await session.scalar(select(Message.id).where(Message.wa_message_id == "wamid.TEAM1"))
        ) is None


async def test_an_echo_older_than_the_chat_does_not_pause(sessionmaker):
    """After RESET CHAT the customer starts again; a late echo from before must not pause."""
    conversation, _, _ = await chat(sessionmaker, [Msg(10, "Hi again")])
    await deliver(MessageStore(sessionmaker), echo_payload(minute=5))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_an_echo_of_our_own_send_changes_nothing(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    remember_own_send("wamid.OURS")
    await deliver(MessageStore(sessionmaker), echo_payload(wamid="wamid.OURS"))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_an_echo_of_a_stored_message_changes_nothing(sessionmaker):
    conversation, rows, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    await deliver(MessageStore(sessionmaker), echo_payload(wamid=rows[0].wa_message_id))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_an_edit_or_revoke_echo_pauses_but_is_not_stored(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    payload = echo_payload(type="revoke")
    change_value(payload)["message_echoes"][0].pop("text")
    await deliver(MessageStore(sessionmaker), payload)
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is True
    async with sessionmaker() as session:
        outbound = await session.scalar(
            select(Message.id).where(Message.direction == MessageDirection.OUTBOUND)
        )
    assert outbound is None


async def test_a_status_for_an_unknown_wamid_pauses_when_enabled(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    store = MessageStore(sessionmaker, team_reply_on_unknown_status=True)
    await deliver(store, status_payload(wamid="wamid.FROMAPP"))
    row = await paused(sessionmaker, conversation)
    assert (row.auto_reply_paused, row.auto_reply_paused_reason) == (True, "team_replied")


async def test_a_status_for_an_unknown_wamid_is_ignored_when_disabled(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    await deliver(MessageStore(sessionmaker), status_payload(wamid="wamid.FROMAPP"))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_statuses_of_our_unstored_sends_never_pause(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    remember_own_send("wamid.RESETCONFIRM")
    store = MessageStore(sessionmaker, team_reply_on_unknown_status=True)
    await deliver(store, status_payload(wamid="wamid.RESETCONFIRM"))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_statuses_of_our_stored_sends_never_pause(sessionmaker):
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hi")])
    worker, _, sender, _ = worker_for(sessionmaker, 3, CONFIG)
    await worker.run_once()
    async with sessionmaker() as session:
        wamid = await session.scalar(
            select(Message.wa_message_id).where(Message.direction == MessageDirection.OUTBOUND)
        )
    store = MessageStore(sessionmaker, team_reply_on_unknown_status=True)
    await deliver(store, status_payload(wamid=wamid, minute=4, status="delivered"))
    assert (await paused(sessionmaker, conversation)).auto_reply_paused is False


async def test_the_webhook_routes_echoes_to_the_processor(database_url):
    from fastapi.testclient import TestClient

    from tests.support.whatsapp import TEST_APP_SECRET, signed_webhook

    received = []

    class Recorder:
        async def process_message(self, item):
            pass

        async def process_status(self, item):
            pass

        async def process_echo(self, item):
            received.append(item)

    settings = make_settings(
        database_url=database_url,
        whatsapp_app_secret=TEST_APP_SECRET,
        whatsapp_phone_number_id=SHOP_NUMBER,
    )
    with TestClient(create_app(settings, webhook_processor=Recorder())) as client:
        response = client.post("/webhooks/whatsapp", **signed_webhook(echo_payload()))
    assert response.status_code == 200
    [item] = received
    assert (item.message.to, item.message.id) == (CUSTOMER, "wamid.TEAM1")


async def test_reply_jobs_of_other_chats_are_left_alone(sessionmaker):
    await chat(sessionmaker, [Msg(0, "Hi")])
    _, _, [other_job] = await chat(sessionmaker, [Msg(0, "Hi")], wa_id="447700900002", enabled=None)
    await deliver(MessageStore(sessionmaker), echo_payload())
    async with sessionmaker() as session:
        row = await session.get(ReplyJob, other_job.id)
    assert row is not None and row.status == ReplyJobStatus.QUEUED


@pytest.mark.parametrize("how", ["team_replied", "admin"])  # handoff: see above
async def test_a_paused_chat_never_reaches_the_admin_so_no_handoff_check_runs(sessionmaker, how):
    """The handoff check (keywords and model) runs in the admin's /internal/replies, which a
    paused chat's jobs never call: they are skipped (paused) first, so no model cost."""
    conversation, _, _ = await chat(sessionmaker, [Msg(0, "Hello")])
    if how == "team_replied":
        await deliver(MessageStore(sessionmaker), echo_payload(minute=1))
    else:
        async with sessionmaker() as session:
            await AutoReplyStore(session, "shop").set_paused(conversation.id, True)
    from tests.support.auto_reply import add_inbound

    await add_inbound(sessionmaker, conversation, "Can I get a human?", T0 + timedelta(minutes=2))
    worker, admin, sender, _ = worker_for(sessionmaker, 3, CONFIG, HANDOFF)
    await worker.run_once()
    assert admin.bodies == []
    assert sender.sent == []
    assert {j.skip_reason for j in await jobs(sessionmaker)} == {SkipReason.PAUSED}
