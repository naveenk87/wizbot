"""The booking register: bookings and booking_room_nights (WIZ-48).

Purpose:
    bookings holds one row per booking sent to POST /v1/bookings, unique per business on
    (source, channel_booking_number) when the number is present. booking_room_nights holds one
    row per room per night for each confirmed booking; its unique (business_id, room_code,
    night) is the clash rule. Room-nights go with their booking (ON DELETE CASCADE).

How it is used:
    Applied by `alembic upgrade head`, after WIZ-47's 0012. It mirrors app.models.booking;
    change them together.

Contents:
    upgrade(): create bookings and booking_room_nights.
    downgrade(): drop them again.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SOURCES = ("walk_in", "booking_com", "mmt", "goibibo", "airbnb", "agoda", "expedia")
STATUSES = ("confirmed", "cancelled")


def _enum(name: str, values: Sequence[str]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=16)


def upgrade() -> None:
    op.create_table(
        "bookings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("source", _enum("source", SOURCES), nullable=False),
        sa.Column(
            "channel_booking_number",
            sa.String(64),
            nullable=True,
            comment="The channel's reservation number; null for most walk-ins.",
        ),
        sa.Column("guest_name", sa.String(200), nullable=False),
        sa.Column("phone", sa.String(32), nullable=True),
        sa.Column(
            "check_in", sa.Date(), nullable=False, comment="Property-local (IST) check-in date."
        ),
        sa.Column(
            "check_out", sa.Date(), nullable=False, comment="Property-local (IST) check-out date."
        ),
        sa.Column("nights", sa.Integer(), nullable=False, comment="check_out - check_in, in days."),
        sa.Column("adults", sa.Integer(), nullable=False),
        sa.Column("children", sa.Integer(), nullable=False),
        sa.Column(
            "listed_rooms",
            sa.String(64),
            nullable=False,
            comment="The rooms the booking listed, comma-separated (R1..R7, FULL_HOUSE).",
        ),
        sa.Column(
            "full_house", sa.Boolean(), nullable=False, comment="The booking listed FULL_HOUSE."
        ),
        sa.Column(
            "amount",
            sa.Numeric(12, 2),
            nullable=False,
            comment="Amount received (grand total), INR, as sent: no commission/tax.",
        ),
        sa.Column("status", _enum("status", STATUSES), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True, comment="Notes / special requests as sent."),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_bookings"),
    )
    op.create_index(
        "uq_bookings_business_source_channel_number",
        "bookings",
        ["business_id", "source", "channel_booking_number"],
        unique=True,
        postgresql_where=sa.text("channel_booking_number IS NOT NULL"),
        sqlite_where=sa.text("channel_booking_number IS NOT NULL"),
    )
    op.create_index("ix_bookings_business_id_check_in", "bookings", ["business_id", "check_in"])

    op.create_table(
        "booking_room_nights",
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("room_code", sa.String(8), nullable=False),
        sa.Column(
            "night",
            sa.Date(),
            nullable=False,
            comment="The night of this date (check-in up to check-out - 1).",
        ),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("booking_id", "room_code", "night", name="pk_booking_room_nights"),
        sa.ForeignKeyConstraint(
            ["booking_id"],
            ["bookings.id"],
            name="fk_booking_room_nights_booking_id_bookings",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "business_id", "room_code", "night", name="uq_booking_room_nights_room_night"
        ),
    )
    op.create_index(
        "ix_booking_room_nights_business_id_night",
        "booking_room_nights",
        ["business_id", "night"],
    )


def downgrade() -> None:
    op.drop_table("booking_room_nights")
    op.drop_table("bookings")
