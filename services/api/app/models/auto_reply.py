"""Auto-reply jobs and each business's auto-reply switch (WIZ-40).

Purpose:
    Every new inbound customer message gets one ReplyJob, written in the same transaction as
    the message, so a restart or deploy never drops a message and a repeated delivery (which
    rolls the whole transaction back) never makes a second job; the unique message_id is a
    second guard. A background worker claims due jobs, decides whether to answer (switches,
    filters, bursts, rate limit), asks the admin for the answer and hands the text to the send
    service. The job keeps what happened (status, skip_reason, answer_status, the admin's
    knowledge_questions id, the outbound message) so the Chats page can show it, but never the
    reply text: that lives only in the outbound message.

    AutoReplySetting is the per-business On/Off switch (off by default: no row means off).
    Conversation.auto_reply_paused (app.models.messaging) pauses one chat.

    Both tables link through business_id: reply_jobs to its message with ON DELETE CASCADE, so
    a job goes with its message, contact and conversation.

How it is used:
    Written by app.services.message_store (queue) and app.services.auto_reply (worker,
    switches); read by app.services.conversations for the messages API. Migration 0008 creates
    the tables; change the two together.

Contents:
    ReplyJobStatus: queued, running, sent, skipped, failed.
    SkipReason: why a job was skipped (or why a failed job's fallback wasn't sent).
    ReplyKind: what was sent: the model's answer, the fallback text or the handoff text
        (WIZ-77).
    ReplyJob: one inbound message's auto-reply.
    AutoReplySetting: one business's switch.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.messaging import BUSINESS_ID_LENGTH


class ReplyJobStatus(StrEnum):
    """Where a job is. sent, skipped and failed are final."""

    QUEUED = "queued"
    RUNNING = "running"
    SENT = "sent"
    SKIPPED = "skipped"
    FAILED = "failed"


FINAL_STATUSES = (ReplyJobStatus.SENT, ReplyJobStatus.SKIPPED, ReplyJobStatus.FAILED)


class SkipReason(StrEnum):
    """Why no reply was sent for a job."""

    DISABLED = "disabled"  # auto-replies off for the business, or AUTO_REPLY_ENABLED=false
    PAUSED = "paused"  # paused for this conversation
    UNSUPPORTED_TYPE = "unsupported_type"  # no text to answer (image, audio, ...)
    STALE = "stale"  # older than AUTO_REPLY_MAX_AGE_SECONDS
    SUPERSEDED = "superseded"  # a newer message in the burst answers this one too
    RATE_LIMITED = "rate_limited"  # AUTO_REPLY_MAX_PER_CONVERSATION_PER_HOUR reached
    FALLBACK_COOLDOWN = "fallback_cooldown"  # fallback already sent within the cooldown
    REPEATED = "repeated"  # the same text as our last message in the chat (WIZ-80)


class ReplyKind(StrEnum):
    """What a sent job sent: the model's answer, AUTO_REPLY_FALLBACK_TEXT, or
    AUTO_REPLY_HANDOFF_TEXT (WIZ-77: the customer needs a person; the chat is paused)."""

    ANSWER = "answer"
    FALLBACK = "fallback"
    HANDOFF = "handoff"


def _enum(enum: type[StrEnum], name: str, length: int = 16) -> Enum:
    # A checked VARCHAR, like app.models.messaging, so adding a value is a plain migration.
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=length,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class ReplyJob(Base):
    """The auto-reply for one inbound message: queued, then sent, skipped or failed."""

    __tablename__ = "reply_jobs"
    __table_args__ = (
        UniqueConstraint("message_id", name="uq_reply_jobs_message_id"),
        ForeignKeyConstraint(
            ["business_id", "message_id"],
            ["messages.business_id", "messages.id"],
            name="fk_reply_jobs_business_message_messages",
            ondelete="CASCADE",
        ),
        # The worker's claim: due queued jobs, and running ones whose lease ran out.
        Index("ix_reply_jobs_status_not_before", "status", "not_before"),
        # Bursts, rate limit and fallback cooldown look at one conversation's jobs.
        Index("ix_reply_jobs_conversation_id_created_at", "conversation_id", "created_at"),
        Index("ix_reply_jobs_outbound_message_id", "outbound_message_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH))
    conversation_id: Mapped[uuid.UUID]
    contact_id: Mapped[uuid.UUID]
    message_id: Mapped[uuid.UUID] = mapped_column(comment="The inbound message this answers.")
    status: Mapped[ReplyJobStatus] = mapped_column(_enum(ReplyJobStatus, "status"))
    skip_reason: Mapped[SkipReason | None] = mapped_column(
        _enum(SkipReason, "skip_reason", 32), comment="Why nothing (or no fallback) was sent."
    )
    answer_status: Mapped[str | None] = mapped_column(
        String(32), comment="The admin's answer status: answered, no_answer, nothing_relevant..."
    )
    reply_kind: Mapped[ReplyKind | None] = mapped_column(
        _enum(ReplyKind, "reply_kind"), comment="What was sent: answer, fallback or handoff."
    )
    question_id: Mapped[str | None] = mapped_column(
        String(64), comment="The admin's knowledge_questions id for the answer."
    )
    outbound_message_id: Mapped[uuid.UUID | None] = mapped_column(
        comment="The message the send service stored for the reply."
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, comment="The last error; never message text.")
    not_before: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), comment="Not claimed before this time (debounce, backoff)."
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="A running job past this went down with its worker."
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="When it was sent, skipped or failed."
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AutoReplySetting(Base):
    """One business's auto-reply switch. No row means off."""

    __tablename__ = "auto_reply_settings"

    business_id: Mapped[str] = mapped_column(String(BUSINESS_ID_LENGTH), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    updated_by: Mapped[str | None] = mapped_column(
        String(64), comment="The admin user who last changed it."
    )
