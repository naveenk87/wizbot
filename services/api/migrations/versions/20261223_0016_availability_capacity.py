"""Each room's full capacity, and the "too_far_ahead" availability check (WIZ-79).

Purpose:
    availability_feeds.max_capacity holds MeruSync's MaxCapacity (adults and children), so a
    party bigger than the free rooms can be told so. availability_checks.status gains
    "too_far_ahead", for dates months ahead that the team answers by hand.

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.availability; change them
    together. The next poll fills max_capacity; until then max_adults is used.

Contents:
    upgrade(): add the column and allow the status.
    downgrade(): turn too_far_ahead checks into unconfirmed ones and drop the column.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATUSES = ("free", "none_free", "unconfirmed", "dates_needed")
NEW_STATUSES = (*OLD_STATUSES, "too_far_ahead")


# Migration 0012 gave the full name, which the naming convention prefixed again. The upgrade
# puts the name the model expects.
OLD_NAME = "ck_availability_checks_ck_availability_checks_status"
NEW_NAME = "ck_availability_checks_status"


def _set_statuses(values: Sequence[str], old: str, new: str) -> None:
    listed = ", ".join(f"'{v}'" for v in values)
    with op.batch_alter_table("availability_checks") as batch:
        batch.drop_constraint(op.f(old), type_="check")
        batch.create_check_constraint(op.f(new), f"status IN ({listed})")


def upgrade() -> None:
    with op.batch_alter_table("availability_feeds") as batch:
        batch.add_column(
            sa.Column(
                "max_capacity",
                sa.Integer(),
                nullable=True,
                comment="The most people, adults and children (MeruSync's MaxCapacity).",
            )
        )
    _set_statuses(NEW_STATUSES, OLD_NAME, NEW_NAME)


def downgrade() -> None:
    op.execute(
        "UPDATE availability_checks SET status = 'unconfirmed' WHERE status = 'too_far_ahead'"
    )
    _set_statuses(OLD_STATUSES, NEW_NAME, OLD_NAME)
    with op.batch_alter_table("availability_feeds") as batch:
        batch.drop_column("max_capacity")
