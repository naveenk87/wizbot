"""Arranging stored messages directly in the database.

Purpose:
    Status tests need outbound messages with a known wamid. The send service (WIZ-12) makes
    them too, but arranging rows directly keeps those tests independent of the Graph API fake.

How it is used:
    await add_message(session, wa_message_id="wamid.X") inside a session; commit before the
    app's own sessions need to see it.

Contents:
    CUSTOMER: the default customer number.
    add_message(session, ...): a message with its contact and conversation.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.models import Contact, Conversation, Message, MessageDirection, MessageStatus

CUSTOMER = "447700900123"


async def add_message(
    session,
    *,
    business_id: str = "shop",
    wa_message_id: str = "wamid.OUTBOUND1",
    direction: MessageDirection = MessageDirection.OUTBOUND,
    status: MessageStatus = MessageStatus.SENT,
    wa_id: str = CUSTOMER,
) -> Message:
    """A message in a conversation with wa_id, creating the contact and conversation. Flushes,
    so commit it before the app's own sessions need to see it."""
    now = datetime.now(UTC)
    contact = Contact(
        id=uuid.uuid4(), business_id=business_id, wa_id=wa_id, first_seen_at=now, last_seen_at=now
    )
    conversation = Conversation(
        id=uuid.uuid4(), business_id=business_id, contact_id=contact.id, last_message_at=now
    )
    message = Message(
        id=uuid.uuid4(),
        business_id=business_id,
        conversation_id=conversation.id,
        direction=direction,
        wa_message_id=wa_message_id,
        type="text",
        text_body="Your order is on its way",
        raw_payload={},
        sent_at=now,
        status=status,
    )
    session.add(contact)
    await session.flush()
    session.add(conversation)
    await session.flush()
    session.add(message)
    await session.flush()
    return message
