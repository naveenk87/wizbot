"""Request and response bodies of the /v1 conversations, messages and media API (WIZ-11).

Purpose:
    The JSON shapes the admin interface and the chatbot read. They describe stored data in
    plain terms (contact name, message text, media summary) and never expose Meta's raw JSON or
    where a file is stored.

How it is used:
    app.api.conversations and app.api.media return these as response_model, and build them with
    the from_* helpers here. Shapes are also listed for the admin's WIZ-27 page in the PR.

Contents:
    ContactOut, MessagePreview, ConversationOut, ConversationPage: GET /v1/conversations.
    MessageError, MediaSummary, MessageOut, MessagePage: GET /v1/conversations/{id}/messages
        (MessageOut.reply and auto_reply: WIZ-40).
    MediaLink: GET /v1/media/{id}.
    SendMessageIn, SendFailedOut: POST /v1/conversations/{id}/messages (WIZ-12).
    AiHistoryIn, AiHistoryOut: PUT /v1/conversations/{id}/ai-history (WIZ-43).
    utc(dt): an aware UTC datetime (SQLite returns naive ones).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.auto_reply import ReplyJob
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
from app.schemas.auto_replies import ReplyInfo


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
    auto_reply_paused: bool = Field(
        default=False, description="Auto-replies are paused for this conversation (WIZ-40)."
    )
    auto_reply_paused_reason: str | None = Field(
        default=None,
        description=(
            "Why auto-replies are paused (WIZ-77): handoff:asked_for_human, handoff:rude, "
            "handoff:agitated, handoff:unhappy_with_reply, team_replied or admin. Null when "
            "not paused."
        ),
    )
    auto_reply_paused_at: datetime | None = Field(
        default=None, description="When auto-replies were paused (WIZ-77)."
    )
    history_cleared_at: datetime | None = Field(
        default=None,
        description=(
            "When an admin cleared the AI history (WIZ-43): the answer prompt only gets "
            "messages sent after it. Null when never cleared."
        ),
    )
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
            auto_reply_paused=bool(conversation.auto_reply_paused),
            auto_reply_paused_reason=(
                conversation.auto_reply_paused_reason if conversation.auto_reply_paused else None
            ),
            auto_reply_paused_at=(
                utc(conversation.auto_reply_paused_at)
                if conversation.auto_reply_paused and conversation.auto_reply_paused_at
                else None
            ),
            history_cleared_at=(
                utc(conversation.history_cleared_at) if conversation.history_cleared_at else None
            ),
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
    reply: ReplyInfo | None = Field(
        default=None, description="An inbound message's auto-reply (WIZ-40), when it has one."
    )
    auto_reply: bool = Field(
        default=False, description="An outbound message sent by auto-reply (WIZ-40)."
    )

    @classmethod
    def from_rows(
        cls,
        message: Message,
        media: Media | None,
        job: ReplyJob | None = None,
        auto_reply: bool = False,
    ) -> MessageOut:
        """Build from a message, its media row, its reply job (inbound) and whether an
        auto-reply sent it (outbound)."""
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
            reply=ReplyInfo.from_row(job) if job is not None else None,
            auto_reply=auto_reply,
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


class SendMessageIn(BaseModel):
    """A text message to send to the conversation's customer (WIZ-12)."""

    text: str = Field(
        min_length=1,
        max_length=4096,
        description="The message text (WhatsApp allows up to 4096 characters).",
    )


class SendFailedOut(BaseModel):
    """WhatsApp refused the message or could not be reached; it is stored as failed."""

    detail: str
    message: MessageOut


class AiHistoryIn(BaseModel):
    """PUT body: clear the AI history (true) or restore it (false) (WIZ-43)."""

    model_config = ConfigDict(extra="forbid")

    cleared: bool
    changed_by: str | None = Field(default=None, max_length=64)


class AiHistoryOut(BaseModel):
    """The conversation's AI history after the change."""

    conversation_id: uuid.UUID
    history_cleared_at: datetime | None
    history_cleared_by: str | None
