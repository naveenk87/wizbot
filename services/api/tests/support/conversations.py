"""Arranging conversations with several messages directly in the database (WIZ-11 tests).

Purpose:
    The read API tests need conversations with known contacts, message times, statuses and
    media, for more than one business, without going through the webhook.

How it is used:
    await add_conversation(session, wa_id="447700900001", name="Ana", messages=[...]) inside a
    session, then commit so the app's own sessions can see it.

Contents:
    T0: a fixed base time; messages are placed at T0 + n minutes.
    Msg: what to store for one message.
    add_conversation(session, ...): a contact, its conversation and messages (with media).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.models import (
    Contact,
    Conversation,
    Media,
    MediaStatus,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


@dataclass
class Msg:
    """One message to arrange: minutes after T0, and optionally media."""

    minute: int
    text: str | None = "hello"
    direction: MessageDirection = MessageDirection.INBOUND
    type: StoredMessageType = StoredMessageType.TEXT
    status: MessageStatus = MessageStatus.RECEIVED
    error_code: int | None = None
    error_title: str | None = None
    media_status: MediaStatus | None = None
    media_path: str | None = None
    media_backend: str = "local"


async def add_conversation(
    session,
    *,
    business_id: str = "shop",
    wa_id: str = "447700900001",
    name: str | None = "Ana",
    messages: list[Msg] | None = None,
) -> tuple[Conversation, list[Message], list[Media]]:
    """A contact, its conversation and messages; last_message_at is the latest message's time.

    Flushes; commit before the app's own sessions need to see it.
    """
    messages = messages if messages is not None else [Msg(0)]
    times = [T0 + timedelta(minutes=m.minute) for m in messages]
    contact = Contact(
        id=uuid.uuid4(),
        business_id=business_id,
        wa_id=wa_id,
        profile_name=name,
        first_seen_at=min(times, default=T0),
        last_seen_at=max(times, default=T0),
    )
    conversation = Conversation(
        id=uuid.uuid4(),
        business_id=business_id,
        contact_id=contact.id,
        last_message_at=max(times, default=T0),
    )
    session.add(contact)
    await session.flush()
    session.add(conversation)
    await session.flush()
    rows: list[Message] = []
    media_rows: list[Media] = []
    for spec, at in zip(messages, times, strict=True):
        message = Message(
            id=uuid.uuid4(),
            business_id=business_id,
            conversation_id=conversation.id,
            direction=spec.direction,
            wa_message_id=f"wamid.{uuid.uuid4().hex}",
            type=spec.type,
            text_body=spec.text,
            raw_payload={},
            sent_at=at,
            status=spec.status,
            error_code=spec.error_code,
            error_title=spec.error_title,
        )
        rows.append(message)
        session.add(message)
        await session.flush()
        if spec.media_status is not None:
            media = Media(
                id=uuid.uuid4(),
                business_id=business_id,
                message_id=message.id,
                wa_media_id=f"media-{uuid.uuid4().hex[:8]}",
                mime_type="image/jpeg",
                size_bytes=4,
                status=spec.media_status,
                storage_backend=spec.media_backend if spec.media_path else None,
                storage_path=spec.media_path,
                attempts=1,
            )
            media_rows.append(media)
            session.add(media)
            await session.flush()
    return conversation, rows, media_rows
