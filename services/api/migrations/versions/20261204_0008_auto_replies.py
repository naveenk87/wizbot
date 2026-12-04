"""Auto-reply jobs, the per-business switch and the per-conversation pause (WIZ-40).

Purpose:
    reply_jobs holds one row per new inbound message: the worker's queue and the record of
    what was done (sent, skipped and why, failed). The unique message_id stops a second job
    for one message; the composite foreign key to messages cascades. auto_reply_settings is
    each business's On/Off switch (no row = off). conversations.auto_reply_paused pauses one
    chat.

How it is used:
    Applied by `alembic upgrade head`, after WIZ-38's 0007. It mirrors app.models.auto_reply
    and Conversation.auto_reply_paused; change them together.

Contents:
    upgrade(): create reply_jobs and auto_reply_settings, add conversations.auto_reply_paused.
    downgrade(): undo all three.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = ("queued", "running", "sent", "skipped", "failed")
SKIP_REASONS = (
    "disabled",
    "paused",
    "unsupported_type",
    "stale",
    "superseded",
    "rate_limited",
    "fallback_cooldown",
)
KINDS = ("answer", "fallback")


def _enum(name: str, values: Sequence[str], length: int = 16) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=length)


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column(
            "auto_reply_paused",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
            comment="An admin paused auto-replies for this conversation (WIZ-40).",
        ),
    )
    op.create_table(
        "auto_reply_settings",
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_by",
            sa.String(64),
            nullable=True,
            comment="The admin user who last changed it.",
        ),
        sa.PrimaryKeyConstraint("business_id", name="pk_auto_reply_settings"),
    )
    op.create_table(
        "reply_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column(
            "message_id", sa.Uuid(), nullable=False, comment="The inbound message this answers."
        ),
        sa.Column("status", _enum("status", STATUSES), nullable=False),
        sa.Column(
            "skip_reason",
            _enum("skip_reason", SKIP_REASONS, 32),
            nullable=True,
            comment="Why nothing (or no fallback) was sent.",
        ),
        sa.Column(
            "answer_status",
            sa.String(32),
            nullable=True,
            comment="The admin's answer status: answered, no_answer, nothing_relevant...",
        ),
        sa.Column(
            "reply_kind",
            _enum("reply_kind", KINDS),
            nullable=True,
            comment="What was sent: answer or fallback.",
        ),
        sa.Column(
            "question_id",
            sa.String(64),
            nullable=True,
            comment="The admin's knowledge_questions id for the answer.",
        ),
        sa.Column(
            "outbound_message_id",
            sa.Uuid(),
            nullable=True,
            comment="The message the send service stored for the reply.",
        ),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column(
            "error", sa.Text(), nullable=True, comment="The last error; never message text."
        ),
        sa.Column(
            "not_before",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="Not claimed before this time (debounce, backoff).",
        ),
        sa.Column(
            "lease_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="A running job past this went down with its worker.",
        ),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it was sent, skipped or failed.",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_reply_jobs"),
        sa.UniqueConstraint("message_id", name="uq_reply_jobs_message_id"),
        sa.ForeignKeyConstraint(
            ["business_id", "message_id"],
            ["messages.business_id", "messages.id"],
            name="fk_reply_jobs_business_message_messages",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_reply_jobs_status_not_before", "reply_jobs", ["status", "not_before"])
    op.create_index(
        "ix_reply_jobs_conversation_id_created_at", "reply_jobs", ["conversation_id", "created_at"]
    )
    op.create_index("ix_reply_jobs_outbound_message_id", "reply_jobs", ["outbound_message_id"])


def downgrade() -> None:
    op.drop_index("ix_reply_jobs_outbound_message_id", table_name="reply_jobs")
    op.drop_index("ix_reply_jobs_conversation_id_created_at", table_name="reply_jobs")
    op.drop_index("ix_reply_jobs_status_not_before", table_name="reply_jobs")
    op.drop_table("reply_jobs")
    op.drop_table("auto_reply_settings")
    with op.batch_alter_table("conversations") as batch:
        batch.drop_column("auto_reply_paused")
