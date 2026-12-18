"""Contacts, conversations and messages for each business's WhatsApp number.

Purpose:
    Every table carries business_id, and every link between them includes it: a conversation's
    (business_id, contact_id) must match a contact of the same business, and a message's
    (business_id, conversation_id) must match a conversation of the same business. So the
    database itself refuses to link one business's data to another's, whatever the code above
    it does. business_id is a string with no foreign key yet: businesses come from the WhatsApp
    number's settings until sign-up creates a businesses table (WIZ-2) and connecting WhatsApp
    (WIZ-3) stores each number against one.

How it is used:
    Written by app.services.message_store and re-exported from app.models. Migration 0002 in
    migrations/versions creates these tables; change the two together.

Contents:
    MessageDirection, StoredMessageType, MessageStatus: enums stored as checked VARCHAR columns.
    Contact: a customer, one row per (business, WhatsApp number).
    Conversation: a business's conversation with one contact (auto_reply_paused: WIZ-40,
        migration 0008; history_cleared_at/by: WIZ-43, migration 0010;
        auto_reply_paused_reason/at: WIZ-77, migration 0015).
    Message: one inbound or outbound message, with Meta's raw JSON (outbound: the request we
        sent). wa_message_id is null and status pending while an outbound send is in flight
        (WIZ-12/WIZ-28, migration 0009).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

BUSINESS_ID_LENGTH = 64


class MessageDirection(StrEnum):
    """Whether a message came from the customer (INBOUND) or was sent by us (OUTBOUND)."""

    INBOUND = "inbound"
    OUTBOUND = "outbound"


class StoredMessageType(StrEnum):
    """The types we store. Anything else Meta sends is stored as UNSUPPORTED, with its raw JSON."""

    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    DOCUMENT = "document"
    STICKER = "sticker"
    LOCATION = "location"
    INTERACTIVE = "interactive"
    REACTION = "reaction"
    UNSUPPORTED = "unsupported"


class MessageStatus(StrEnum):
    """RECEIVED for inbound messages. Outbound messages move through the rest (WIZ-10, WIZ-12).

    PENDING is an outbound message saved before the Graph API call (WIZ-28's save-first rule):
    it has its text but no wa_message_id yet. The API's answer moves it to SENT (with the wamid)
    or FAILED (with the error).
    """

    RECEIVED = "received"
    PENDING = "pending"
    SENT = "sent"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"


class DeliveryStatus(StrEnum):
    """The statuses WhatsApp reports for a message we sent (the webhook's statuses[].status)."""

    SENT = "sent"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"


class MediaStatus(StrEnum):
    """Where a media row's file is: still to download, in storage, or given up on."""

    PENDING = "pending"
    STORED = "stored"
    FAILED = "failed"


MEDIA_MESSAGE_TYPES = frozenset(
    {
        StoredMessageType.IMAGE,
        StoredMessageType.AUDIO,
        StoredMessageType.VIDEO,
        StoredMessageType.DOCUMENT,
        StoredMessageType.STICKER,
    }
)


def _enum(enum: type[StrEnum], name: str) -> Enum:
    # A VARCHAR with a CHECK constraint rather than a native Postgres enum, so adding a value later
    # is a plain migration. Stores the values ("text"), not the member names ("TEXT").
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=16,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


# JSONB on Postgres; plain JSON elsewhere (the SQLite unit tests).
RawJSON = JSON().with_variant(JSONB(), "postgresql")


class Contact(Base):
    """A customer who has messaged a business, one row per (business, WhatsApp number)."""

    __tablename__ = "contacts"
    __table_args__ = (
        UniqueConstraint("business_id", "wa_id", name="uq_contacts_business_id_wa_id"),
        # Target of the composite foreign key from conversations.
        UniqueConstraint("business_id", "id", name="uq_contacts_business_id_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    wa_id: Mapped[str] = mapped_column(String(32), comment="The customer's WhatsApp number.")
    profile_name: Mapped[str | None] = mapped_column(String(256))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Conversation(Base):
    """A business's conversation with one contact. There is one per contact."""

    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint(
            "business_id", "contact_id", name="uq_conversations_business_id_contact_id"
        ),
        # Target of the composite foreign key from messages.
        UniqueConstraint("business_id", "id", name="uq_conversations_business_id_id"),
        ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_conversations_business_contact_contacts",
            ondelete="CASCADE",
        ),
        Index("ix_conversations_business_id_last_message_at", "business_id", "last_message_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    contact_id: Mapped[uuid.UUID]
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    auto_reply_paused: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        comment="An admin paused auto-replies for this conversation (WIZ-40).",
    )
    auto_reply_paused_reason: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment=(
            "Why auto-replies are paused (WIZ-77): handoff:<reason>, team_replied or admin. "
            "Null when not paused."
        ),
    )
    auto_reply_paused_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="When auto-replies were paused (WIZ-77)."
    )
    history_cleared_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment=(
            "An admin cleared the AI history at this time (WIZ-43): chat history for the "
            "answer prompt only includes messages sent after it. Messages are kept."
        ),
    )
    history_cleared_by: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="Who cleared the AI history (WIZ-43)."
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Message(Base):
    """One WhatsApp message in a conversation, inbound or outbound."""

    __tablename__ = "messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_id", "conversation_id"],
            ["conversations.business_id", "conversations.id"],
            name="fk_messages_business_conversation_conversations",
            ondelete="CASCADE",
        ),
        Index("ix_messages_conversation_id_sent_at", "conversation_id", "sent_at"),
        # Target of the composite foreign keys from message_status_events and media.
        Index("ix_messages_business_id_id", "business_id", "id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    conversation_id: Mapped[uuid.UUID]
    direction: Mapped[MessageDirection] = mapped_column(_enum(MessageDirection, "direction"))
    wa_message_id: Mapped[str | None] = mapped_column(
        String(256),
        unique=True,
        comment=(
            "Meta's message ID (wamid...). Repeat deliveries match. Null on an outbound message "
            "until the Graph API answers, and on one whose send failed."
        ),
    )
    type: Mapped[StoredMessageType] = mapped_column(_enum(StoredMessageType, "type"))
    text_body: Mapped[str | None] = mapped_column(
        Text, comment="Text body, media caption or interactive reply title, when there is one."
    )
    raw_payload: Mapped[dict[str, Any]] = mapped_column(
        RawJSON, comment="The message object exactly as Meta sent it."
    )
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), comment="WhatsApp's timestamp for the message."
    )
    status: Mapped[MessageStatus] = mapped_column(_enum(MessageStatus, "status"))
    status_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="WhatsApp's timestamp for the status in `status`."
    )
    error_code: Mapped[int | None] = mapped_column(
        Integer, comment="WhatsApp's error code, when the message failed."
    )
    error_title: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MessageStatusEvent(Base):
    """Every status WhatsApp reported for a message, in the order they arrived.

    One row per (message, status): a repeat of the same status is ignored. `applied` says whether
    the event moved the message's current status; one that arrives after a later status doesn't.
    """

    __tablename__ = "message_status_events"
    __table_args__ = (
        UniqueConstraint("message_id", "status", name="uq_message_status_events_message_id_status"),
        ForeignKeyConstraint(
            ["business_id", "message_id"],
            ["messages.business_id", "messages.id"],
            name="fk_message_status_events_business_message_messages",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    message_id: Mapped[uuid.UUID]
    status: Mapped[DeliveryStatus] = mapped_column(_enum(DeliveryStatus, "status"))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), comment="WhatsApp's timestamp for the status."
    )
    applied: Mapped[bool] = mapped_column(
        Boolean, comment="Whether this event moved the message's current status forward."
    )
    error_code: Mapped[int | None] = mapped_column(Integer)
    error_title: Mapped[str | None] = mapped_column(String(512))
    error_message: Mapped[str | None] = mapped_column(Text)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(
        RawJSON, comment="The status object as WhatsApp sent it."
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Media(Base):
    """The file attached to an image, audio, video, document or sticker message.

    The row is written with the message (status pending), so the message is kept even when the
    download fails; status, attempts and last_error then say what happened.
    """

    __tablename__ = "media"
    __table_args__ = (
        UniqueConstraint("message_id", name="uq_media_message_id"),
        ForeignKeyConstraint(
            ["business_id", "message_id"],
            ["messages.business_id", "messages.id"],
            name="fk_media_business_message_messages",
            ondelete="CASCADE",
        ),
        Index("ix_media_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    message_id: Mapped[uuid.UUID]
    wa_media_id: Mapped[str] = mapped_column(String(256), comment="WhatsApp's media ID.")
    mime_type: Mapped[str | None] = mapped_column(String(256))
    filename: Mapped[str | None] = mapped_column(
        String(512), comment="The file name the customer sent, for documents."
    )
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(
        String(64), comment="Hex SHA-256 of the downloaded file."
    )
    storage_backend: Mapped[str | None] = mapped_column(String(16), comment="local or s3.")
    storage_path: Mapped[str | None] = mapped_column(
        String(1024),
        comment="Where the file is: a path under MEDIA_LOCAL_DIR, or s3://bucket/key.",
    )
    status: Mapped[MediaStatus] = mapped_column(_enum(MediaStatus, "status"))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
