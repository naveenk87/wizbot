"""Response bodies of the /v1 conversations, messages and media API (WIZ-11).

Purpose:
    The JSON shapes the admin interface and the chatbot read. They describe stored data in
    plain terms (contact name, message text, media summary) and never expose Meta's raw JSON or
    where a file is stored.

How it is used:
    app.api.conversations and app.api.media return these as response_model, and build them with
    the from_* helpers here. Shapes are also listed for the admin's WIZ-27 page in the PR.

Contents:
    ContactOut, MessagePreview, ConversationOut, ConversationPage: GET /v1/conversations.
    MessageError, MediaSummary, MessageOut, MessagePage: GET /v1/conversations/{id}/messages.
    MediaLink: GET /v1/media/{id}.
    utc(dt): an aware UTC datetime (SQLite returns naive ones).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from app.models.customer_stage import CustomerStageKey
from app.models.messaging import (
    Contact,
    Conversation,
    Media,
    MediaStatus,
    Message,
    MessageDirection,
    MessageStatus,
    StoredMessageType,
)


def utc(dt: datetime) -> datetime:
    """dt as an aware UTC datetime; naive values (from SQLite) are taken to be UTC already."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class ContactOut(BaseModel):
    """The customer in a conversation."""

    id: uuid.UUID
    wa_id: str = Field(description="The customer's WhatsApp number, digits only.")
    name: str | None = Field(description="The customer's WhatsApp profile name, if known.")
    stage: CustomerStageKey = Field(
        default=CustomerStageKey.ENQUIRER,
        description="Where the customer is in their journey (WIZ-39); enquirer by default.",
    )


class MessagePreview(BaseModel):
    """The latest message in a conversation, for a list row."""

    id: uuid.UUID
    direction: MessageDirection
    type: StoredMessageType
    text: str | None
    sent_at: datetime
    status: MessageStatus


class ConversationOut(BaseModel):
    """A business's conversation with one contact."""

    id: uuid.UUID
    contact: ContactOut
    last_message_at: datetime
    last_message: MessagePreview | None
    created_at: datetime

    @classmethod
    def from_rows(
        cls,
        conversation: Conversation,
        contact: Contact,
        last: Message | None,
        stage: CustomerStageKey | None = None,
    ) -> ConversationOut:
        """Build from a conversation, its contact, its latest message and the contact's stage."""
        preview = None
        if last is not None:
            preview = MessagePreview(
                id=last.id,
                direction=last.direction,
                type=last.type,
                text=last.text_body,
                sent_at=utc(last.sent_at),
                status=last.status,
            )
        return cls(
            id=conversation.id,
            contact=ContactOut(
                id=contact.id,
                wa_id=contact.wa_id,
                name=contact.profile_name,
                stage=stage or CustomerStageKey.ENQUIRER,
            ),
            last_message_at=utc(conversation.last_message_at),
            last_message=preview,
            created_at=utc(conversation.created_at),
        )


class ConversationPage(BaseModel):
    """One page of conversations, newest first."""

    items: list[ConversationOut]
    next_cursor: str | None = Field(description="Pass as `cursor` for the next page; null at end.")


class MessageError(BaseModel):
    """Why WhatsApp failed to deliver an outbound message."""

    code: int | None
    title: str | None


class MediaSummary(BaseModel):
    """The file attached to a media message. GET /v1/media/{id} gives a link to it."""

    id: uuid.UUID
    status: MediaStatus = Field(description="pending until downloaded, then stored or failed.")
    mime_type: str | None
    filename: str | None
    size_bytes: int | None

    @classmethod
    def from_row(cls, media: Media) -> MediaSummary:
        """Build from a media row."""
        return cls(
            id=media.id,
            status=media.status,
            mime_type=media.mime_type,
            filename=media.filename,
            size_bytes=media.size_bytes,
        )


class MessageOut(BaseModel):
    """One message in a conversation."""

    id: uuid.UUID
    conversation_id: uuid.UUID
    direction: MessageDirection
    type: StoredMessageType
    text: str | None = Field(description="Text, media caption or interactive reply title.")
    sent_at: datetime
    status: MessageStatus
    status_updated_at: datetime | None
    error: MessageError | None
    media: MediaSummary | None

    @classmethod
    def from_rows(cls, message: Message, media: Media | None) -> MessageOut:
        """Build from a message and its media row, if it has one."""
        error = None
        if message.error_code is not None or message.error_title is not None:
            error = MessageError(code=message.error_code, title=message.error_title)
        return cls(
            id=message.id,
            conversation_id=message.conversation_id,
            direction=message.direction,
            type=message.type,
            text=message.text_body,
            sent_at=utc(message.sent_at),
            status=message.status,
            status_updated_at=utc(message.status_updated_at) if message.status_updated_at else None,
            error=error,
            media=MediaSummary.from_row(media) if media is not None else None,
        )


class MessagePage(BaseModel):
    """One page of a conversation's messages, in the requested order."""

    items: list[MessageOut]
    next_cursor: str | None = Field(description="Pass as `cursor` for the next page; null at end.")


class MediaLink(BaseModel):
    """A short-lived link to a stored media file."""

    id: uuid.UUID
    mime_type: str | None
    filename: str | None
    size_bytes: int | None
    url: str = Field(description="Signed URL; works without auth headers until expires_at.")
    expires_at: datetime
