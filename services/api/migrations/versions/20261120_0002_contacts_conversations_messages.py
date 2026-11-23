"""Contacts, conversations and messages (WIZ-9).

Purpose:
    Every table carries business_id, and the foreign keys include it, so a conversation can only
    point at a contact of the same business and a message only at a conversation of the same
    business. messages.wa_message_id is unique, so a repeated webhook delivery can't store a
    message twice. Enum columns are VARCHAR with CHECK constraints rather than native Postgres
    enums, so adding a value later is a plain constraint change.

How it is used:
    Applied by `alembic upgrade head` after 0001. It mirrors app.models.messaging; change the
    two together.

Contents:
    upgrade(): create contacts, conversations and messages with their keys and indexes.
    downgrade(): drop them in reverse order.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DIRECTIONS = ("inbound", "outbound")
MESSAGE_TYPES = (
    "text",
    "image",
    "audio",
    "video",
    "document",
    "sticker",
    "location",
    "interactive",
    "reaction",
    "unsupported",
)
STATUSES = ("received", "sent", "delivered", "read", "failed")


def _enum(name: str, values: Sequence[str]) -> sa.Enum:
    # The CHECK constraint is named ck_messages_<name> through the naming convention.
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=16)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    """Create the contacts, conversations and messages tables."""
    op.create_table(
        "contacts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("wa_id", sa.String(32), nullable=False, comment="The customer's WhatsApp number."),
        sa.Column("profile_name", sa.String(256), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_contacts"),
        sa.UniqueConstraint("business_id", "wa_id", name="uq_contacts_business_id_wa_id"),
        sa.UniqueConstraint("business_id", "id", name="uq_contacts_business_id_id"),
    )

    op.create_table(
        "conversations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_conversations"),
        sa.UniqueConstraint(
            "business_id", "contact_id", name="uq_conversations_business_id_contact_id"
        ),
        sa.UniqueConstraint("business_id", "id", name="uq_conversations_business_id_id"),
        sa.ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_conversations_business_contact_contacts",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_conversations_business_id_last_message_at",
        "conversations",
        ["business_id", "last_message_at"],
    )

    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("direction", _enum("direction", DIRECTIONS), nullable=False),
        sa.Column(
            "wa_message_id",
            sa.String(256),
            nullable=False,
            comment="Meta's message ID (wamid...). Repeat deliveries match.",
        ),
        sa.Column("type", _enum("type", MESSAGE_TYPES), nullable=False),
        sa.Column(
            "text_body",
            sa.Text(),
            nullable=True,
            comment="Text body, media caption or interactive reply title, when there is one.",
        ),
        sa.Column(
            "raw_payload",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
            comment="The message object exactly as Meta sent it.",
        ),
        sa.Column(
            "sent_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="WhatsApp's timestamp for the message.",
        ),
        sa.Column("status", _enum("status", STATUSES), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_messages"),
        sa.UniqueConstraint("wa_message_id", name="uq_messages_wa_message_id"),
        sa.ForeignKeyConstraint(
            ["business_id", "conversation_id"],
            ["conversations.business_id", "conversations.id"],
            name="fk_messages_business_conversation_conversations",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_messages_conversation_id_sent_at", "messages", ["conversation_id", "sent_at"]
    )


def downgrade() -> None:
    """Drop the messages, conversations and contacts tables."""
    op.drop_index("ix_messages_conversation_id_sent_at", table_name="messages")
    op.drop_table("messages")
    op.drop_index("ix_conversations_business_id_last_message_at", table_name="conversations")
    op.drop_table("conversations")
    op.drop_table("contacts")
