"""The webhook call log: one row for every request to /webhooks/whatsapp (WIZ-24).

Purpose:
    Lets an admin see exactly what WhatsApp sent us and how we answered, including deliveries
    we rejected (bad signature) or ignored (invalid JSON, unknown number). Each row keeps the
    exact body text, the parsed JSON when there is one, and a few fields pulled out of it for
    filtering. Rows are deleted after WEBHOOK_LOG_RETENTION_DAYS.

How it is used:
    Written by app.services.webhook_log after the webhook has answered Meta, and read by the
    admin app's Webhook log page (apps/admin/wizbot_admin/webhook_log.py), which declares the
    same columns. Migration 0004 creates the table; change the three together.

Contents:
    WebhookEventType: message, status, verification (GET handshake) or other.
    SignatureResult: what the X-Hub-Signature-256 check found.
    ProcessingResult: what happened to the call after it was answered.
    WebhookEvent: the table.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Enum, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WebhookEventType(StrEnum):
    """What a webhook call carried."""

    MESSAGE = "message"
    STATUS = "status"
    VERIFICATION = "verification"
    OTHER = "other"


class SignatureResult(StrEnum):
    """The outcome of the X-Hub-Signature-256 check."""

    VALID = "valid"
    INVALID = "invalid"
    MISSING = "missing"
    # WHATSAPP_APP_SECRET isn't set, so every POST is rejected.
    NOT_CONFIGURED = "not_configured"
    # GET verification calls aren't signed.
    NOT_APPLICABLE = "not_applicable"


class ProcessingResult(StrEnum):
    """What happened to a call after we answered it."""

    # Answered 200 and handed to background processing, which hasn't finished yet.
    PENDING = "pending"
    # Processed, or (GET) the verify token matched.
    PROCESSED = "processed"
    # Answered 200 but nothing was processed: invalid JSON, unknown number, other field.
    IGNORED = "ignored"
    # Signature or verify token check failed.
    REJECTED = "rejected"
    # Background processing raised for at least one message or status.
    FAILED = "failed"


def _enum(enum: type[StrEnum], name: str) -> Enum:
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=16,
        values_callable=lambda e: [m.value for m in e],
    )


# JSONB on Postgres; plain JSON elsewhere (the SQLite unit tests).
BodyJSON = JSON().with_variant(JSONB(), "postgresql")


class WebhookEvent(Base):
    """One request to /webhooks/whatsapp. Never holds the app secret, verify token or headers."""

    __tablename__ = "webhook_events"
    __table_args__ = (
        Index("ix_webhook_events_received_at", "received_at"),
        Index("ix_webhook_events_event_type_received_at", "event_type", "received_at"),
        Index("ix_webhook_events_wamid", "wamid"),
        Index("ix_webhook_events_contact_number", "contact_number"),
        Index("ix_webhook_events_phone_number_id", "phone_number_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    method: Mapped[str] = mapped_column(String(8))
    signature_result: Mapped[SignatureResult] = mapped_column(
        _enum(SignatureResult, "signature_result")
    )
    response_code: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[WebhookEventType] = mapped_column(_enum(WebhookEventType, "event_type"))
    processing_result: Mapped[ProcessingResult] = mapped_column(
        _enum(ProcessingResult, "processing_result")
    )
    processing_error: Mapped[str | None] = mapped_column(Text)
    business_id: Mapped[str | None] = mapped_column(String(64))
    phone_number_id: Mapped[str | None] = mapped_column(String(64))
    display_phone_number: Mapped[str | None] = mapped_column(String(32))
    # The customer's number: the sender of a message, or the recipient of a status.
    contact_number: Mapped[str | None] = mapped_column(
        String(32), comment="Message sender or status recipient."
    )
    # The first message or status id in the call.
    wamid: Mapped[str | None] = mapped_column(String(256), comment="First message or status id.")
    # GET only: the query parameters, with hub.verify_token replaced by "[redacted]".
    query_params: Mapped[dict[str, Any] | None] = mapped_column(
        BodyJSON, comment="GET only; verify token redacted."
    )
    # The body exactly as received (UTF-8, undecodable bytes replaced), cut at
    # WEBHOOK_LOG_MAX_BODY_BYTES; body_truncated says when it was cut.
    raw_body: Mapped[str | None] = mapped_column(Text, comment="The body exactly as received.")
    # The parsed body, when it was valid JSON and not truncated.
    body: Mapped[Any | None] = mapped_column(BodyJSON, comment="The parsed body, when valid JSON.")
    body_bytes: Mapped[int] = mapped_column(Integer, default=0)
    body_truncated: Mapped[bool] = mapped_column(Boolean, default=False)
