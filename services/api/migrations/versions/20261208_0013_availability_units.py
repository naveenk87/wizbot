"""Room availability per unit with nightly rates, from MeruSync's Book Now endpoint (WIZ-49).

Purpose:
    WIZ-49 replaced WIZ-47's calendar feeds with one MeruSync Book Now request per business,
    so availability_feeds now holds one row per unit (room): its taken nights, its nightly
    rates and the price terms. This drops event_count, adds nightly_rates, currency,
    adults_in_price, max_adults and extra_adult_price, and clears the old feed rows (their
    keys were feed keys, and the next poll refills the table). See app.models.availability.

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.availability; change them
    together. 0012 is left as it was.

Contents:
    upgrade(): clear the old rows, swap the columns.
    downgrade(): clear the rows, put event_count back and drop the new columns.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.execute("DELETE FROM availability_feeds")
    with op.batch_alter_table("availability_feeds") as batch:
        batch.drop_column("event_count")
        batch.add_column(
            sa.Column(
                "nightly_rates",
                _json(),
                nullable=False,
                server_default=sa.text("'{}'"),
                comment="ISO date -> direct-booking nightly rate, from the last good fetch.",
            )
        )
        batch.add_column(
            sa.Column("currency", sa.String(8), nullable=False, server_default="INR")
        )
        batch.add_column(sa.Column("adults_in_price", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("max_adults", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column(
                "extra_adult_price",
                sa.Numeric(12, 2),
                nullable=True,
                comment="Added per extra adult per night.",
            )
        )
        batch.alter_column(
            "feed_key",
            existing_type=sa.String(64),
            existing_nullable=False,
            comment="The unit's key in AVAILABILITY_PROPERTIES.",
        )
        batch.alter_column(
            "fetched_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=True,
            comment="When blocked_nights and nightly_rates were fetched (last good fetch).",
        )
        batch.alter_column(
            "last_error",
            existing_type=sa.String(200),
            existing_nullable=True,
            comment="Why the last try failed (fixed text).",
        )
        batch.alter_column(
            "blocked_nights",
            existing_type=_json(),
            existing_nullable=False,
            comment="ISO dates of the nights the unit is taken, from the last good fetch.",
        )


def downgrade() -> None:
    op.execute("DELETE FROM availability_feeds")
    with op.batch_alter_table("availability_feeds") as batch:
        batch.drop_column("extra_adult_price")
        batch.drop_column("max_adults")
        batch.drop_column("adults_in_price")
        batch.drop_column("currency")
        batch.drop_column("nightly_rates")
        batch.add_column(
            sa.Column("event_count", sa.Integer(), nullable=False, server_default="0")
        )
