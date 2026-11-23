"""Webhook call log (WIZ-24).

Purpose:
    Creates webhook_events: one row per request to /webhooks/whatsapp, with the exact body, the
    parsed JSON and the fields the admin's Webhook log page filters on. Enum columns are VARCHAR
    with CHECK constraints, like 0002.

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.webhook_log; change the two
    together. If WIZ-10's 0003 lands on main first, set down_revision to "0003".

Contents:
    upgrade(): create webhook_events and its indexes.
    downgrade(): drop it.

Revision ID: 0004
Revises: 0002
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIGNATURE_RESULTS = ("valid", "invalid", "missing", "not_configured", "not_applicable")
EVENT_TYPES = ("message", "status", "verification", "other")
PROCESSING_RESULTS = ("pending", "processed", "ignored", "rejected", "failed")


def _enum(name: str, values: Sequence[str]) -> sa.Enum:
    # The CHECK constraint is named ck_webhook_events_<name> through the naming convention.
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=16)


def upgrade() -> None:
    """Create the webhook_events table."""
    body_json = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "webhook_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("method", sa.String(8), nullable=False),
        sa.Column("signature_result", _enum("signature_result", SIGNATURE_RESULTS), nullable=False),
        sa.Column("response_code", sa.Integer(), nullable=False),
        sa.Column("event_type", _enum("event_type", EVENT_TYPES), nullable=False),
        sa.Column("processing_result", _enum("processing_result", PROCESSING_RESULTS), nullable=False),
        sa.Column("processing_error", sa.Text(), nullable=True),
        sa.Column("business_id", sa.String(64), nullable=True),
        sa.Column("phone_number_id", sa.String(64), nullable=True),
        sa.Column("display_phone_number", sa.String(32), nullable=True),
        sa.Column("contact_number", sa.String(32), nullable=True, comment="Message sender or status recipient."),
        sa.Column("wamid", sa.String(256), nullable=True, comment="First message or status id."),
        sa.Column("query_params", body_json, nullable=True, comment="GET only; verify token redacted."),
        sa.Column("raw_body", sa.Text(), nullable=True, comment="The body exactly as received."),
        sa.Column("body", body_json, nullable=True, comment="The parsed body, when valid JSON."),
        sa.Column("body_bytes", sa.Integer(), nullable=False),
        sa.Column("body_truncated", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_webhook_events"),
    )
    op.create_index("ix_webhook_events_received_at", "webhook_events", ["received_at"])
    op.create_index(
        "ix_webhook_events_event_type_received_at", "webhook_events", ["event_type", "received_at"]
    )
    op.create_index("ix_webhook_events_wamid", "webhook_events", ["wamid"])
    op.create_index("ix_webhook_events_contact_number", "webhook_events", ["contact_number"])
    op.create_index("ix_webhook_events_phone_number_id", "webhook_events", ["phone_number_id"])


def downgrade() -> None:
    """Drop the webhook_events table."""
    op.drop_table("webhook_events")
