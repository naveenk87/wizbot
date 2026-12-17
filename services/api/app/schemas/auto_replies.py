"""Request and response bodies of the auto-reply switch API (WIZ-40).

Purpose:
    The JSON shapes for GET/PUT /v1/auto-replies (one business's switch) and
    PUT /v1/conversations/{id}/auto-reply (pause one chat), plus ReplyInfo, the `reply` field
    on inbound messages in GET /v1/conversations/{id}/messages.

How it is used:
    app.api.auto_replies validates bodies with these; app.schemas.conversations embeds
    ReplyInfo in MessageOut.

Contents:
    AutoRepliesOut, AutoRepliesIn: the business switch.
    PauseIn, PauseOut: the per-conversation pause.
    ReplyInfo: what happened to an inbound message's auto-reply.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.auto_reply import ReplyJob, ReplyJobStatus, ReplyKind, SkipReason


class AutoRepliesOut(BaseModel):
    """The business's auto-reply switch. Off until an admin turns it on."""

    enabled: bool = Field(description="The business's own switch.")
    globally_enabled: bool = Field(
        description="AUTO_REPLY_ENABLED: false stops auto-replies for every business."
    )
    updated_at: datetime | None
    updated_by: str | None


class AutoRepliesIn(BaseModel):
    """PUT body: turn the business's auto-replies on or off."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    updated_by: str | None = Field(default=None, max_length=64)


class PauseIn(BaseModel):
    """PUT body: pause (true) or resume (false) auto-replies for one conversation."""

    model_config = ConfigDict(extra="forbid")

    paused: bool


class PauseOut(BaseModel):
    """The conversation's pause after the change."""

    conversation_id: uuid.UUID
    paused: bool


class ReplyInfo(BaseModel):
    """What happened to an inbound message's auto-reply. Never the reply text: that is the
    outbound message (auto_reply true)."""

    status: ReplyJobStatus
    skip_reason: SkipReason | None
    answer_status: str | None = Field(
        description="The admin's answer status: answered, no_answer, nothing_relevant, ..."
    )
    reply_kind: ReplyKind | None = Field(
        description="answer, fallback or handoff (WIZ-77), once sent."
    )
    outbound_message_id: uuid.UUID | None

    @classmethod
    def from_row(cls, job: ReplyJob) -> ReplyInfo:
        """Build from a reply job."""
        return cls(
            status=job.status,
            skip_reason=job.skip_reason,
            answer_status=job.answer_status,
            reply_kind=job.reply_kind,
            outbound_message_id=job.outbound_message_id,
        )
