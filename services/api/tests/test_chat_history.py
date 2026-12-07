"""Loading a conversation's recent messages as chat history (WIZ-36), on migrated SQLite.

Purpose:
    Unit tests for app.services.chat_history.recent_history: oldest first, both directions,
    the current message and anything after it excluded, the limit, the max age, other
    conversations and businesses excluded, failed outbound messages, reactions and unsupported
    types skipped, and media without a caption shown as a placeholder. Clearing the AI history
    (WIZ-43) hides earlier messages, restoring brings them back, and the customer summary is kept.

How it is used:
    Run with `make test`. The `sessionmaker` fixture in tests/conftest.py gives each test a
    fresh SQLite file migrated with the real Alembic migrations; arrange() writes a contact,
    conversation and messages directly.

Contents:
    T0, arrange(), msg(), history(), and the tests.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import (
    Contact,
    Conversation,
    CustomerSummary,
    Message,
    MessageDirection,
    MessageStatus,
)
from app.services.chat_history import (
    ChatTurn,
    ConversationNotFound,
    HistoryClearer,
    history_cutoff,
    recent_history,
    turn_text,
)

T0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
IN, OUT = MessageDirection.INBOUND, MessageDirection.OUTBOUND


def msg(text, minutes, direction=IN, *, type="text", status=None):
    """A message spec: text, minutes after T0, direction, type and status."""
    if status is None:
        status = MessageStatus.RECEIVED if direction == IN else MessageStatus.SENT
    return {
        "text_body": text,
        "sent_at": T0 + timedelta(minutes=minutes),
        "direction": direction,
        "type": type,
        "status": status,
    }


async def arrange(sessionmaker, specs, *, business_id="shop", wa_id="447700900123"):
    """A contact, conversation and messages; returns (conversation id, [message ids])."""
    async with sessionmaker() as session:
        contact = Contact(
            id=uuid.uuid4(), business_id=business_id, wa_id=wa_id, first_seen_at=T0, last_seen_at=T0
        )
        conversation = Conversation(
            id=uuid.uuid4(), business_id=business_id, contact_id=contact.id, last_message_at=T0
        )
        session.add(contact)
        await session.flush()
        session.add(conversation)
        await session.flush()
        ids = []
        for spec in specs:
            message = Message(
                id=uuid.uuid4(),
                business_id=business_id,
                conversation_id=conversation.id,
                wa_message_id=f"wamid.{uuid.uuid4().hex}",
                raw_payload={},
                **spec,
            )
            session.add(message)
            await session.flush()
            ids.append(message.id)
        await session.commit()
        return conversation.id, ids


async def history(sessionmaker, conversation_id, before, *, business_id="shop", **kw):
    """recent_history in a new session."""
    async with sessionmaker() as session:
        return await recent_history(
            session, business_id, conversation_id, before_message_id=before, **kw
        )


POOL = [
    msg("Do you have a pool?", 0),
    msg("Yes, open 7am to 9pm [1]", 1, OUT),
    msg("And for kids?", 2),
]


async def test_oldest_first_both_directions_without_the_current_message(sessionmaker):
    conversation, ids = await arrange(sessionmaker, POOL)
    turns = await history(sessionmaker, conversation, ids[2])
    assert turns == [
        ChatTurn("customer", "Do you have a pool?", T0),
        ChatTurn("business", "Yes, open 7am to 9pm [1]", T0 + timedelta(minutes=1)),
    ]


async def test_later_messages_are_excluded(sessionmaker):
    conversation, ids = await arrange(sessionmaker, [*POOL, msg("Thanks!", 3)])
    turns = await history(sessionmaker, conversation, ids[2])
    assert [t.text for t in turns] == ["Do you have a pool?", "Yes, open 7am to 9pm [1]"]


async def test_same_second_messages_stored_later_are_excluded(sessionmaker):
    # WhatsApp timestamps are whole seconds; created_at says which we stored first.
    second, third = msg("second", 1), msg("third", 1)
    second["created_at"] = T0 + timedelta(minutes=1, seconds=5)
    third["created_at"] = T0 + timedelta(minutes=1, seconds=6)
    conversation, ids = await arrange(sessionmaker, [msg("first", 0), second, third])
    turns = await history(sessionmaker, conversation, ids[1])
    assert [t.text for t in turns] == ["first"]


async def test_limit_keeps_the_most_recent(sessionmaker):
    conversation, ids = await arrange(sessionmaker, [msg(f"m{i}", i) for i in range(6)])
    turns = await history(sessionmaker, conversation, ids[5], limit=3)
    assert [t.text for t in turns] == ["m2", "m3", "m4"]


async def test_zero_limit_is_off(sessionmaker):
    conversation, ids = await arrange(sessionmaker, POOL)
    assert await history(sessionmaker, conversation, ids[2], limit=0) == []


async def test_max_age_is_measured_from_the_current_message(sessionmaker):
    conversation, ids = await arrange(
        sessionmaker, [msg("yesterday", -60 * 25), msg("an hour ago", -60), msg("now", 0)]
    )
    turns = await history(sessionmaker, conversation, ids[2], max_age=timedelta(hours=24))
    assert [t.text for t in turns] == ["an hour ago"]
    turns = await history(sessionmaker, conversation, ids[2], max_age=None)
    assert [t.text for t in turns] == ["yesterday", "an hour ago"]


async def test_other_conversations_and_businesses_are_excluded(sessionmaker):
    conversation, ids = await arrange(sessionmaker, POOL)
    await arrange(sessionmaker, [msg("other customer", 1)], wa_id="447700900999")
    other_business, other_ids = await arrange(
        sessionmaker, [msg("other business", 1), msg("q", 2)], business_id="cafe"
    )
    turns = await history(sessionmaker, conversation, ids[2])
    assert [t.text for t in turns] == ["Do you have a pool?", "Yes, open 7am to 9pm [1]"]
    # A message id from another business, or the right id asked for as another business.
    assert await history(sessionmaker, conversation, other_ids[1]) == []
    assert await history(sessionmaker, conversation, ids[2], business_id="cafe") == []
    assert await history(sessionmaker, other_business, ids[2], business_id="cafe") == []


async def test_failed_outbound_reactions_and_unsupported_are_skipped(sessionmaker):
    conversation, ids = await arrange(
        sessionmaker,
        [
            msg("Hi", 0),
            msg("never delivered", 1, OUT, status=MessageStatus.FAILED),
            msg(None, 2, type="reaction"),
            msg(None, 3, type="unsupported"),
            msg("Delivered reply", 4, OUT, status=MessageStatus.READ),
            msg("q", 5),
        ],
    )
    turns = await history(sessionmaker, conversation, ids[5])
    assert [(t.role, t.text) for t in turns] == [
        ("customer", "Hi"),
        ("business", "Delivered reply"),
    ]


async def test_media_without_caption_is_a_placeholder(sessionmaker):
    conversation, ids = await arrange(
        sessionmaker,
        [
            msg(None, 0, type="image"),
            msg("Our menu", 1, type="document"),
            msg(None, 2, type="interactive"),
            msg("q", 3),
        ],
    )
    turns = await history(sessionmaker, conversation, ids[3])
    assert [t.text for t in turns] == ["[image]", "Our menu"]


async def test_limit_counts_only_messages_that_make_it_in(sessionmaker):
    conversation, ids = await arrange(
        sessionmaker,
        [msg("keep", 0), msg(None, 1, type="reaction"), msg(None, 2, type="reaction"), msg("q", 3)],
    )
    turns = await history(sessionmaker, conversation, ids[3], limit=1)
    assert [t.text for t in turns] == ["keep"]


def test_turn_text_tidies_whitespace():
    message = Message(
        type="text", direction=IN, status=MessageStatus.RECEIVED, text_body="  a \n b  "
    )
    assert turn_text(message) == "a b"


# ----- Clearing the AI history (WIZ-43) -----


async def clear(sessionmaker, conversation_id, minutes, *, business_id="shop", **kw):
    """Clear the conversation's AI history at T0 + minutes."""
    async with sessionmaker() as session:
        return await HistoryClearer(session, business_id).set(
            conversation_id, cleared=True, now=T0 + timedelta(minutes=minutes), **kw
        )


