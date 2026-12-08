"""Room availability from iCal feeds (WIZ-47).

Purpose:
    availability_feeds caches each business's iCal feeds (the blocked nights of the last good
    fetch, and how the last try went); availability_checks keeps each contact's last
    availability check for the Chats page. See app.models.availability.

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.availability; change them
    together. WIZ-48 (bookings) takes 0011 in parallel: whichever of the two merges second
    points its down_revision at the other.

Contents:
    upgrade(): create both tables.
    downgrade(): drop them again.

Revision ID: 0012
Revises: 0010
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "availability_feeds",
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column(
            "feed_key",
            sa.String(64),
            nullable=False,
            comment="The feed's key in AVAILABILITY_SOURCES.",
        ),
        sa.Column(
            "blocked_nights",
            _json(),
            nullable=False,
            comment="ISO dates of the nights the feed marks not available, from the last good "
            "fetch.",
        ),
        sa.Column("event_count", sa.Integer(), nullable=False),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When blocked_nights was fetched (last good fetch).",
        ),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.String(16), nullable=False),
        sa.Column(
            "last_error",
            sa.String(200),
            nullable=True,
            comment="Why the last try failed; never holds the feed URL.",
        ),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("business_id", "feed_key", name="pk_availability_feeds"),
        sa.CheckConstraint(
            "last_status IN ('never', 'ok', 'error')",
            name="ck_availability_feeds_last_status",
        ),
    )
    op.create_table(
        "availability_checks",
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=True),
        sa.Column("check_out", sa.Date(), nullable=True),
        sa.Column(
            "result",
            _json(),
            nullable=False,
            comment="Free and taken unit names, party size, year_assumed, data age; no guest "
            "text.",
        ),
        sa.PrimaryKeyConstraint("contact_id", name="pk_availability_checks"),
        sa.ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_availability_checks_business_contact_contacts",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('free', 'none_free', 'unconfirmed', 'dates_needed')",
            name="ck_availability_checks_status",
        ),
    )
    op.create_index("ix_availability_checks_business_id", "availability_checks", ["business_id"])


def downgrade() -> None:
    op.drop_index("ix_availability_checks_business_id", table_name="availability_checks")
    op.drop_table("availability_checks")
    op.drop_table("availability_feeds")
