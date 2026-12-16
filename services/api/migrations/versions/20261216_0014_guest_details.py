"""The guest_details table: the guest's details stored against the chat (WIZ-75).

Purpose:
    One row per contact with the structured details the bot acts on (name, stay dates,
    nights, party, chosen rooms, special requests), read from the guest's messages on every
    auto-reply. See app.models.guest_details.

How it is used:
    Applied by `alembic upgrade head`. It mirrors app.models.guest_details; change them
    together.

Contents:
    upgrade(): create the table and its index.
    downgrade(): drop them.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "guest_details",
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("business_id", sa.String(64), nullable=False),
        sa.Column("name", sa.String(200), nullable=True, comment="The name the guest gave."),
        sa.Column("check_in", sa.Date(), nullable=True),
        sa.Column("check_out", sa.Date(), nullable=True),
        sa.Column("nights", sa.Integer(), nullable=True),
        sa.Column("adults", sa.Integer(), nullable=True),
        sa.Column("children", sa.Integer(), nullable=True),
        sa.Column(
            "party_size",
            sa.Integer(),
            nullable=True,
            comment="Total people, when the guest gave only that.",
        ),
        sa.Column(
            "selected_rooms",
            _json(),
            nullable=False,
            comment="The rooms the guest chose, by our room names.",
        ),
        sa.Column("special_requests", _json(), nullable=False),
        sa.Column(
            "admin_edited_fields",
            _json(),
            nullable=False,
            comment="Fields an admin corrected; replies never overwrite them.",
        ),
        sa.Column(
            "updated_through_message_id",
            sa.Uuid(),
            nullable=True,
            comment="The newest guest message a reply read them from.",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("contact_id", name="pk_guest_details"),
        sa.ForeignKeyConstraint(
            ["business_id", "contact_id"],
            ["contacts.business_id", "contacts.id"],
            name="fk_guest_details_business_contact_contacts",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_guest_details_business_id", "guest_details", ["business_id"])


def downgrade() -> None:
    op.drop_index("ix_guest_details_business_id", table_name="guest_details")
    op.drop_table("guest_details")