async def test_clearing_hides_earlier_messages_but_keeps_them(sessionmaker):
    conversation, ids = await arrange(sessionmaker, [*POOL, msg("Thanks", 4), msg("Spa?", 5)])
    result = await clear(sessionmaker, conversation, 2.5, changed_by="admin@example.com")
    assert result.history_cleared_at == T0 + timedelta(minutes=2.5)
    assert result.history_cleared_by == "admin@example.com"
    turns = await history(sessionmaker, conversation, ids[4])
    assert [t.text for t in turns] == ["Thanks"]
    # Right after the clear there is no history at all.
    assert await history(sessionmaker, conversation, ids[3]) == []
    async with sessionmaker() as session:
        stored = await session.scalar(
            select(func.count(Message.id)).where(Message.conversation_id == conversation)
        )
    assert stored == 5


async def test_restoring_brings_the_history_back(sessionmaker):
    conversation, ids = await arrange(sessionmaker, POOL)
    await clear(sessionmaker, conversation, 1.5)
    assert await history(sessionmaker, conversation, ids[2]) == []
    async with sessionmaker() as session:
        result = await HistoryClearer(session, "shop").set(conversation, cleared=False)
    assert result.history_cleared_at is None
    assert len(await history(sessionmaker, conversation, ids[2])) == 2


async def test_clearing_another_business_conversation_is_not_found(sessionmaker):
    conversation, _ = await arrange(sessionmaker, POOL)
    with pytest.raises(ConversationNotFound):
        await clear(sessionmaker, conversation, 3, business_id="cafe")
    async with sessionmaker() as session:
        assert await history_cutoff(session, "shop", conversation) is None


async def test_clearing_keeps_the_customer_summary(sessionmaker):
    conversation, _ = await arrange(sessionmaker, POOL)
    async with sessionmaker() as session:
        contact_id = await session.scalar(
            select(Conversation.contact_id).where(Conversation.id == conversation)
        )
        session.add(
            CustomerSummary(
                contact_id=contact_id,
                business_id="shop",
                data={"name": "Ana"},
                admin_edited_fields=[],
                summarised_at=T0,
            )
        )
        await session.commit()
    await clear(sessionmaker, conversation, 3)
    async with sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(CustomerSummary)) == 1
