"""Message status history and inbound media (WIZ-10).

Purpose:
    messages gains its current status's timestamp and, for failures, WhatsApp's error code and
    title. message_status_events keeps every status WhatsApp reported, one row per (message,
    status), so a repeated status can't be stored twice. media holds the file behind an image,
    audio, video, document or sticker message. Both link to messages through (business_id,
    message_id), backed by a new unique index on messages (business_id, id), like the other
    tables' tenant-safe links.

How it is used:
    Applied by `alembic upgrade head`, after WIZ-24's 0004. It mirrors MessageStatusEvent, Media
    and the new Message columns in app.models.messaging; change them together.

Contents:
    upgrade(): add the message columns and index, create message_status_events and media.
    downgrade(): drop them again.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DELIVERY_STATUSES = ("sent", "delivered", "read", "failed")
MEDIA_STATUSES = ("pending", "stored", "failed")


def _enum(name: str, values: Sequence[str]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=16)


def _json() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "status_updated_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="WhatsApp's timestamp for the status in `status`.",
        ),
    )
    op.add_column(
        "messages",
        sa.Column(
            "error_code",
            sa.Integer(),
            nullable=True,
            comment="WhatsApp's error code, when the message failed.",
        ),
    )
    op.add_column("messages", sa.Column("error_title", sa.String(512), nullable=True))
    op.create_index("ix_messages_business_id_id", "messages", ["business_id", "id"], unique=True)

    op.create_table(
        "message_status_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("status", _enum("status", DELIVERY_STATUSES), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="WhatsApp's timestamp for the status.",
        ),
        sa.Column(
            "applied",
            sa.Boolean(),
            nullable=False,
            comment="Whether this event moved the message's current status forward.",
        ),
        sa.Column("error_code", sa.Integer(), nullable=True),
        sa.Column("error_title", sa.String(512), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "raw_payload",
            _json(),
            nullable=False,
            comment="The status object as WhatsApp sent it.",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_message_status_events"),
        sa.UniqueConstraint(
            "message_id", "status", name="uq_message_status_events_message_id_status"
        ),
        sa.ForeignKeyConstraint(
            ["business_id", "message_id"],
            ["messages.business_id", "messages.id"],
            name="fk_message_status_events_business_message_messages",
            ondelete="CASCADE",
        ),
    )

    op.create_table(
        "media",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("wa_media_id", sa.String(256), nullable=False, comment="WhatsApp's media ID."),
        sa.Column("mime_type", sa.String(256), nullable=True),
        sa.Column(
            "filename",
            sa.String(512),
            nullable=True,
            comment="The file name the customer sent, for documents.",
        ),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column(
            "sha256", sa.String(64), nullable=True, comment="Hex SHA-256 of the downloaded file."
        ),
        sa.Column("storage_backend", sa.String(16), nullable=True, comment="local or s3."),
        sa.Column(
            "storage_path",
            sa.String(1024),
            nullable=True,
            comment="Where the file is: a path under MEDIA_LOCAL_DIR, or s3://bucket/key.",
        ),
        sa.Column("status", _enum("status", MEDIA_STATUSES), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("downloaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_media"),
        sa.UniqueConstraint("message_id", name="uq_media_message_id"),
        sa.ForeignKeyConstraint(
            ["business_id", "message_id"],
            ["messages.business_id", "messages.id"],
            name="fk_media_business_message_messages",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_media_status", "media", ["status"])


def downgrade() -> None:
    op.drop_index("ix_media_status", table_name="media")
    op.drop_table("media")
    op.drop_table("message_status_events")
    op.drop_index("ix_messages_business_id_id", table_name="messages")
    op.drop_column("messages", "error_title")
    op.drop_column("messages", "error_code")
    op.drop_column("messages", "status_updated_at")
