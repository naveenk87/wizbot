"""A conversation's recent messages as chat history for the answer prompt (WIZ-36).

Purpose:
    A customer's follow-up on WhatsApp ("And for kids?") only makes sense with the earlier
    messages. Before answering an inbound message, the reply code (WIZ-12) loads the last few
    messages of that conversation with recent_history() and passes them to the shared answer
    service (apps/admin wizbot_admin.answering.answer_question, `history=`), which trims them
    to a token budget, sends them as customer/business turns and uses the previous customer
    turn for retrieval. The answer service never reads this table itself.

    Only the message being answered's own conversation and business are read, and only
    messages sent before it: never the message itself, anything after it, or anything older
    than `max_age` before it (by default WhatsApp's 24-hour service window, so yesterday's chat
    doesn't leak into today's question).

How it is used:
    turns = await recent_history(session, business_id, conversation_id,
                                 before_message_id=message.id,
                                 limit=settings.chat_history_messages,
                                 max_age=timedelta(hours=settings.chat_history_max_age_hours))
    Tested on SQLite in tests/test_chat_history.py.

Contents:
    ChatTurn: one earlier message (customer or business), the same fields as the admin's.
    MEDIA_PLACEHOLDERS: the text for a media message without a caption, e.g. "[image]".
    turn_text(message): a stored message's text for history, or None to skip it.
    recent_history(...): the last `limit` turns before a message, oldest first.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.messaging import Message, MessageDirection, MessageStatus, StoredMessageType
from app.schemas.conversations import utc

ROLES: dict[MessageDirection, Literal["customer", "business"]] = {
    MessageDirection.INBOUND: "customer",
    MessageDirection.OUTBOUND: "business",
}
MEDIA_PLACEHOLDERS = {
    StoredMessageType.IMAGE: "[image]",
    StoredMessageType.AUDIO: "[audio]",
    StoredMessageType.VIDEO: "[video]",
    StoredMessageType.DOCUMENT: "[document]",
    StoredMessageType.STICKER: "[sticker]",
    StoredMessageType.LOCATION: "[location]",
}
# Never part of history: reactions and types we don't understand.
SKIPPED_TYPES = (StoredMessageType.REACTION, StoredMessageType.UNSUPPORTED)


@dataclass(frozen=True)
class ChatTurn:
    """One earlier message: "customer" (inbound) or "business" (our reply), its text and time.

    The same fields as wizbot_admin.answering.ChatTurn, so either can be passed as history.
    """

    role: Literal["customer", "business"]
    text: str
    sent_at: datetime | None = None


def turn_text(message: Message) -> str | None:
    """The message's text (body, caption or interactive title), a placeholder for media
    without a caption, or None when it shouldn't be in history."""
    if message.type in SKIPPED_TYPES:
        return None
    if message.direction == MessageDirection.OUTBOUND and message.status == MessageStatus.FAILED:
        return None  # the customer never saw it
    text = " ".join((message.text_body or "").split())
    return text or MEDIA_PLACEHOLDERS.get(message.type)


async def recent_history(
    session: AsyncSession,
    business_id: str,
    conversation_id: uuid.UUID,
    *,
    before_message_id: uuid.UUID,
    limit: int = 10,
    max_age: timedelta | None = timedelta(hours=24),
) -> list[ChatTurn]:
    """The last `limit` messages of the conversation before `before_message_id`, oldest first.

    Both directions. The message itself and anything sent after it are excluded, and so is
    anything sent more than `max_age` before it (None for no age limit). Returns [] when
    `limit` is 0 or the message isn't in this business's conversation.
    """
    if limit <= 0:
        return []
    current = (
        await session.execute(
            select(Message.sent_at, Message.created_at).where(
                Message.id == before_message_id,
                Message.business_id == business_id,
                Message.conversation_id == conversation_id,
            )
        )
    ).first()
    if current is None:
        return []
    sent_at, created_at = current
    # Earlier by WhatsApp's timestamp; for the same second, the one we stored first.
    earlier = or_(
        Message.sent_at < sent_at,
        and_(Message.sent_at == sent_at, Message.created_at < created_at),
    )
    conditions = [
        Message.business_id == business_id,
        Message.conversation_id == conversation_id,
        Message.id != before_message_id,
        earlier,
        Message.type.not_in(SKIPPED_TYPES),
        or_(
            Message.direction == MessageDirection.INBOUND,
            Message.status != MessageStatus.FAILED,
        ),
        or_(Message.text_body.is_not(None), Message.type.in_(list(MEDIA_PLACEHOLDERS))),
    ]
    if max_age is not None:
        conditions.append(Message.sent_at >= sent_at - max_age)
    stmt = (
        select(Message)
        .where(*conditions)
        .order_by(Message.sent_at.desc(), Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    turns = []
    for message in reversed((await session.scalars(stmt)).all()):
        text = turn_text(message)
        if text:
            turns.append(ChatTurn(ROLES[message.direction], text, utc(message.sent_at)))
    return turns
